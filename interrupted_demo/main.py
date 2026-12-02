"""interrupted_demo：用 Ctrl+C 打断 agent，并把对话历史存进 ``interrupt.md``。

需求只有三条，本文件逐条落地：

1. **Ctrl+C 能打断执行，并且真的停掉正在跑的进程**
   - 交互循环在**主线程**读输入，空闲时 Ctrl+C 直接退出；
   - agent 运行时把 SIGINT 换成自定义处理器：只做一件事——通过
     ``loop.call_soon_threadsafe`` 唤醒事件循环；由 watcher 协程调用
     ``RunResultStreaming.cancel("immediate")``（SDK 自带的中断入口）；
   - 取消会沿着工具协程传播，``CommandRunner`` 在 ``finally`` / 取消分支里
     ``Popen.kill()``；后台任务由 ``BackgroundTasks.stop_all()`` 统一清场。

2. **被打断时保存所有对话历史**
   - ``SessionHistory`` 记录每一轮的用户输入和 agent 输出；
   - 被打断的那一轮也会记：已经流式打印出来的部分文本、已经发生的工具调用、
     被停掉的命令/任务；
   - 由 ``transcript.write_interrupt_file`` 原子写入 ``interrupt.md``。

3. **打断之后继续对话，历史随输入一起发送**
   - 每次启动先读 ``interrupt.md``；有内容就作为 ``legacy`` 保留；
   - 每次 ``build_prompt`` 都把历史放在【本次用户输入】之前；
   - 进程内继续聊时，前面轮次也在同一份历史里，不会丢。

跨平台：不调用任何 Windows 专有 API。命令用 ``subprocess.Popen`` +
``program/args`` 直接启动（没有 shell），结束用 ``Popen.kill()``；
SIGINT 用标准库 ``signal``；异步等待用 ``asyncio.to_thread``。

运行：

    uv run python main.py                 # 交互式；Ctrl+C 打断，/exit 退出
    uv run python main.py "跑一个 120 秒的长任务"   # 只跑一轮
    uv run python main.py /clear          # 只删除 interrupt.md，不调用模型
"""

from __future__ import annotations

import asyncio  # 单事件循环 + 协程
import json  # 工具返回值
import signal  # Ctrl+C（标准库，跨平台）
import sys  # 标准输入输出、退出码
import time  # 计时
from dataclasses import dataclass  # 一轮的结果
from pathlib import Path  # 路径
from typing import Any, Literal  # 类型标注

from agents import Agent, Runner, function_tool  # SDK 核心
from agents.stream_events import RawResponsesStreamEvent, RunItemStreamEvent  # 流事件
from openai.types.responses import ResponseTextDeltaEvent  # 文本增量事件

from config import OpenAIConfig, build_model  # 环境变量 → 兼容网关模型
from processes import BackgroundTasks, CommandRunner, read_log_tail  # 进程管理
from transcript import (  # 会话历史 / interrupt.md
    SessionHistory,
    ToolTrace,
    Turn,
    clear_interrupt_file,
    load_history,
    write_interrupt_file,
)

# ============================================================
# 一、常量与路径
# ============================================================

BASE_DIR = Path(__file__).resolve().parent
WORKSPACE = BASE_DIR / "workspace"  # 后台任务日志等运行产物
TASKS_DIR = WORKSPACE / "tasks"  # 后台任务日志：workspace/tasks/task-01.log

# 被打断时写在这里；下一次启动 / 下一次输入会把它作为历史
INTERRUPT_FILE = BASE_DIR / "interrupt.md"

# 单轮最多让模型走多少步（含工具调用）。太小会让“先起服务再跑长任务”做不完
MAX_TURNS = 12

# 交互式退出词
EXIT_WORDS = {"exit", "quit", "q", "/exit", "/quit", "退出", "结束"}

# 终端命令
PROMPT = "\n请输入任务（/status 状态，/clear 清空历史，/stop 停止后台任务，/exit 退出）："

# 时间戳起点：日志里的 t=xx.xs 都相对进程启动
T0 = time.monotonic()


def stamp() -> str:
    """统一的日志时间前缀。"""
    return f"[t={time.monotonic() - T0:6.1f}s]"


def log(role: str, message: str) -> None:
    """带角色名的时间线日志；flush 保证管道捕获时也实时可见。"""
    print(f"{stamp()} [{role}] {message}", flush=True)


def short(value: Any, limit: int = 300) -> str:
    """把工具参数/输出压成一行，避免刷屏和撑爆历史。"""
    if isinstance(value, str):
        text = value
    elif isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False, default=str)
    else:
        text = str(value)
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


# ============================================================
# 二、工具：前台命令 + 后台任务
# ============================================================


def build_agent(
    model: Any,
    commands: CommandRunner,
    background: BackgroundTasks,
) -> Agent:
    """主 agent：给它两条真正能“跑东西”的路，打断才有东西可停。"""

    async def run_command(
        program: str,
        args: list[str] | None = None,
        timeout_seconds: int = 180,
    ) -> str:
        """在前台运行一条命令，等它结束并返回退出码、stdout、stderr。

        适合“跑一个需要几十秒的任务”这种会阻塞的场景；最多等 300 秒。
        命令不经过 shell：program 和 args 分开传，不要写管道、重定向、&&。

        Args:
            program: 程序名或路径；python / python3 / py 会自动换成当前解释器。
            args: 参数列表，例如 ["slow_task.py", "120"]。
            timeout_seconds: 超时秒数，1~300，默认 180。
        """
        result = await commands.run(program, args, timeout_seconds)
        return result.to_json()

    async def start_task(
        label: str,
        program: str,
        args: list[str] | None = None,
    ) -> str:
        """启动一个常驻后台任务，立即返回 task id；被打断时会被自动停止。

        输出写到 workspace/tasks/<task_id>.log，不占用当前命令的等待时间。
        适合“先起一个服务/监控，再去做别的事”这种持续任务。

        Args:
            label: 给人看的一句话说明，例如 "日志服务"。
            program: 程序名或路径；python 会自动换成当前解释器。
            args: 参数列表，例如 ["service_task.py"]。
        """
        try:
            task = background.start(label, program, args)
        except Exception as exc:  # noqa: BLE001 - 启动失败要原样告诉模型
            return json.dumps(
                {
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                    "hint": "检查 program/args；不要用 shell 语法。",
                },
                ensure_ascii=False,
                indent=2,
            )
        log("任务", f"已启动 {task.id}（pid {task.pid}）：{task.label}")
        return json.dumps(
            {
                "ok": True,
                "task_id": task.id,
                "pid": task.pid,
                "label": task.label,
                "command": task.command,
                "log_path": str(task.log_path),
                "status": task.status_text(),
                "hint": "任务会被 Ctrl+C 打断或 /stop 停止；用 read_task_log 看输出。",
            },
            ensure_ascii=False,
            indent=2,
        )

    async def list_tasks() -> str:
        """列出现在和过去启动过的后台任务（id、pid、状态、日志路径）。"""
        tasks = background.list()
        if not tasks:
            return "（还没有启动过后台任务）"
        lines = [
            f"- {task.id}：{task.status_text()} | 命令：{task.command} | 日志：{task.log_path}"
            for task in tasks
        ]
        return "\n".join(lines)

    async def stop_task(task_id: str) -> str:
        """停止一个后台任务（按 task_id）。

        Args:
            task_id: start_task 返回的 id，例如 "task-01"。
        """
        task = background.get(task_id)
        if task is None:
            return json.dumps(
                {"ok": False, "error": f"没有这个任务：{task_id}"},
                ensure_ascii=False,
            )
        stopped = background.stop(task_id)
        return json.dumps(
            {
                "ok": stopped,
                "task_id": task.id,
                "pid": task.pid,
                "status": task.status_text(),
            },
            ensure_ascii=False,
            indent=2,
        )

    async def read_task_log(task_id: str, max_chars: int = 3000) -> str:
        """读取后台任务日志的末尾，用来汇报进度。

        Args:
            task_id: start_task 返回的 id，例如 "task-01"。
            max_chars: 最多返回多少个字符，默认 3000。
        """
        task = background.get(task_id)
        if task is None:
            return f"没有这个任务：{task_id}"
        limit = max(200, min(8000, int(max_chars)))
        text = read_log_tail(task.log_path, limit)
        return text or "（日志还是空的）"

    instructions = (
        "你是运行在 interrupted_demo 里的助手。用户随时可能按 Ctrl+C 打断你，"
        "打断后进程会被停掉、对话历史会保存到 interrupt.md，用户之后会继续对话。\n"
        "当前目录（命令的工作目录）就是 demo 目录，里面有现成脚本：\n"
        "- slow_task.py：慢任务，例如 args=['slow_task.py','120']，持续 120 秒；\n"
        "- service_task.py：常驻任务，每秒/每两秒输出一次心跳，不会自己退出。\n"
        "你可以使用的工具：\n"
        "- run_command：前台运行一条命令并等待结束；适合会跑几十秒的长任务。\n"
        "- start_task：启动常驻后台任务，立即返回 task id；适合服务、监控这类持续任务。\n"
        "- list_tasks / stop_task / read_task_log：查看、停止、读取后台任务。\n"
        "规则：\n"
        "1. 命令必须拆成 program + args，不要写 shell 管道、重定向、&&、$变量；"
        "需要复杂逻辑时先确认现成脚本，或直接用慢任务脚本。\n"
        "2. 用户让你跑长任务/常驻任务时，真的调用工具，不要只在回答里描述；"
        "跑 slow_task.py 120 这类任务时把 timeout_seconds 设得比时长更大（如 180）。\n"
        "3. 被用户打断后不要道歉、不要猜结果；用户会继续提问，历史会被自动带上。\n"
        "4. 回答用简洁中文；汇报真实的退出码、命令输出摘要、task id，不要编造。\n"
        "5. 不要声称自己做了没做的事；工具报错就如实说明。"
    )

    return Agent(
        name="中断演示助手",
        model=model,
        tools=[
            function_tool(run_command, name_override="run_command"),
            function_tool(start_task, name_override="start_task"),
            function_tool(list_tasks, name_override="list_tasks"),
            function_tool(stop_task, name_override="stop_task"),
            function_tool(read_task_log, name_override="read_task_log"),
        ],
        instructions=instructions,
    )


# ============================================================
# 三、一轮对话：流式执行 + 自定义 SIGINT + 取消 + 落盘
# ============================================================


@dataclass
class TurnOutcome:
    """一轮执行的结果；``status`` 决定主循环怎么记录和打印。"""

    status: Literal["completed", "interrupted", "failed"]
    output: str
    stopped: list[str]
    streamed: bool = False
    error: str = ""
    duration_seconds: float = 0.0


def _stream_text(event: Any) -> str | None:
    """从流事件里取出文本增量；不是文本事件就返回 None。"""
    if isinstance(event, RawResponsesStreamEvent):
        data = event.data
        if isinstance(data, ResponseTextDeltaEvent):
            return data.delta or ""
    return None


def _tool_event(event: Any) -> tuple[str, str, str] | None:
    """把工具事件压成 ("call"|"output", 名字, 细节)；不是工具事件就返回 None。"""
    if not isinstance(event, RunItemStreamEvent):
        return None
    item = event.item
    if item.type == "tool_call_item":
        name = getattr(item, "tool_name", None) or "未知工具"
        raw = item.raw_item
        arguments = raw.get("arguments") if isinstance(raw, dict) else getattr(raw, "arguments", "")
        return "call", name, short(arguments)
    if item.type == "tool_call_output_item":
        return "output", "", short(item.output)
    return None


async def _cancel_when_interrupted(event: asyncio.Event, result: Any) -> None:
    """等 SIGINT 信号，然后调用 SDK 自己的取消入口。

    这里用 ``RunResultStreaming.cancel("immediate")``：它会取消 run loop 和
    所有工具任务、给事件队列放结束哨兵，``stream_events`` 因此正常返回，
    不需要在用户代码里抛 ``CancelledError``。
    """
    await event.wait()
    result.cancel("immediate")


async def run_turn(
    agent: Agent,
    history: SessionHistory,
    user_input: str,
    commands: CommandRunner,
    background: BackgroundTasks,
    loop: asyncio.AbstractEventLoop,
) -> TurnOutcome:
    """执行一轮，并处理“执行中按 Ctrl+C”的全部收尾。

    关键点：

    * SIGINT 处理器只负责唤醒事件循环（``call_soon_threadsafe``），真正的取消
      在 watcher 协程里做，避免在信号处理器里直接操作 asyncio 内部状态；
    * 取消后仍走正常的 ``stream_events`` 退出路径，已经打印的文本保留在
      ``text_parts`` 里；
    * 无论正常结束还是被打断，最后都把前台命令 / 后台任务清一遍。
    """
    prompt = history.build_prompt(user_input)
    interrupt_event = asyncio.Event()
    previous_handler = signal.getsignal(signal.SIGINT)
    # 信号到达瞬间的“现场”：即使子进程随后自己响应 Ctrl+C 退出，
    # 报告里仍然能列出当时正在跑的命令/任务。
    signal_snapshot: list[str] = []

    def on_sigint(signum: int, frame: Any) -> None:
        """只做线程安全的唤醒；异常处理留给 watcher。"""
        if not interrupt_event.is_set():
            signal_snapshot.extend(commands.live_commands())
            signal_snapshot.extend(background.running_descriptions())
        loop.call_soon_threadsafe(interrupt_event.set)

    signal.signal(signal.SIGINT, on_sigint)
    started = time.monotonic()
    text_parts: list[str] = []
    tools: list[ToolTrace] = []
    error = ""
    result = None
    watcher: asyncio.Task[Any] | None = None
    line_open = False

    try:
        result = Runner.run_streamed(agent, prompt, max_turns=MAX_TURNS)
        watcher = asyncio.create_task(_cancel_when_interrupted(interrupt_event, result))

        try:
            async for event in result.stream_events():
                delta = _stream_text(event)
                if delta:
                    sys.stdout.write(delta)
                    sys.stdout.flush()
                    text_parts.append(delta)
                    line_open = True
                    continue

                tool_event = _tool_event(event)
                if tool_event is None:
                    continue

                kind, name, detail = tool_event
                if kind == "call":
                    if line_open:
                        print()
                        line_open = False
                    tools.append(ToolTrace(name=name, detail=detail))
                    print(f"\n[工具调用] {name}({detail})", flush=True)
                else:
                    print(f"[工具结果] {detail}", flush=True)
        except asyncio.CancelledError:
            # 理论上不会走到这里（cancel() 不取消当前任务）；保留兜底
            error = "CancelledError"
            raise
        except Exception as exc:  # 网关/模型/工具异常
            error = f"{type(exc).__name__}: {exc}"
    except Exception as exc:
        if not error:
            error = f"{type(exc).__name__}: {exc}"
    finally:
        if line_open:
            print()
        if watcher is not None:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        signal.signal(signal.SIGINT, previous_handler)

    duration = time.monotonic() - started
    was_interrupted = interrupt_event.is_set()
    partial = "".join(text_parts).strip()

    if was_interrupted:
        stopped = commands.kill_all() + background.stop_all()
        # 信号时刻的现场也要列出：子进程可能已经自己响应 Ctrl+C 退出，
        # 只靠上面的“仍存活才杀”会漏报。
        for item in signal_snapshot:
            if item not in stopped:
                stopped.append(item)
        turn = Turn(
            user_input=user_input,
            assistant_output=partial,
            interrupted=True,
            stopped=stopped,
            tools=tools,
            error=error,
        )
        history.add(turn)
        text = write_interrupt_file(INTERRUPT_FILE, history)
        if stopped:
            print(
                f"\n[打断] 已停止 {len(stopped)} 个命令/任务，"
                f"对话历史已写入 interrupt.md（{len(text)} 字符）。"
            )
        else:
            print(
                "\n[打断] 没有仍在运行的命令/任务（子进程已随 Ctrl+C 结束），"
                f"对话历史已写入 interrupt.md（{len(text)} 字符）。"
            )
        print("[打断] 直接输入下一句话即可继续；这条输入会带上 interrupt.md 作为对话历史。")
        return TurnOutcome(
            status="interrupted",
            output=partial,
            stopped=stopped,
            streamed=bool(text_parts),
            error=error,
            duration_seconds=duration,
        )

    output = ""
    if result is not None and result.final_output is not None:
        output = str(result.final_output).strip()
    if not output:
        output = partial

    if error:
        turn = Turn(
            user_input=user_input,
            assistant_output=output,
            interrupted=False,
            tools=tools,
            error=error,
        )
        history.add(turn)
        return TurnOutcome(
            status="failed",
            output=output,
            stopped=[],
            streamed=bool(text_parts),
            error=error,
            duration_seconds=duration,
        )

    turn = Turn(
        user_input=user_input,
        assistant_output=output,
        interrupted=False,
        tools=tools,
    )
    history.add(turn)
    return TurnOutcome(
        status="completed",
        output=output,
        stopped=[],
        streamed=bool(text_parts),
        duration_seconds=duration,
    )


# ============================================================
# 四、终端交互
# ============================================================


def print_banner(history: SessionHistory) -> None:
    """启动横幅：一眼看清这次有没有可恢复的历史。"""
    print("=" * 72)
    print("interrupted_demo：按 Ctrl+C 打断 agent，历史保存到 interrupt.md")
    print(f"历史文件：{INTERRUPT_FILE}")
    print("=" * 72)
    if history.legacy:
        log(
            "会话",
            f"发现 interrupt.md（{len(history.legacy)} 字符）："
            "接下来的输入会先带上它作为对话历史",
        )
    else:
        log("会话", "没有 interrupt.md：这是全新会话，不注入历史")


def prompt_user() -> str | None:
    """读一条输入；Ctrl+C / EOF 返回 None（空闲时 Ctrl+C 视为退出）。"""
    try:
        return input(PROMPT)
    except (EOFError, KeyboardInterrupt):
        print()
        return None


def is_exit(text: str) -> bool:
    return text.strip().lower() in EXIT_WORDS


def print_help() -> None:
    print("可用命令：")
    print("  /status   查看历史轮次、interrupt.md、前台命令和后台任务")
    print("  /clear    清空内存历史并删除 interrupt.md（不停止后台任务）")
    print("  /stop     停止所有后台任务")
    print("  /exit     退出（Ctrl+C 在空闲时也可以退出）")
    print("运行中按 Ctrl+C：打断当前轮、停止命令/任务、写 interrupt.md，然后回到输入")


def print_status(
    history: SessionHistory,
    commands: CommandRunner,
    background: BackgroundTasks,
) -> None:
    """``/status``：把“历史 / 文件 / 进程”三块状态一次说清。"""
    interrupted = sum(1 for turn in history.turns if turn.interrupted)
    print(
        f"[状态] 历史轮次：{len(history.turns)}"
        f"（完成 {history.completed_count()}，打断 {interrupted}）"
    )
    if INTERRUPT_FILE.is_file():
        text = INTERRUPT_FILE.read_text(encoding="utf-8", errors="replace")
        print(f"[状态] interrupt.md：存在，{len(text)} 字符 → {INTERRUPT_FILE}")
    else:
        print("[状态] interrupt.md：不存在（不会注入历史）")

    live = commands.live_commands()
    print(f"[状态] 前台命令：{'; '.join(live) if live else '无'}")

    tasks = background.describe()
    if tasks:
        print(f"[状态] 后台任务：{len(tasks)} 个")
        for line in tasks:
            print(f"        - {line}")
    else:
        print("[状态] 后台任务：无")


# ============================================================
# 五、会话循环：一个事件循环跑到底
# ============================================================


async def _shutdown(loop: asyncio.AbstractEventLoop, model: Any) -> None:
    """收尾：取消残留任务、关模型客户端、等线程池退出。"""
    current = asyncio.current_task()
    pending = [
        task
        for task in asyncio.all_tasks()
        if task is not current and not task.done()
    ]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)

    client = getattr(model, "_client", None)
    close = getattr(client, "close", None)
    if callable(close):
        try:
            await close()
        except Exception:  # noqa: BLE001 - 收尾失败不该盖住退出码
            pass
    await loop.shutdown_default_executor()
    await loop.shutdown_asyncgens()


def run_session(one_shot: str | None = None) -> int:
    """一次进程 = 一次会话。

    只创建一个事件循环并贯穿全程：``AsyncOpenAI`` 的 httpx 客户端绑定在
    第一次使用的事件循环上，若每轮 ``asyncio.run`` 会得到
    "Event loop is closed"；这里改为 ``loop.run_until_complete`` 跑每一轮。
    """
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    TASKS_DIR.mkdir(parents=True, exist_ok=True)

    history = load_history(INTERRUPT_FILE)
    print_banner(history)

    # 一次性 /clear：不加载模型、不启动 agent
    if one_shot is not None and one_shot.strip().lower() == "/clear":
        removed = clear_interrupt_file(INTERRUPT_FILE)
        print(
            "interrupt.md 已删除。"
            if removed
            else "interrupt.md 本来就不存在，无需清理。"
        )
        return 0

    config = OpenAIConfig.from_env()
    print(f"模型配置：{config.describe()}", flush=True)
    model = build_model(config)

    commands = CommandRunner(
        BASE_DIR,
        on_start=lambda process: log("命令", f"已启动 pid {process.pid}"),
    )
    background = BackgroundTasks(BASE_DIR, TASKS_DIR)
    agent = build_agent(model, commands, background)

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    failures = 0
    turn_no = 0
    exit_code = 0

    try:
        while True:
            # ---- 1) 拿输入 ----
            if one_shot is not None:
                user_input = one_shot.strip()
                if not user_input:
                    print("需求为空，退出。", file=sys.stderr)
                    return 1
            else:
                raw = prompt_user()
                if raw is None:
                    break
                user_input = raw.strip()
                if not user_input:
                    continue

                lowered = user_input.lower()
                if is_exit(user_input):
                    print("再见。")
                    break

                if lowered == "/help":
                    print_help()
                    continue

                if lowered == "/status":
                    print_status(history, commands, background)
                    continue

                if lowered == "/clear":
                    history.clear()
                    removed = clear_interrupt_file(INTERRUPT_FILE)
                    print(
                        "内存历史已清空，interrupt.md 已删除。"
                        if removed
                        else "内存历史已清空；interrupt.md 本来就不存在。"
                    )
                    turn_no = 0
                    continue

                if lowered == "/stop":
                    stopped = background.stop_all()
                    print(
                        "已停止：" + "；".join(stopped)
                        if stopped
                        else "没有正在运行的后台任务。"
                    )
                    continue

                if user_input.startswith("/"):
                    print(f"未知命令：{user_input.split()[0]}（/help 查看可用命令）")
                    continue

            # ---- 2) 跑一轮 ----
            turn_no += 1
            pending = (
                f"（会带上历史 {len(history.legacy) + len(history.render_turns())} 字符）"
                if history.has_history
                else ""
            )
            log("会话", f"第 {turn_no} 轮开始{pending}")
            log("主agent", f"→ 处理：{short(user_input, 60)}")

            try:
                outcome = loop.run_until_complete(
                    run_turn(agent, history, user_input, commands, background, loop)
                )
            except KeyboardInterrupt:
                # 兜底：自定义信号处理器没装上/被打断在非运行路径。保存后退出，
                # 不再复用这个事件循环，避免把半取消状态带进下一轮。
                stopped = commands.kill_all() + background.stop_all()
                turn = Turn(
                    user_input=user_input,
                    interrupted=True,
                    stopped=stopped,
                    error="KeyboardInterrupt（兜底路径）",
                )
                history.add(turn)
                write_interrupt_file(INTERRUPT_FILE, history)
                print("\n[打断] 已保存历史到 interrupt.md，退出。")
                exit_code = 130
                break
            except asyncio.CancelledError:
                # 事件循环/任务被外部取消：同样按“被打断”收尾，不让进程带着
                # 半截状态直接崩掉。
                stopped = commands.kill_all() + background.stop_all()
                turn = Turn(
                    user_input=user_input,
                    interrupted=True,
                    stopped=stopped,
                    error="任务被取消（CancelledError）",
                )
                history.add(turn)
                write_interrupt_file(INTERRUPT_FILE, history)
                print("\n[打断] 任务被取消，已保存历史到 interrupt.md，退出。")
                exit_code = 130
                break
            except Exception as exc:  # noqa: BLE001
                failures += 1
                message = f"{type(exc).__name__}: {exc}"
                log("会话", f"✗ 这一轮异常：{message}")
                print(f"\n这一轮没有完成：{message}", file=sys.stderr)
                if one_shot is not None:
                    exit_code = 2
                    break
                continue

            # ---- 3) 根据结果记录/打印 ----
            if outcome.status == "interrupted":
                log(
                    "会话",
                    f"✗ 第 {turn_no} 轮被 Ctrl+C 打断；"
                    f"已停止 {len(outcome.stopped)} 个进程；历史已保存",
                )
                if one_shot is not None:
                    exit_code = 130
                    break
                continue

            if outcome.status == "failed":
                failures += 1
                log("会话", f"✗ 第 {turn_no} 轮失败：{outcome.error}")
                print(f"\n这一轮没有完成：{outcome.error}", file=sys.stderr)
                if one_shot is not None:
                    exit_code = 2
                    break
                continue

            log("会话", f"✓ 第 {turn_no} 轮完成（{outcome.duration_seconds:.1f}s）")
            if outcome.output and not outcome.streamed:
                # 有些模型/网关不吐文本增量；这时把最终回答补打一遍
                print("\n" + outcome.output)
            print(f"\n[完成] 本轮用时 {outcome.duration_seconds:.1f}s")
            if one_shot is not None:
                break
    finally:
        # 退出/异常都要清场：不能让 demo 留下后台进程
        stopped_bg = background.stop_all()
        stopped_cmd = commands.kill_all()
        if stopped_bg or stopped_cmd:
            print("\n[退出] 已停止残留进程：", flush=True)
            for item in stopped_bg + stopped_cmd:
                print(f"  - {item}", flush=True)
        try:
            loop.run_until_complete(_shutdown(loop, model))
        except Exception:  # noqa: BLE001 - 收尾失败不改变退出码
            pass
        loop.close()
        asyncio.set_event_loop(None)

    if turn_no == 0 and failures == 0:
        log("会话", "没有做任何事，退出。")
    return exit_code if failures == 0 else 2


def main() -> int:
    # Windows 控制台默认 GBK；中文日志/回答直接 print 会乱码，统一 UTF-8
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    args = sys.argv[1:]
    if args and args[0] in ("-h", "--help"):
        print(
            "用法：python main.py [问题...]\n\n"
            "  python main.py                 交互式；Ctrl+C 打断，/exit 退出\n"
            '  python main.py "跑个长任务"      只跑一轮\n'
            "  python main.py /clear          只删除 interrupt.md\n"
        )
        return 0

    one_shot = " ".join(args).strip() or None
    try:
        return run_session(one_shot)
    except KeyboardInterrupt:
        print("\n已中断。")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
