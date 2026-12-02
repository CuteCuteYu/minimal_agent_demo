"""一句话 → 待办清单 → 逐项派发 → 每项 AI 验收 → 汇总。

三个角色（都是 OpenAI Agents SDK 里的 ``Agent``）：

    规划者 planner   读用户一句话，生成 ``workspace/todolist.md``；
                     然后**一项一项**地把任务交给执行者，最后汇总并向用户输出。
    执行者 worker    每次只收到清单里的**一项**，把本项产出写成文件，回一段总结。
    检查者 checker   每完成一项就开一次独立对话：拿执行者总结和清单里那一项比对，
                     返回严格 JSON ``{"result": 0|1, "reason": "...", "problems": [...],
                     "remaining": [...]}``——0=完成、1=未完成，未完成时必须列出
                     “具体哪里不对”和“还差什么”，这份结构就是返工指令。

一项最多执行 ``MAX_ATTEMPTS``（5）次。每次未通过都把检查者的 problems/remaining
原样带进下一轮；5 次仍不过，就把整条失败记录**上报给规划者**（第一个 agent），
由它判断原因并写一段给用户的交代，最后连同其余事项一起汇总输出。

为什么“一次只派一项”是可靠的：三个 agent 之间没有任何自动握手，全部由本文件的
Python 循环驱动——派一项、await 它跑完、跑验收、拿到 0 才进入下一项。所以这条
约束是代码保证的，不是提示词里的一句请求。

运行：

    uv run python main.py "帮我做一个个人博客上线前的准备清单"
    uv run python main.py            # 不带参数则交互式询问

退出码：0 = 全部完成；2 = 有事项用满 5 次仍未通过（部分完成）；1 = 规划阶段失败。
"""

from __future__ import annotations

import asyncio  # 协程调度：await 每个 agent，串行执行
import json  # 验收结果落盘、检查者 JSON 解析
import os  # 允许用 TODO_AGENT_TIMEOUT 覆盖单次超时
import re  # 从检查者回复里兜底抠出 JSON 对象
import shutil  # 每次运行前清空 workspace，避免上一轮产物混进来
import sys  # 重设标准输出编码，避免 Windows 控制台 GBK 报错
import time  # 计时：整体时间线与每步耗时
from dataclasses import dataclass, field  # 事项与结果用数据类承载
from pathlib import Path  # 所有路径用 Path，不手工拼字符串
from typing import Any  # 模型对象类型标注用 Any，不依赖 SDK 内部类型

from agents import Agent, ModelSettings, Runner, function_tool  # SDK 核心入口

from config import OpenAIConfig, build_model  # 环境变量 → 兼容网关模型

# ============================================================
# 一、常量与产物路径
# ============================================================

ROOT = Path(__file__).resolve().parent
WORKSPACE = ROOT / "workspace"  # 本轮所有产物都在这里，启动时清空
TODOLIST_FILE = WORKSPACE / "todolist.md"  # 规划者生成的待办清单
STEPS_DIR = WORKSPACE / "steps"  # 执行者每次的产出
CHECKS_DIR = WORKSPACE / "checks"  # 每次验收的 JSON 记录
FINAL_FILE = WORKSPACE / "final_summary.md"  # 规划者最后的总结

MAX_ITEMS = 6  # 清单最多几项：太多会让一次 demo 跑几分钟
MAX_ATTEMPTS = 5  # 单项最多执行几次；用满仍不过就上报规划者

# 单次 agent 运行的硬超时（秒）。默认给得比较宽：这个模型写长文档时一次
# 生成几千 token 很常见，压得太紧会把“正在正常生成”的请求掐断——上游
# 那边就会看到 "Client disconnected before upstream response completed"。
# 需要更快失败时用环境变量覆盖：$env:TODO_AGENT_TIMEOUT = "300"
AGENT_TIMEOUT = float(os.environ.get("TODO_AGENT_TIMEOUT", "900"))

MAX_SUMMARY_CHARS = 2000  # 喂给检查者的单段文本上限，避免上下文被撑爆
FILE_LIMIT = 12_000  # 执行者单个文件的上限（字符）；再长说明写过头了

# 三个角色各自允许的模型轮数：执行者要写文件、可能改，给得宽一点
MAX_TURNS = {"planner": 10, "worker": 14, "checker": 4}

# 时间戳起点：日志里所有 t=xx.xs 都相对这一刻
T0 = time.monotonic()


def stamp() -> str:
    """统一的日志时间戳前缀。"""
    return f"[t={time.monotonic() - T0:6.1f}s]"


def log(role: str, message: str) -> None:
    """带角色名的时间线日志；flush 保证被管道捕获时也能实时看到。"""
    print(f"{stamp()} [{role}] {message}", flush=True)


# ============================================================
# 二、数据结构
# ============================================================


@dataclass
class TodoItem:
    """待办清单里的一项：标题 + 验收标准（两者都要给检查者看）。"""

    index: int
    title: str
    detail: str


@dataclass
class CheckResult:
    """检查者一次判定的完整结果——0/1 之外，还要说清“哪里不对、还差什么”。

    ``problems`` / ``remaining`` 是返工的数据结构：它们不是给用户看的结论，
    而是下一轮直接交给执行者的指令，所以越具体越有用（指到文件、段落、缺失的小节）。

    * ``result``  0 = 已完成，1 = 未完成（按需求约定，1 才是“未完成”）
    * ``reason``  一句话结论，进日志和 JSON 记录
    * ``problems`` 具体问题：总结/产出里哪一点对不上验收标准
    * ``remaining`` 还差什么才算完成：执行者下一轮可以直接照做
    * ``parsed``  是否由合法 JSON 解析而来；解析失败时 result 按 1 处理
    """

    result: int
    reason: str
    problems: list[str] = field(default_factory=list)
    remaining: list[str] = field(default_factory=list)
    parsed: bool = True

    def to_dict(self) -> dict[str, Any]:
        """落盘用的普通字典（JSON 记录保持字段稳定，便于事后复盘）。"""
        return {
            "result": self.result,
            "reason": self.reason,
            "problems": list(self.problems),
            "remaining": list(self.remaining),
            "parsed": self.parsed,
        }

    def feedback_block(self) -> str:
        """渲染成给执行者的返工说明；没有细节时退回一句话理由。"""
        lines: list[str] = []
        if self.problems:
            lines.append("检查者指出的具体问题：")
            lines += [f"  {no}. {text}" for no, text in enumerate(self.problems, 1)]
        if self.remaining:
            lines.append("达到验收标准还差这些：")
            lines += [f"  {no}. {text}" for no, text in enumerate(self.remaining, 1)]
        if not lines:
            lines.append(f"检查者的结论：{self.reason}")
        return "\n".join(lines)


@dataclass
class ItemOutcome:
    """某一项的最终处置结果（可能经过多次尝试）。"""

    item: TodoItem
    status: str  # "done"（检查通过）/ "blocked"（用满次数仍未通过，已上报规划者）
    attempts: int
    summaries: list[str] = field(default_factory=list)  # 每次执行者的总结
    checks: list[CheckResult] = field(default_factory=list)  # 每次检查的结果
    files: list[str] = field(default_factory=list)  # 本项产出的文件名（去重后）
    escalation: str = ""  # 上报规划者后，规划者写的那段交代（只在 blocked 时非空）

    @property
    def done(self) -> bool:
        return self.status == "done"


class TodoListStore:
    """规划者写清单的落点：内存里一份、磁盘上 ``todolist.md`` 一份。

    工具只能通过 ``append`` 改它，所以清单是谁写的、写了什么，一目了然。
    """

    def __init__(self, goal: str) -> None:
        self.goal = goal
        self.items: list[TodoItem] = []
        self._lock = asyncio.Lock()  # 模型可能并行发起多次工具调用，写入串行化

    def render(self) -> str:
        """渲染成 Markdown：一项一个复选框，验收标准缩进在下面。"""
        lines = [f"# 待办清单：{self.goal}", "", f"> 由规划 agent 生成，共 {len(self.items)} 项。", ""]
        for item in self.items:
            lines.append(f"- [ ] {item.index}. {item.title}")
            lines.append(f"  验收标准：{item.detail}")
        return "\n".join(lines) + "\n"

    async def append(self, title: str, detail: str) -> str:
        """追加一项并立即重写清单文件，返回给模型的一句话回执。"""
        title, detail = title.strip(), detail.strip()
        if not title:
            return "标题为空，未写入。请给出这一项的具体标题。"
        async with self._lock:
            if len(self.items) >= MAX_ITEMS:
                return f"清单最多 {MAX_ITEMS} 项，已经写满，不要再追加。"
            if any(item.title == title for item in self.items):
                return f"清单里已经有同标题的一项：{title}，请换一个不同的任务。"

            item = TodoItem(index=len(self.items) + 1, title=title, detail=detail)
            self.items.append(item)
            TODOLIST_FILE.write_text(self.render(), encoding="utf-8")
        return f"已写入第 {item.index} 项：{title}（当前共 {item.index} 项）"

    def append_results(self, outcomes: list[ItemOutcome]) -> None:
        """全部跑完后，把执行结果追加到清单文件末尾（原始计划保持不变）。"""
        done = sum(1 for outcome in outcomes if outcome.done)
        lines = ["", "## 执行结果", "", f"共 {len(outcomes)} 项，完成 {done} 项，未完成 {len(outcomes) - done} 项。", ""]
        for outcome in outcomes:
            mark = "x" if outcome.done else " "
            verdict = "✅ 已验收" if outcome.done else "❌ 未完成（已上报规划者）"
            lines.append(
                f"- [{mark}] {outcome.item.index}. {outcome.item.title} —— {verdict}（执行 {outcome.attempts} 次）"
            )
        TODOLIST_FILE.write_text(TODOLIST_FILE.read_text(encoding="utf-8") + "\n".join(lines) + "\n", encoding="utf-8")


# ============================================================
# 三、通用小工具：超时执行、路径防护、JSON 解析
# ============================================================


async def run_agent(agent: Agent, prompt: str, turns: int, timeout: float = AGENT_TIMEOUT):
    """给单次 agent 运行加超时。

    ``Runner.run`` 本身没有超时参数：网关卡住时整个 await 会一直挂着，
    整条串行流水线就停在这里。用 ``asyncio.wait_for`` 兜一层，转成带角色名的
    明确错误，上层据此判“这一次尝试失败”。

    注意：超时 = **本地主动取消**。上游（网关）看到的是“客户端在响应完成前断开”，
    即 "Client disconnected before upstream response completed"——这不是网关故障，
    是我们不再等这次生成。默认值放宽到 900 秒，需要更快失败时用
    ``TODO_AGENT_TIMEOUT`` 覆盖。
    """
    try:
        return await asyncio.wait_for(Runner.run(agent, prompt, max_turns=turns), timeout=timeout)
    except asyncio.TimeoutError as exc:
        raise RuntimeError(
            f"agent「{agent.name}」本地超时取消（>{timeout:.0f}s；"
            "上游会记录为客户端断开，属本地主动取消）"
        ) from exc


def safe_child(root: Path, filename: str) -> Path:
    """把模型给的文件名限定在 root 目录内。

    ``Path(filename).name`` 只取最后一段，``../`` 之类直接被抹平；
    再用 ``relative_to`` 兜一次底，越界就报错而不是写到别处。
    """
    name = Path(filename.strip()).name
    if not name or name in (".", "..") or name.startswith("."):
        raise ValueError(f"文件名不合法：{filename!r}")
    target = (root / name).resolve()
    try:
        target.relative_to(root.resolve())
    except ValueError as exc:
        raise ValueError(f"路径越界：{filename!r}") from exc
    return target


_JSON_OBJECT = re.compile(r"\{.*\}", re.S)  # 括号匹配做不到，贪婪到最后一个 } 就够用


def _as_list(value: Any, limit: int = 5) -> list[str]:
    """把模型给的字段归一成 ``list[str]``。

    模型可能给字符串、字符串数组，也可能给个 null 或数字；这里只保留字符串，
    每条截到 200 字符（防止它把整篇检查意见塞进一条里），最多 ``limit`` 条。
    """
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, list):
        items = [item for item in value if isinstance(item, str)]
    else:
        return []
    return [item.strip()[:200] for item in items if item.strip()][:limit]


def parse_check(raw: str) -> CheckResult:
    """把检查者的回复解析成 :class:`CheckResult`。

    模型偶尔会包一层 ```json 围栏、或者在 JSON 前后加客套话，所以：
    先剥围栏，再直接 loads，失败就正则抠出最外层 ``{...}`` 再试一次。
    仍然解析不出合法结果时一律按 **1（未完成）** 处理——宁可让执行者重做一次，
    也不能把未完成的事项当成完成。
    """
    text = (raw or "").strip()

    # 去掉 Markdown 代码围栏：```json ... ```
    if text.startswith("```"):
        text = text.strip("`").strip()
        if text.lower().startswith("json"):
            text = text[4:].strip()

    payload: Any = None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        match = _JSON_OBJECT.search(text)
        if match:
            try:
                payload = json.loads(match.group(0))
            except json.JSONDecodeError:
                payload = None

    if not isinstance(payload, dict):
        return CheckResult(
            result=1,
            reason=f"检查者没有给出合法 JSON：{text[:120]}",
            problems=["检查者回复不是合法 JSON，本轮按未完成处理"],
            parsed=False,
        )

    raw_result = payload.get("result")
    # 只认 0 / 1（以及等价的字符串）；其他值（null、2、怪字符串）按未完成处理
    if raw_result in (0, "0"):
        result = 0
    elif raw_result in (1, "1"):
        result = 1
    else:
        return CheckResult(
            result=1,
            reason=f"result 字段不是 0/1：{raw_result!r}",
            problems=["检查者给的 result 不是约定的 0/1，本轮按未完成处理"],
            parsed=False,
        )

    reason = str(payload.get("reason") or "").strip().replace("\n", " ")[:160]
    problems = _as_list(payload.get("problems"))
    remaining = _as_list(payload.get("remaining"))

    # 判了未完成却一个问题都没列：把结论本身当问题，保证下一轮有具体依据
    if result == 1 and not problems and not remaining:
        problems = [reason or "检查者未写明问题，但判定未完成"]

    return CheckResult(
        result=result,
        reason=reason or "（检查者未给出理由）",
        problems=problems,
        remaining=remaining,
        parsed=True,
    )


def truncate(text: str, limit: int = MAX_SUMMARY_CHARS) -> str:
    """超长文本截断并标注，避免把整份文件塞进检查者的上下文。"""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n…（已截断，原文共 {len(text)} 字符）"


# ============================================================
# 四、规划者：写清单 + 最后总结 + 接手失败项
# ============================================================


def build_planner(model: Any, store: TodoListStore) -> Agent:
    """规划者：先用工具逐项写清单，最后再负责总体总结（同一个 agent 多次上场）。"""

    async def add_todo_item(title: str, detail: str) -> str:
        """向待办清单文件追加一项，并立即把文件重写一遍。

        Args:
            title: 这一项的标题，一句话说清要做什么。
            detail: 验收标准，说明做到什么程度算完成（检查者会拿它来判定）。
        """
        return await store.append(title, detail)

    # 只暴露“写一项”，模型就没有办法一次性把整份清单糊进文件里
    tools = [function_tool(add_todo_item, name_override="add_todo_item")]

    return Agent(
        name="规划者",
        model=model,
        model_settings=ModelSettings(max_tokens=5000),
        tools=tools,
        instructions=(
            "你是任务规划者，负责把用户的一句话需求拆成一份可以逐项执行的待办清单。\n"
            "工作方式：\n"
            f"1. 把总目标拆成 3~{MAX_ITEMS} 项，每项是一个独立、可交付的小任务，合起来覆盖总目标；\n"
            "2. 每一项都调用 add_todo_item 写进清单文件，一次只写一项、按执行顺序写，"
            "title 要具体可执行，detail 要写清“做到什么程度算完成”（可被检查者判断）；\n"
            "3. 不要自己执行任务，也不要替执行者描述结果——现在只产出清单；\n"
            "4. 写完最后一项后，用一行中文回复：清单已生成，共 N 项。\n"
            "5. 执行者只会产出 workspace/steps/ 下的文本文件（Markdown）：每一项的验收标准"
            "都必须能靠这些文件的内容核对，不要安排需要真实系统操作、导入数据、截图、"
            "开会预演、外部账号这类本环境做不到的事项——写成“把做法、清单、数据设计写进文件”。\n"
            "注意：用户需求若很宽泛，也要给出具体事项，不要写“调研一下”“优化一下”这类无法验收的条目。"
        ),
    )


def planner_prompt(goal: str) -> str:
    """给规划者的第一段输入：用户原话 + 拆解规则。"""
    return (
        f"用户的原始需求（一句话）：\n{goal}\n\n"
        f"请拆成 3~{MAX_ITEMS} 项待办，用 add_todo_item 逐项写入清单文件，然后回复一行确认。"
    )


def summary_prompt(goal: str, outcomes: list[ItemOutcome]) -> str:
    """给规划者的第二段输入：全部执行结果（含上报记录），要求它向用户总结。"""
    done = sum(1 for outcome in outcomes if outcome.done)
    blocks: list[str] = [
        f"清单已经全部处理完毕。原始需求：{goal}",
        f"共 {len(outcomes)} 项，完成 {done} 项，未完成 {len(outcomes) - done} 项。",
        "",
        "逐项结果：",
    ]
    for outcome in outcomes:
        blocks.append(f"{outcome.item.index}. {outcome.item.title}（验收标准：{outcome.item.detail}）")
        blocks.append(f"   状态：{'已完成' if outcome.done else '未完成'}；执行 {outcome.attempts} 次")
        last = outcome.checks[-1] if outcome.checks else None
        blocks.append(
            f"   执行者最后一次总结：{truncate(outcome.summaries[-1] if outcome.summaries else '（无）', 400)}"
        )
        blocks.append(f"   检查者最后一次判定：{json.dumps(last.to_dict(), ensure_ascii=False) if last else '（无）'}")
        if not outcome.done and outcome.checks:
            # 卡死的那几项：把每轮的问题都摊开，汇总时才有话可说
            for attempt, check in enumerate(outcome.checks, 1):
                detail = "；".join(check.problems + check.remaining) or check.reason
                blocks.append(f"      第 {attempt} 轮未通过：{detail}")
        if outcome.escalation:
            blocks.append(f"   已上报规划者时的交代：{truncate(outcome.escalation, 500)}")
        blocks.append(f"   产出文件：{', '.join(outcome.files) if outcome.files else '无'}")
    blocks += [
        "",
        "请以规划者身份向用户输出最终总结（直接输出中文，不要调用任何工具）：",
        "1. 用一两句话说明整体完成情况；",
        "2. 逐项列出做了什么、产出了哪些文件（文件在 workspace/steps/ 下）；",
        f"3. 未完成的事项（执行满 {MAX_ATTEMPTS} 次仍未通过验收）说明卡在哪里、为什么，"
        "并给出用户可以自己接手的一两步动作；",
        "4. 不要编造没有出现在上面的产出。",
    ]
    return "\n".join(blocks)


def escalation_prompt(goal: str, outcome: ItemOutcome) -> str:
    """告诉规划者“这一项试了 MAX_ATTEMPTS 次还没过”，并附上每轮的具体问题。

    这是真正的一次 agent 间消息：规划者看到的不是一句“失败了”，而是检查者
    逐轮指出的问题清单 + 执行者最后一轮的总结，所以它能判断到底是执行者没做到，
    还是当初把这一项拆得太宽——后者它可以在交代里说明，用户也能看懂。
    """
    blocks: list[str] = [
        f"# 升级上报\n第 {outcome.item.index} 项「{outcome.item.title}」已经执行 {outcome.attempts} 次，"
        "检查者每一轮都判未完成。这一项不再重试，现在需要你接手判断。",
        "",
        f"原始需求：{goal}",
        f"这一项的验收标准：{outcome.item.detail}",
        "",
        "## 检查者逐轮指出的问题",
    ]
    for attempt, check in enumerate(outcome.checks, 1):
        blocks.append(f"第 {attempt} 次（result={check.result}）：{check.reason}")
        for text in check.problems:
            blocks.append(f"    - 问题：{text}")
        for text in check.remaining:
            blocks.append(f"    - 还差：{text}")
    blocks += [
        "",
        f"## 执行者最后一轮的总结\n{truncate(outcome.summaries[-1] if outcome.summaries else '（无）', 800)}",
        "",
        "请以规划者身份直接输出中文（不要调用任何工具），写清楚三件事：",
        "1. 这一项为什么没完成——是执行者没做到，还是当初拆得太宽 / 验收标准写得不清楚；",
        "2. 后续怎么办——给用户可以自己接手的一两步具体动作（不要写“继续完善”这种空话）；",
        "3. 这段说明会原样进入最终总结，请写成对用户负责的口吻。",
    ]
    return "\n".join(blocks)


# ============================================================
# 五、执行者：每次只干一项
# ============================================================

# 执行者本轮写过的文件名。工具是闭包，编排层读它来核对“到底产出了什么”，
# 不听模型自述——检查者的证据列表也来自这里。
_WRITTEN: list[str] = []


def build_worker(model: Any) -> Agent:
    """执行者：只处理“当前这一项”，产出写成文件，最后回一段总结。

    文件工具用闭包绑定到 ``steps/`` 目录，写到哪里不靠模型自觉。
    """

    async def write_deliverable(filename: str, content: str) -> str:
        """把本项的产出写成一个文件（同一文件可覆盖重写）。

        Args:
            filename: 文件名，例如 "01_需求拆解.md"；只能是文件名，不能带目录。
            content: 文件全文（Markdown 文本）。
        """
        if len(content) > FILE_LIMIT:
            return f"内容太长（{len(content)} 字符，上限 {FILE_LIMIT}），请压缩到 1500 字以内，拆成多个文件时也保持简短。"
        try:
            path = safe_child(STEPS_DIR, filename)
        except ValueError as exc:
            return f"写入失败：{exc}"
        path.write_text(content, encoding="utf-8")
        _WRITTEN.append(path.name)  # 供编排层判断“到底产出了什么”，不依赖模型自述
        return f"已写入 {path.name}（{len(content)} 字符）"

    async def read_deliverable(filename: str) -> str:
        """读取之前写过的某个文件，用于补写或核对。

        Args:
            filename: 文件名，例如 "01_需求拆解.md"。
        """
        path = safe_child(STEPS_DIR, filename)
        if not path.is_file():
            return f"{path.name} 不存在。"
        return truncate(path.read_text(encoding="utf-8"), 6000)

    async def list_deliverables() -> str:
        """列出本项目前已有的产出文件。"""
        files = sorted(path.name for path in STEPS_DIR.glob("*") if path.is_file())
        return "\n".join(files) if files else "（还没有任何产出文件）"

    return Agent(
        name="执行者",
        model=model,
        # 限制单次回复长度：这个模型不设上限时会一次写十几 KB 的文档，
        # 生成时间一长就很容易撞上超时（进而被本地取消）。6000 token
        # 足够写 1500 字中文 + 一次工具调用。
        model_settings=ModelSettings(max_tokens=6000),
        tools=[
            function_tool(write_deliverable, name_override="write_deliverable"),
            function_tool(read_deliverable, name_override="read_deliverable"),
            function_tool(list_deliverables, name_override="list_deliverables"),
        ],
        instructions=(
            "你是任务执行者。你每次只会收到待办清单里的**一项**任务，不要主动去做别的项。\n"
            "工作要求：\n"
            "1. 只看本项的标题和验收标准，把这一项真正做出来：用 write_deliverable 写成文件，"
            "至少 1 个，文件名带两位编号（如 02_竞品对比.md）；\n"
            "2. 每份文件控制在 800~1500 字（表格和清单可以更短），一次最多写 2 个文件——"
            "写完就停，不要为了“更完整”反复扩写；\n"
            "3. 内容要具体可交付：能直接给用户看的文本，不要写“我将会…”“建议进一步…”这种空话；\n"
            "4. 不要声称写了没写过的文件；文件内容自己判断，不需要外部检索；\n"
            "5. 收尾用 2~4 句中文总结：产出了哪几个文件、每份写了什么、是否达到验收标准。"
        ),
    )


def worker_prompt(goal: str, item: TodoItem, total: int, feedback: CheckResult | None) -> str:
    """派发给执行者的“任务说明”：只含当前这一项，不含其余项。

    ``feedback`` 是上一轮检查者给的结构化返工数据，不是一句笼统的“没过”。
    """
    lines = [
        f"清单里第 {item.index} 项（共 {total} 项），只做这一项：",
        f"【本项标题】{item.title}",
        f"【验收标准】{item.detail}",
        "",
        f"（总目标仅作背景，不要越界去做其他项：{goal}）",
        "",
        "请用 write_deliverable 产出至少一个文件，然后用 2~4 句中文总结。",
    ]
    if feedback is not None:
        lines += [
            "",
            "注意：上一轮这一项的检查**没有通过**。",
            feedback.feedback_block(),
            "请逐条对着上面的问题补齐或重写文件（可以覆盖原文件），仍然只处理这一项。",
        ]
    return "\n".join(lines)


# ============================================================
# 六、检查者：一次对话只判定一项，返回标准 JSON
# ============================================================


def build_checker(model: Any) -> Agent:
    """检查者：拿到“清单里这一项 + 执行者总结 + 实际产出的文件”，给出 0/1 和具体问题。

    不用 ``output_type`` 做结构化输出：兼容网关对 ``response_format`` 的支持
    并不一致（实测会直接报 Invalid JSON）。改为让模型输出纯 JSON 文本、由
    ``parse_check`` 解析，失败即判未完成，行为可控也更好排查。
    """

    return Agent(
        name="检查者",
        model=model,
        model_settings=ModelSettings(max_tokens=800),  # 只输出一小段 JSON
        instructions=(
            "你是严格的验收检查员。每次对话只判定一项待办是否真的完成。\n"
            "你会看到：总目标、清单里这一项（标题 + 验收标准）、执行者的总结、执行者实际写入的文件列表。\n"
            "判定规则：\n"
            "- 只有当总结和产出能对上验收标准、并且确实产出了文件，才判完成；\n"
            "- 只是计划、承诺、空泛描述，或者根本没有产出文件，一律判未完成；\n"
            "- 产出很多但没覆盖验收标准的，也判未完成；\n"
            "- 只以“执行者的总结 + 实际写出的文件”为证据，不要要求本环境没有的东西"
            "（真实系统操作、截图、导入数据、会议记录）；验收标准若写了这类无法核实的要求，"
            "就按“文件里有没有写清并覆盖对应内容”来判定；\n"
            "- 不要因为语气自信就通过，要看证据。\n"
            "输出协议（必须严格遵守）：只输出一个 JSON 对象，字段固定为四个：\n"
            '{"result": 0 或 1, "reason": "不超过 40 字的结论", '
            '"problems": ["具体问题1", "具体问题2"], "remaining": ["还差什么1"]}\n'
            "- result：0 = 已完成，1 = 未完成；\n"
            "- problems：指出执行者总结/产出里**具体哪一点**对不上验收标准（指到文件、段落、缺失的小节）；\n"
            "- remaining：要达到验收标准**还差哪些动作**，写成执行者下一轮能直接照做的一条条指令；\n"
            "- result 为 0 时 problems 和 remaining 可以是空数组；result 为 1 时两者都必须至少给出一条，"
            "不要写“继续完善”“再丰富一些”这类空话；\n"
            "- 除这个 JSON 之外，不要输出任何字符。"
        ),
    )


def checker_prompt(goal: str, item: TodoItem, summary: str, files: list[str]) -> str:
    """检查者的一次性输入：只放本项 + 执行者这一轮的证据。

    文件一律渲染成 ``workspace/steps/<名字>``：写入工具已经把这个目录写死，
    但如果只给裸文件名，检查者会拿“验收标准里写的路径”去对，误判成没落盘。
    """
    files_block = (
        "\n".join(f"- workspace/steps/{name}" for name in files)
        if files
        else "（执行者这一轮没有产出任何文件）"
    )
    return (
        f"# 总目标\n{goal}\n\n"
        f"# 本次要判定的事项（第 {item.index} 项）\n"
        f"标题：{item.title}\n"
        f"验收标准：{item.detail}\n\n"
        f"# 执行者这一轮的总结\n{truncate(summary)}\n\n"
        f"# 执行者实际写入的文件（均由写入工具直接落在 workspace/steps/ 下）\n{files_block}\n\n"
        "请判定这一项是否真正完成，只输出 JSON。"
    )


# ============================================================
# 七、编排：一项一项地派发 → 执行 → 验收
# ============================================================


def reset_workspace() -> None:
    """清空并重建 workspace：上一轮的文件不能混进这一轮的证据里。"""
    if WORKSPACE.exists():
        shutil.rmtree(WORKSPACE)
    STEPS_DIR.mkdir(parents=True)
    CHECKS_DIR.mkdir(parents=True)


def _write_check_record(item: TodoItem, attempt: int, files: list[str], summary: str, check: CheckResult) -> None:
    """把一次验收落成 JSON：事后可以逐项复盘，不用回看控制台。"""
    record = {
        "item_index": item.index,
        "item_title": item.title,
        "attempt": attempt,
        "files": files,
        "executor_summary": truncate(summary, 1200),
        **check.to_dict(),
    }
    (CHECKS_DIR / f"{item.index:02d}_attempt{attempt}.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


async def escalate(planner: Agent, goal: str, outcome: ItemOutcome) -> str:
    """用满次数仍未通过时，把整条失败记录上报给规划者（第一个 agent）。

    这一步是真正的 agent 间消息：规划者看完检查者逐轮指出的问题，判断是执行者
    没做到、还是当初拆得太宽，并写一段给用户的交代。它拿到的信息比“某项失败”多，
    所以最终总结里能说清原因，而不是只报一个红叉。
    """
    log("规划者", f"⚠ 第 {outcome.item.index} 项已执行 {outcome.attempts} 次仍未通过，上报规划者")
    try:
        result = await run_agent(planner, escalation_prompt(goal, outcome), turns=MAX_TURNS["planner"])
        text = (result.final_output or "").strip()
    except Exception as exc:
        # 上报本身失败也不影响其余事项：留一条可排查的说明
        text = f"（上报规划者失败：{type(exc).__name__}: {exc}）"
    log("规划者", f"← 已接手第 {outcome.item.index} 项，写出交代（{len(text)} 字符）")
    return text


async def execute_item(
    model: Any,
    worker: Agent,
    checker: Agent,
    planner: Agent,
    goal: str,
    item: TodoItem,
    total: int,
) -> ItemOutcome:
    """跑完一项：执行者做 → 检查者判 → 不通过就带着具体问题重做，最多 MAX_ATTEMPTS 次。

    每次尝试都开新对话（``Runner.run`` 一次即一个独立会话），所以检查者不会被
    上一轮的说辞带偏；返工的依据是检查者给的 ``problems`` / ``remaining`` 数据，
    而不是一句笼统的“没过”。用满次数仍未通过时上报规划者。

    单次超时 / 网关报错只算“这一次尝试失败”，不会让整轮中断——否则第 4 项撞上
    一次网关卡顿，前面三项的成果就白跑了。
    """
    outcome = ItemOutcome(item=item, status="blocked", attempts=0)
    feedback: CheckResult | None = None

    for attempt in range(1, MAX_ATTEMPTS + 1):
        outcome.attempts = attempt
        _WRITTEN.clear()  # 这一轮写了什么，从零开始记

        # ---- 1) 派发：只把这一项交给执行者，并等它跑完 ----
        log("规划者", f"→ 第 {item.index}/{total} 项交给执行者：{item.title}（第 {attempt}/{MAX_ATTEMPTS} 次）")
        error: str | None = None
        try:
            result = await run_agent(
                worker,
                worker_prompt(goal, item, total, feedback),
                turns=MAX_TURNS["worker"],
            )
        except Exception as exc:  # 超时 / 网关错误 / 输出被截断等
            error = f"{type(exc).__name__}: {exc}"
            result = None

        summary = (result.final_output or "").strip() if result is not None else f"（执行者本轮失败：{error}）"
        produced = sorted(set(_WRITTEN))
        outcome.summaries.append(summary)
        outcome.files = produced

        if error is not None:
            log("执行者", f"✗ 本轮失败：{error}")
        else:
            log("执行者", f"← 完成，产出 {len(produced)} 个文件：{', '.join(produced) or '无'}")

        # ---- 2) 验收：立刻开一次独立对话，把总结和清单里这一项比对 ----
        if error is not None:
            # 执行者没跑完，没有可验收的东西；仍然记一条失败尝试，让次数如实累加
            check = CheckResult(
                result=1,
                reason=f"执行者本轮失败：{error}",
                problems=[f"执行者没有完成本项（{error}）"],
                remaining=["重新执行这一项"],
                parsed=False,
            )
        else:
            try:
                checked = await run_agent(
                    checker,
                    checker_prompt(goal, item, summary, produced),
                    turns=MAX_TURNS["checker"],
                )
                check = parse_check(checked.final_output or "")
            except Exception as exc:
                # 检查者自己挂了：按未完成处理（宁可多跑一轮也不放行）
                check = CheckResult(
                    result=1,
                    reason=f"检查者本轮失败：{type(exc).__name__}: {exc}",
                    problems=["检查者没有给出判定，本轮按未完成处理"],
                    remaining=["重新验收这一项"],
                    parsed=False,
                )

        outcome.checks.append(check)
        _write_check_record(item, attempt, produced, summary, check)

        verdict = "完成" if check.result == 0 else "未完成"
        log("检查者", f"第 {item.index} 项判定：result={check.result}（{verdict}）—— {check.reason}")

        if check.result == 0:
            outcome.status = "done"
            return outcome

        # 未通过：把结构化的问题清单原样交给下一轮（最后一轮就不再重试了）
        for text in check.problems:
            log("检查者", f"    · 问题：{text}")
        for text in check.remaining:
            log("检查者", f"    · 还差：{text}")
        feedback = check

    # 5 次都没过：不再重试，交给规划者判断并向用户交代
    outcome.status = "blocked"
    outcome.escalation = await escalate(planner, goal, outcome)
    return outcome


async def run(goal: str) -> int:
    """整条流水线；返回进程退出码。"""
    reset_workspace()

    config = OpenAIConfig.from_env()
    print(f"模型配置：{config.describe()}", flush=True)
    model = build_model(config)

    store = TodoListStore(goal)
    planner = build_planner(model, store)
    worker = build_worker(model)
    checker = build_checker(model)

    # ---- 第一步：规划者把一句话变成 todolist 文件 ----
    log("规划者", f"收到需求：{goal}")
    try:
        await run_agent(planner, planner_prompt(goal), turns=MAX_TURNS["planner"])
    except Exception as exc:
        print(f"\n规划阶段失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    if not store.items:
        print("\n规划者没有生成任何待办项，流程终止。", file=sys.stderr)
        return 1

    print(f"\n待办清单已生成（{len(store.items)} 项），文件：{TODOLIST_FILE}\n", flush=True)
    print(TODOLIST_FILE.read_text(encoding="utf-8"), flush=True)

    # ---- 第二步：一项一项地派发、执行、验收（串行，绝不一次全发）----
    outcomes: list[ItemOutcome] = []
    total = len(store.items)
    for item in store.items:
        outcome = await execute_item(model, worker, checker, planner, goal, item, total)
        outcomes.append(outcome)

    store.append_results(outcomes)

    # ---- 第三步：规划者汇总，向用户输出（含上报过的失败项）----
    blocked = [outcome.item.index for outcome in outcomes if not outcome.done]
    if blocked:
        log("规划者", f"有 {len(blocked)} 项未完成（第 {', '.join(map(str, blocked))} 项），汇总时会说明原因")
    else:
        log("规划者", "全部事项都已通过验收，开始汇总")

    summary_text = ""
    try:
        final = await run_agent(planner, summary_prompt(goal, outcomes), turns=MAX_TURNS["planner"])
        summary_text = (final.final_output or "").strip()
    except Exception as exc:
        # 汇总失败不该让整轮白跑：用代码把事实兜底输出
        summary_text = (
            f"（汇总阶段失败：{type(exc).__name__}: {exc}）\n"
            "可用 workspace/ 下的产物与 checks/ 下的记录自行核对。"
        )

    done = sum(1 for outcome in outcomes if outcome.done)
    header = (
        f"# 执行总结\n\n- 需求：{goal}\n"
        f"- 清单：{total} 项（完成 {done} 项，未完成 {total - done} 项）\n"
        f"- 时间线：{stamp()}\n\n"
    )
    FINAL_FILE.write_text(header + summary_text + "\n", encoding="utf-8")

    print("\n" + "=" * 60)
    print("规划者交给用户的总结")
    print("=" * 60)
    print(summary_text, flush=True)
    print(f"\n总结已保存：{FINAL_FILE}")

    # ---- 第四步：打印产物目录，跑完就能直接看 ----
    print("\n产物：")
    for path in sorted(WORKSPACE.rglob("*")):
        if path.is_file():
            print(f"  {path.relative_to(ROOT)}  ({path.stat().st_size} 字节)")

    return 0 if done == total else 2


def main() -> None:
    # Windows 控制台默认 GBK，中文日志和总结直接 print 会炸；统一成 UTF-8
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    try:
        if len(sys.argv) > 1:
            goal = " ".join(sys.argv[1:]).strip()
        else:
            goal = input("请输入一句话需求：").strip()
    except (KeyboardInterrupt, EOFError):
        raise SystemExit(130)

    if not goal:
        print("需求为空，退出。", file=sys.stderr)
        raise SystemExit(1)

    raise SystemExit(asyncio.run(run(goal)))


if __name__ == "__main__":
    main()
