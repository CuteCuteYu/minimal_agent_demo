"""back_ground_task_demo：长任务交给后台任务agent，结果送回主循环。

这个 demo 把“agent loop”拆成两层：

* **主 agent 的一轮**（``AgentSession.run_turn``）：用户提需求 → 主 agent 判断
  是不是长任务 → 长任务就调 ``start_background_task`` → 主 agent 向用户汇报
  “已做了什么 / 后台在做什么” → **本轮结束**，不等待；
* **进程级 supervisor**（``run_session`` 里的 while）：只做事件分发——
  等用户输入、等后台完成通知；后台完成时按“主循环忙不忙”走两条路：
    - 忙：``DeliveryRouter`` 把结果排队，等这一轮 agent 结束立刻送进 inbox；
    - 闲：直接放进 inbox，唤醒 supervisor，立即开一轮新 agent，
      并把 session 里的历史一起带上（需求 5）。

需求对照：

1. 长任务识别：主 agent 系统提示 + ``long_task_hint`` 关键词提示；
2. 启动方式：``start_background_task`` 把任务交给一个「后台任务agent」，
   该 agent 用 ``process_launcher.launch_process``（Python ``subprocess``）
   启动完全独立的进程；Windows 底层走 CreateProcess，Linux/macOS 用新 session；
   stdout/stderr 落日志；
3. 同一个 agent 既启动又监控（不再拆成“管理器启动 + 另一个监控 agent”）；
   主 agent 只等“进程已启动”，拿到任务 ID/PID 后做阶段汇报并结束当前轮；
4. 后台完成时主循环仍在跑 → 结果进 pending，``end_turn`` 后立刻投递；
5. 后台完成时主循环已空闲 → 结果直接进 inbox，唤醒主循环，用同一份
   ``SQLiteSession`` 历史启动新一轮 agent 继续任务。

运行：

    uv run python main.py                          # 交互式，/status 看后台任务，/exit 退出
    uv run python main.py "帮我跑一个 30 秒的后台任务"  # 一次跑完，默认等后台结果送达
    uv run python main.py --no-wait "..."          # 本轮结束就退出，不等后台（演示“不等待”）

退出码：0 = 正常；2 = 有轮次失败；1 = 启动参数为空。
"""

from __future__ import annotations

import asyncio  # 事件循环：主 agent、后台任务agent、inbox 都在这里调度
import datetime as dt  # 会话 ID / 日志
import os  # 进程号、环境变量
import sys  # 参数、标准输出编码
import threading  # 交互式 input 放在后台线程，避免阻塞事件循环
from pathlib import Path  # 路径
from typing import Any  # 模型对象类型

from agents import Agent, ModelSettings, Runner, function_tool  # SDK 核心入口
from agents.memory import SQLiteSession  # 对话历史：后台结果要带着历史送回 AI

from background import (
    BackgroundResult,
    BackgroundTaskManager,
    DeliveryRouter,
    InboxEvent,
    render_result_for_agent,
)
from config import OpenAIConfig, build_model  # 环境变量 → 兼容网关模型
from runlog import log  # 统一时间线日志

# ============================================================
# 一、常量与路径
# ============================================================

ROOT = Path(__file__).resolve().parent
WORKSPACE = ROOT / "workspace"
BACKGROUND_DIR = WORKSPACE / "background"  # 日志、报告、元数据
SCRIPTS_DIR = WORKSPACE / "scripts"  # 复杂后台任务先写成脚本放这里
SESSION_DB = WORKSPACE / "session.db"  # 对话历史（SQLiteSession）

# 单个后台任务脚本上限；太大说明该拆成多个任务/文件
MAX_SCRIPT_CHARS = int(os.environ.get("BG_MAX_SCRIPT_CHARS", "20000"))

# 每轮主 agent 的本地超时；网关卡住时不让整个会话无限停住
AGENT_TIMEOUT = float(os.environ.get("BG_AGENT_TIMEOUT", "600"))

# 主 agent：正常一轮最多 12 步；处理后台通知：8 步足够
MAX_TURNS = {"worker": 12, "notify": 8}

# 交互式命令
EXIT_WORDS = {"exit", "quit", "q", "/exit", "/quit", "退出", "结束"}
STATUS_COMMAND = "/status"
RESET_COMMAND = "/reset"

# 每个进程一个会话 ID：同一进程内的多轮/后台回调共享历史，进程退出后自然“新会话”。
# 想跨进程续聊，把这里改成固定字符串即可（context_demo 就是这么做的）。
SESSION_ID = f"background-demo-{dt.datetime.now():%Y%m%d-%H%M%S}-{os.getpid()}"

# 长任务关键词：只作为“编排层提示”，最终由主 agent 判断。
# 命中不代表一定长；没命中也不阻止主 agent 自己判断。
LONG_TASK_KEYWORDS = (
    "后台任务",
    "后台跑",
    "长任务",
    "长时间",
    "耗时",
    "几分钟",
    "十几分钟",
    "批量",
    "全量",
    "遍历",
    "爬取",
    "抓取",
    "下载",
    "训练",
    "编译",
    "构建",
    "打包",
    "扫描",
    "转码",
    "导出",
    "生成报告",
    "处理所有",
    "跑一遍",
)


# ============================================================
# 二、纯函数：长任务提示、提示词
# ============================================================


def long_task_hint(user_input: str) -> str:
    """如果用户输入命中“可能耗时”的关键词，返回一段编排层提示；否则空串。

    这段提示会放在用户输入后面一起交给主 agent。它只负责提醒，不替主 agent
    做决定——短任务被误判成长任务时，主 agent 仍可以直接做完。
    """
    text = (user_input or "").strip()
    hits = [keyword for keyword in LONG_TASK_KEYWORDS if keyword in text]
    if not hits:
        return ""
    shown = "、".join(hits[:5])
    return (
        "【编排层提示：这次请求可能包含长时间任务】\n"
        f"命中关键词：{shown}。\n"
        "如果你判断这件事预计超过 30 秒（批量处理、爬取、构建、训练、转码、"
        "扫描大量文件等），请调用 start_background_task 启动后台任务；"
        "拿到任务 ID 后立刻向用户汇报“已完成什么 / 后台在做什么”，然后结束本轮，"
        "不要同步等待，也不要轮询。几秒内能答完的仍然直接做。"
    )


def user_prompt(user_input: str) -> str:
    """把一次用户输入包成主 agent 看到的提示。"""
    return f"【用户输入】\n{(user_input or '').strip()}"


def save_task_script(
    filename: str,
    content: str,
    *,
    scripts_dir: Path | None = None,
    max_chars: int = MAX_SCRIPT_CHARS,
) -> Path:
    """把复杂后台任务的 Python 脚本写到 ``workspace/scripts/``。

    为什么需要它：后台任务的命令**不经过 shell**，``|``、``>``、``&&`` 不会被
    解释；需要管道、循环、解析 JSON、多步骤编排时，正确做法是先写一个 Python
    脚本，再让后台任务执行 ``python workspace/scripts/xxx.py``。

    安全约束：

    * 只允许 ``.py``，只取文件名（``Path(filename).name``），不能越出 scripts 目录；
    * 内容不能为空，长度不超过 ``max_chars``（默认 20,000 字符）。
    """
    target_dir = Path(scripts_dir or SCRIPTS_DIR).resolve()
    raw_name = (filename or "").strip()
    if "/" in raw_name or "\\" in raw_name:
        raise ValueError(f"脚本文件名不能带目录：{filename!r}")
    name = Path(raw_name).name
    if not name or name in (".", "..") or name.startswith("."):
        raise ValueError(f"脚本文件名不合法：{filename!r}")
    if Path(name).suffix.lower() != ".py":
        raise ValueError("只允许写 .py 脚本；跨平台逻辑建议统一用 Python")

    text = (content or "").strip()
    if not text:
        raise ValueError("脚本内容不能为空")
    if len(text) > max_chars:
        raise ValueError(f"脚本太长（{len(text)} 字符，上限 {max_chars}）")

    target_dir.mkdir(parents=True, exist_ok=True)
    target = (target_dir / name).resolve()
    if target.parent != target_dir:
        raise ValueError(f"路径越界：{filename!r}")
    target.write_text(text + "\n", encoding="utf-8")
    return target


def background_notification_prompt(result: BackgroundResult) -> str:
    """后台完成通知：带着“之前的对话历史”（session 自动带）继续任务。"""
    return (
        f"{render_result_for_agent(result)}\n"
        "【你现在要做什么】\n"
        "这不是用户的新消息，而是你之前启动的后台任务有结果了。"
        "请结合上面的通知和会话历史（你能看到之前和用户说过什么、做到哪一步）继续：\n"
        "1. 如果用户原本的请求已经完成，给出最终、完整的结论，说明关键结果、"
        "产出位置和日志/报告位置；\n"
        "2. 如果还有没完成的部分，说明当前状态和下一步；需要继续跑长任务时，"
        "可以再启动一个后台任务；\n"
        "3. 不要把它当成用户新提的需求，不要重复之前已经说过的内容，"
        "不要编造日志里没有的结果；\n"
        "4. 如果任务失败，说明失败原因、已经产出的部分、以及是否值得重试。"
    )


def is_exit(text: str) -> bool:
    return text.strip().lower() in EXIT_WORDS


def is_status(text: str) -> bool:
    return text.strip().lower() == STATUS_COMMAND


def is_reset(text: str) -> bool:
    return text.strip().lower() == RESET_COMMAND


# ============================================================
# 三、通用工具：带超时的 agent 调用、输出
# ============================================================


async def run_agent(agent: Agent, prompt: str, *, turns: int, session: Any = None, timeout: float = AGENT_TIMEOUT):
    """给单次 ``Runner.run`` 加本地超时。"""
    try:
        return await asyncio.wait_for(
            Runner.run(agent, prompt, max_turns=turns, session=session),
            timeout=timeout,
        )
    except asyncio.TimeoutError as exc:
        raise RuntimeError(
            f"agent「{agent.name}」本地超时取消（>{timeout:.0f}s）"
        ) from exc


def print_turn(title: str, output: str) -> None:
    """统一打印一轮 agent 的回答。"""
    print("\n" + "=" * 60)
    print(title)
    print("=" * 60)
    print(output)
    print()


# ============================================================
# 四、主 agent：工具 + 系统提示
# ============================================================


def build_worker(model: Any, manager: BackgroundTaskManager) -> Agent:
    """构造主 agent：唯一带工具的 agent。"""

    async def write_task_script(filename: str, content: str) -> str:
        """把复杂后台任务的 Python 脚本写到 workspace/scripts/。

        后台任务命令不经过 shell，`|`、`>`、`&&` 不会被解释。需要管道、循环、
        解析 JSON、多步骤编排时，先用这个工具写一个 Python 脚本，再用
        start_background_task 执行 `python workspace/scripts/xxx.py`。

        脚本会运行在继承当前环境变量的子进程里（包括 OPENAI_API_KEY 等敏感变量）：
        不要 print(os.environ)、不要把密钥写进命令行/日志/产出；任务不需要密钥时
        不要读取这些变量。

        Args:
            filename: 脚本文件名，必须以 .py 结尾，例如 "fetch_and_clean.py"；
                只能是文件名，不能带目录。
            content: 完整 Python 源码。

        Returns:
            写入路径和推荐的 start_background_task 命令；失败返回原因。
        """
        try:
            path = save_task_script(filename, content)
        except Exception as exc:
            return f"脚本写入失败：{type(exc).__name__}: {exc}"
        relative = path.relative_to(ROOT).as_posix()
        return (
            f"脚本已写入 {relative}（{len(content.strip())} 字符）。\n"
            "下一步用 start_background_task 启动它：\n"
            f"  command=\"python {relative} <参数>\"\n"
            "脚本从 demo 根目录运行，可以用当前共享 .venv 的依赖；"
            "stdout/stderr 会自动写日志，不要自己加重定向。\n"
            "注意：脚本继承当前环境变量（包括 OPENAI_API_KEY 等敏感变量），"
            "不要 print(os.environ)、不要把密钥写进命令行或产出文件。"
        )

    async def start_background_task(name: str, command: str, workdir: str = "") -> str:
        """把一个长任务交给后台任务agent：它用 Python 启动进程并持续监控。

        **什么时候用**：任务预计超过 30 秒（批量数据处理、爬取/下载、编译构建、
        训练、转码、扫描大量文件、生成大文件等）。短任务不要用这个工具。

        **复杂逻辑怎么写**：命令不经过 shell，``|``、``>``、``&&`` 不会被解释。
        需要管道/循环/多步骤时，先用 write_task_script 写 Python 脚本，再在这里
        执行 ``python workspace/scripts/xxx.py``。

        **环境变量**：后台进程继承当前环境变量（包括 OPENAI_API_KEY 等敏感变量）。
        不要让脚本打印 os.environ，不要把密钥写进命令行、日志或产出文件。

        后台任务agent 的第一步是 ``start_process``，内部用 Python
        ``subprocess.Popen`` 启动完全独立的进程（Windows 底层是 CreateProcess，
        Linux/macOS 使用新 session），所以不依赖 Windows API，跨平台可用。

        Args:
            name: 任务名，给用户看的一小段中文，例如“批量导出 500 份周报”。
            command: 完整命令行。需要 Python 时直接写
                ``python slow_task.py --seconds 30``，编排层会把它换成当前解释器；
                含空格的路径要加引号。不要用 shell 管道/重定向。
            workdir: 工作目录，必须是 demo 根目录或其子目录；留空表示根目录。

        Returns:
            任务 ID、PID、日志路径，以及“现在该做什么”的明确指令。
        """
        try:
            task = await manager.launch(name, command, workdir or None)
        except Exception as exc:
            return (
                f"启动后台任务失败：{type(exc).__name__}: {exc}\n"
                "请修正命令或工作目录；如果这件事本来能在几秒内做完，就直接在当前轮做。"
            )

        monitor = task.agent.name if task.agent is not None else "确定性监控（无模型）"
        return (
            f"已启动后台任务 {task.task_id}「{task.name}」。\n"
            f"- PID：{task.pid}\n"
            f"- 日志：{task.log_path.relative_to(ROOT)}\n"
            f"- 后台任务agent：{monitor} 已启动进程并开始持续监控\n\n"
            "现在请立刻用 2~4 句话向用户做阶段汇报：\n"
            "1. 你已经做了哪些内容（已确定的部分）；\n"
            "2. 后台任务在做什么、任务 ID/PID、日志在哪里；\n"
            "3. 明确告诉用户：你不会等待它，后台任务agent 会在它完成后把结果送回主循环。\n"
            "汇报完就结束本轮：不要再调用任何工具、不要轮询、不要假装已经拿到结果。\n"
            "提醒：后台进程继承当前环境变量（含敏感变量）；后续写脚本时不要输出 os.environ/密钥。"
        )

    async def background_status(task_id: str = "") -> str:
        """查看后台任务当前状态（非阻塞，不会等待任务完成）。

        Args:
            task_id: 具体任务 ID（如 bg-01）；留空则列出全部任务。

        Returns:
            运行状态、PID、耗时、日志路径；指定任务时还会带最近一段终端输出。
        """
        if task_id.strip():
            task = manager.get(task_id)
            if task is None:
                return f"没有找到任务 {task_id}；当前任务：\n{manager.describe_tasks()}"
            task.poll()
            tail = task.output_tail(1500)
            return (
                f"{task.task_id}「{task.name}」：{task.status_line()}\n"
                f"命令：{task.command}\n"
                f"日志：{task.log_path.relative_to(ROOT)}\n"
                f"最近输出：\n```text\n{tail or '（还没有输出）'}\n```"
            )
        return manager.describe_tasks()

    async def read_background_log(task_id: str, tail_chars: int = 4000) -> str:
        """读取后台任务日志的末尾若干字符，用于核对细节。

        Args:
            task_id: 任务 ID，例如 bg-01。
            tail_chars: 最多读取多少字符，建议 1000~8000。
        """
        task = manager.get(task_id)
        if task is None:
            return f"没有找到任务 {task_id}；当前任务：\n{manager.describe_tasks()}"
        task.poll()
        try:
            limit = max(500, min(int(tail_chars), 20_000))
        except (TypeError, ValueError):
            limit = 4000
        tail = task.output_tail(limit)
        return (
            f"{task.task_id}「{task.name}」：{task.status_line()}\n"
            f"日志：{task.log_path.relative_to(ROOT)}\n"
            f"```text\n{tail or '（日志为空）'}\n```"
        )

    return Agent(
        name="主agent",
        model=model,
        model_settings=ModelSettings(max_tokens=4000),
        tools=[
            function_tool(write_task_script, name_override="write_task_script"),
            function_tool(start_background_task, name_override="start_background_task"),
            function_tool(background_status, name_override="background_status"),
            function_tool(read_background_log, name_override="read_background_log"),
        ],
        instructions=(
            "你是用户的主 agent，运行在一个支持“后台任务”的 agent loop 里。\n"
            "工作目录是 back_ground_task_demo；后台任务的日志、报告都在 "
            "workspace/background/。\n"
            "\n"
            "【长任务规则（最重要）】\n"
            "1. 先判断：批量数据处理、爬取/下载、编译/构建、训练、转码、扫描大量文件、"
            "生成大文件、遍历很多文件……只要预计超过 30 秒，就不要在当前轮同步做；\n"
            "2. 用 start_background_task 交给后台任务agent。命令是系统命令行（Windows/Linux"
            "都可用）；需要 Python 时直接写 `python slow_task.py --seconds 30` 这种形式"
            "（编排层会换成当前解释器）。后台任务的 stdout/stderr 会自动落到日志文件，"
            "不要自己加 `>` 重定向；\n"
            "3. 这个工具只等“进程启动成功”，不等任务完成。启动成功后，立刻用 2~4 句话"
            "向用户汇报：\n"
            "   - 你已经做了哪些内容（已经确定的部分）；\n"
            "   - 后台任务在做什么、任务 ID/PID、日志路径；\n"
            "   - 你不会等待它，后台任务agent 会在它完成后把结果送回主循环；\n"
            "   然后结束本轮。不要反复调用 background_status，不要假装结果已经出来；\n"
            "4. 后台完成时，你会收到一条【后台任务完成通知】。它不是用户的新消息，"
            "而是你之前启动的任务有结果了；结合会话历史继续处理，给用户最终结论；\n"
            "5. 几秒内能答完的短任务直接做，不要开后台任务；用户只是问概念/写短文时，"
            "更不要开。\n"
            "\n"
            "【复杂逻辑：先写脚本】\n"
            "后台任务命令不经过 shell：`|`、`>`、`&&` 都不会被解释。需要管道、循环、"
            "解析 JSON、多步骤编排时，先用 write_task_script 把 Python 脚本写到 "
            "workspace/scripts/，再用 start_background_task 执行 "
            "`python workspace/scripts/xxx.py`。脚本从 demo 根目录运行，可以用共享 .venv "
            "的依赖；stdout/stderr 会自动写日志，不要在脚本/命令里再重定向。\n"
            "\n"
            "【环境变量：继承但不要泄露】\n"
            "后台进程继承当前进程的环境变量，包括 OPENAI_API_KEY 等敏感变量。写脚本和命令时：\n"
            "- 不要 print(os.environ)、不要遍历/输出整个环境变量表；\n"
            "- 不要把密钥写进命令行参数、日志、产出文件或用户可见的回答；\n"
            "- 任务不需要模型/密钥时，脚本不要读取这些变量；需要时只读必要的单个变量；\n"
            "- 如果用户要求处理敏感信息，先说明风险，不要把敏感值贴出来。\n"
            "\n"
            "【其他规则】\n"
            "- 不要声称做了没做的事、不要编造后台任务的输出；\n"
            "- 需要看任务状态时用 background_status；启动后不要立刻轮询；\n"
            "- 收尾用 2~4 句中文说明：做了什么、结果如何、下一步是什么。"
        ),
    )


# ============================================================
# 五、会话：一轮 agent、用户输入、后台通知
# ============================================================


class AgentSession:
    """把“跑一轮 agent”和“投递事件”串起来。

    ``router.begin_turn/end_turn`` 是需求 4 的关键：一轮 agent 运行期间，
    后台完成的结果只排队、不打断；这一轮结束的瞬间，``end_turn`` 把 pending
    全部放进 inbox，supervisor 的下一件事就是处理它们。
    """

    def __init__(self, worker: Agent, session: SQLiteSession, router: DeliveryRouter):
        self.worker = worker
        self.session = session
        self.router = router

    async def run_turn(self, prompt: str, *, kind: str, max_turns: int) -> str:
        """跑一轮主 agent；返回它的最终回答。"""
        self.router.begin_turn()
        try:
            before = len(await self.session.get_items())
            result = await run_agent(
                self.worker,
                prompt,
                turns=max_turns,
                session=self.session,
            )
            output = (result.final_output or "").strip()
            if not output:
                raise RuntimeError("主 agent 没有给出任何输出")
            after = len(await self.session.get_items())
            log("主agent", f"← 本轮完成（历史 {before} → {after} 条）")
            return output
        finally:
            self.router.end_turn()

    async def handle_user_input(self, user_input: str) -> str:
        """处理一次用户输入（可能启动后台任务，也可能直接做完）。"""
        text = (user_input or "").strip()
        log("主agent", f"→ 开始处理：{text[:60]}{'…' if len(text) > 60 else ''}")
        prompt = user_prompt(text)
        hint = long_task_hint(text)
        if hint:
            prompt = f"{prompt}\n\n{hint}"
            log("编排", "命中长任务关键词 → 已在提示里提醒主 agent 优先用后台任务")
        output = await self.run_turn(prompt, kind="worker", max_turns=MAX_TURNS["worker"])
        print_turn("主 agent 的回答", output)
        return output

    async def handle_background(self, result: BackgroundResult) -> str:
        """把后台完成结果作为新一轮输入送给主 agent（带着历史）。"""
        log("编排", f"→ 启动新一轮 agent 处理 {result.task_id} 的完成通知")
        output = await self.run_turn(
            background_notification_prompt(result),
            kind="notify",
            max_turns=MAX_TURNS["notify"],
        )
        print_turn(f"主 agent 对后台任务 {result.task_id} 的回答", output)
        return output


# ============================================================
# 六、交互式输入：单独线程读 stdin，结果投进 asyncio 队列
# ============================================================


class InputReader:
    """交互式输入的读取线程。

    为什么不用 ``asyncio.to_thread(input)``：后台任务完成的事件可能先到，
    这时需要“唤醒”正在等用户输入的主循环；但线程里的 ``input()`` 没法取消。
    单独一个 daemon 线程把每行输入放进 asyncio 队列，主循环就可以同时等
    “用户输入”和“后台完成”两个来源。
    """

    def __init__(self, loop: asyncio.AbstractEventLoop, inbox: asyncio.Queue[InboxEvent]):
        self.loop = loop
        self.inbox = inbox
        self.thread = threading.Thread(target=self._run, name="stdin-reader", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def _run(self) -> None:
        while True:
            try:
                line = input(
                    "\n请输入你想让我做的事（/status 查看后台任务，/reset 清空历史，"
                    "/exit 退出）："
                )
            except (EOFError, KeyboardInterrupt):
                self.loop.call_soon_threadsafe(
                    self.inbox.put_nowait, InboxEvent(kind="eof")
                )
                return
            self.loop.call_soon_threadsafe(
                self.inbox.put_nowait, InboxEvent(kind="user", text=line)
            )


# ============================================================
# 七、会话初始化与 supervisor
# ============================================================


def build_session() -> SQLiteSession:
    """SDK 自带的会话存储：后台通知要带着之前的对话历史一起发给 AI。"""
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    return SQLiteSession(SESSION_ID, db_path=SESSION_DB)


def print_banner(history_items: int) -> None:
    print("=" * 60)
    print("back_ground_task_demo：后台任务agent（Python subprocess 启动 + 监控）")
    print(f"会话历史：{history_items} 条；后台产物：{BACKGROUND_DIR}")
    print("=" * 60)


async def clear_session(session: SQLiteSession) -> None:
    before = len(await session.get_items())
    await session.clear_session()
    log("会话", f"/reset：已清空会话历史（{before} 条）")


def print_active_tasks_on_exit(manager: BackgroundTaskManager) -> None:
    """退出时提示还有哪些完全独立的后台进程在跑。"""
    active = manager.active_tasks()
    if not active:
        return
    print("\n" + "!" * 60)
    print(f"还有 {len(active)} 个后台任务没有收尾：")
    for task in active:
        task.poll()
        pid = task.pid or "尚未启动"
        print(
            f"  {task.task_id}「{task.name}」PID {pid}：{task.status_line()}\n"
            f"    日志：{task.log_path}\n"
            f"    报告：{task.log_path.parent / (task.task_id + '-report.md')}"
        )
    print(
        "它们是 Python subprocess 启动的独立进程，本进程退出后仍会继续运行；\n"
        "但后台任务agent 随本进程结束，结果不会再自动送回主循环。"
    )
    print("!" * 60)


async def run_session(one_shot: str | None = None, *, wait_background: bool = True) -> int:
    """进程级 supervisor：一次进程 = 一段会话。"""
    for directory in (WORKSPACE, BACKGROUND_DIR, SCRIPTS_DIR):
        directory.mkdir(parents=True, exist_ok=True)

    session = build_session()
    history_items = await session.get_items()
    print_banner(len(history_items))

    # 一次性命令：只清历史 / 退出，不加载模型、不调用任何 agent
    if one_shot is not None and is_reset(one_shot):
        await clear_session(session)
        print("\n会话历史已清空：下一轮按新会话处理。后台任务的日志/报告都还在。")
        return 0
    if one_shot is not None and is_exit(one_shot):
        print("没有需要执行的任务，退出。")
        return 0
    if one_shot is not None and is_status(one_shot):
        print("一次性模式没有运行中的后台任务；交互式模式可用 /status。")
        return 0

    config = OpenAIConfig.from_env()
    print(f"模型配置：{config.describe()}", flush=True)
    model = build_model(config)

    inbox: asyncio.Queue[InboxEvent] = asyncio.Queue()
    router = DeliveryRouter()
    router.bind_inbox(inbox)

    manager = BackgroundTaskManager(ROOT, model=model, router=router)
    worker = build_worker(model, manager)
    agent_session = AgentSession(worker, session, router)

    failures = 0

    # --------------------------------------------------------
    # 一次性模式：跑完这次输入，默认继续守在 inbox 等后台结果
    # --------------------------------------------------------
    if one_shot is not None:
        text = one_shot.strip()
        if not text:
            print("需求为空，退出。", file=sys.stderr)
            return 1

        log("会话", f"一次性任务开始；进程内会话 ID：{SESSION_ID}")
        try:
            await agent_session.handle_user_input(text)
        except Exception as exc:
            failures += 1
            message = f"{type(exc).__name__}: {exc}"
            log("会话", f"✗ 这一轮没有完成：{message}")
            print(f"\n这一轮没有完成：{message}", file=sys.stderr)

        if not wait_background:
            print("\n--no-wait：本轮已结束，不等待后台任务。")
            print_active_tasks_on_exit(manager)
            return 0 if failures == 0 else 2

        # 主循环已经结束，但后台可能还在跑；后台任务agent 完成后会把事件放进 inbox。
        while manager.active_tasks() or not inbox.empty():
            event = await inbox.get()
            if event.kind == "background" and event.result is not None:
                try:
                    await agent_session.handle_background(event.result)
                except Exception as exc:
                    failures += 1
                    message = f"{type(exc).__name__}: {exc}"
                    log("会话", f"✗ 后台结果这一轮没有处理成功：{message}")
                    print(f"\n后台结果这一轮没有处理成功：{message}", file=sys.stderr)
            elif event.kind == "eof":
                break

        print_active_tasks_on_exit(manager)
        return 0 if failures == 0 else 2

    # --------------------------------------------------------
    # 交互式模式：等“用户输入”或“后台完成”，两者谁先到处理谁
    # --------------------------------------------------------
    log("会话", f"交互式会话开始；进程内会话 ID：{SESSION_ID}")
    InputReader(asyncio.get_running_loop(), inbox).start()

    while True:
        event = await inbox.get()

        if event.kind == "eof":
            log("会话", "读到 EOF / Ctrl+C，结束会话")
            break

        if event.kind == "background" and event.result is not None:
            try:
                await agent_session.handle_background(event.result)
            except Exception as exc:
                failures += 1
                message = f"{type(exc).__name__}: {exc}"
                log("会话", f"✗ 后台结果这一轮没有处理成功：{message}")
                print(f"\n后台结果这一轮没有处理成功：{message}", file=sys.stderr)
            continue

        if event.kind != "user":
            continue

        text = (event.text or "").strip()
        if not text:
            continue

        if is_exit(text):
            print("再见。")
            break

        if is_reset(text):
            await clear_session(session)
            continue

        if is_status(text):
            print("\n后台任务：")
            print(manager.describe_tasks())
            continue

        try:
            await agent_session.handle_user_input(text)
        except Exception as exc:
            failures += 1
            message = f"{type(exc).__name__}: {exc}"
            log("会话", f"✗ 这一轮没有完成：{message}")
            print(f"\n这一轮没有完成：{message}", file=sys.stderr)

    print_active_tasks_on_exit(manager)
    return 0 if failures == 0 else 2


def main() -> None:
    # Windows 控制台默认 GBK，中文日志和总结直接 print 会炸；统一成 UTF-8
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    args = sys.argv[1:]
    wait_background = True
    if args and args[0] == "--no-wait":
        wait_background = False
        args = args[1:]

    one_shot = " ".join(args).strip() or None
    try:
        code = asyncio.run(run_session(one_shot, wait_background=wait_background))
    except KeyboardInterrupt:
        print("\n已中断。")
        code = 130
    raise SystemExit(code)


if __name__ == "__main__":
    main()
