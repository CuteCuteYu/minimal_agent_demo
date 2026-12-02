"""history_demo：一个会跨会话记住事情的 agent loop。

核心只有三件事，对应需求 1/2/3：

1. **第一次进入的判断**：每次启动都先读 ``memory.md`` 的内容。
   文件不存在、或者去掉空白后为空 → 第一次进入；有任何内容 → 不是第一次。
   这个判断只决定“要不要注入记忆”和启动横幅，不会改写文件。

2. **每件事做完后单独启动「记忆agent」**：主 agent 正常跑完一次输入（= 这件事
   完全完成）之后，用 ``Runner.run`` 单开一条新对话，把「用户原始输入 + 主 agent
   输出 + 产出文件 + 当前 memory.md」交给它；它只负责压缩成一条记忆，由本文件
   追加进 ``memory.md``。它不是主 agent 自己总结自己——是另一个独立会话。

3. **下次进入先把 memory.md 发给 AI**：``task_prompt`` 每次都会把整份
   ``memory.md`` 放在【本次用户输入】**之前**，所以无论跨进程还是同一进程里的
   下一件事，主 agent 都是先读到“之前发生过什么”，再处理这次输入。

``run_session`` 里的 while 就是 agent loop：一次进程内可以连做多件事；每完成
一件，记忆 agent 就把它写进 memory.md；下次进程启动（下次会话）再读出来。

运行：

    uv run python main.py                      # 交互式，输入 /exit 退出
    uv run python main.py "帮我写一份周报"      # 只做这一件，做完退出

会话里输入 ``/clear`` 会把 memory.md 清空（不删 workspace 产出），下一次输入或
下次进程启动就按“第一次进入”处理；也可以一次性执行 ``python main.py /clear``。

退出码：0 = 全部事情完成；2 = 有事情没完成（异常/超时）；1 = 启动参数为空。
"""

from __future__ import annotations

import asyncio  # 协程调度：worker → 记忆 agent 串行 await
import datetime as dt  # 记忆条目的时间戳
import os  # 允许用 HISTORY_AGENT_TIMEOUT 覆盖单次超时
import re  # 解析 memory.md 的条目、清理模型输出
import sys  # 重设标准输出编码，避免 Windows 控制台 GBK 报错
import time  # 计时：日志里的 t=xx.xs 都相对进程启动
from dataclasses import dataclass  # 记忆快照 / 任务结果用数据类承载
from pathlib import Path  # 所有路径用 Path，不手工拼字符串
from typing import Any  # 模型对象类型标注用 Any，不依赖 SDK 内部类型

from agents import Agent, ModelSettings, Runner, function_tool  # SDK 核心入口

from config import OpenAIConfig, build_model  # 环境变量 → 兼容网关模型

# ============================================================
# 一、常量、路径与日志
# ============================================================

ROOT = Path(__file__).resolve().parent
WORKSPACE = ROOT / "workspace"  # 主 agent 产出的文件都在这里
STEPS_DIR = WORKSPACE / "steps"  # 写文件工具唯一允许落盘的目录

# 跨会话的长期记忆：需求里的“静态文件”，也是判断第一次进入的唯一依据
MEMORY_FILE = ROOT / "memory.md"

# 长度上限：单条记忆别写成长文，整份文件也别无限膨胀
MAX_ENTRY_CHARS = 600  # 一条记忆的上限（记忆 agent 被要求 3~6 行）
MAX_MEMORY_CHARS = 6000  # memory.md 整份上限；超出时丢最旧的条目
MAX_MEMORY_IN_PROMPT = 4000  # 给记忆 agent 看的旧记忆上限（避免浪费上下文）
MAX_OUTPUT_CHARS = 1600  # 喂给记忆 agent 的主 agent 输出上限
FILE_LIMIT = 12_000  # 主 agent 单个产出文件的上限（字符）

# 单次 agent 运行的硬超时（秒）；网关卡住时不让整个会话无限期停住
AGENT_TIMEOUT = float(os.environ.get("HISTORY_AGENT_TIMEOUT", "600"))

# 两个角色各自允许的模型轮数：主 agent 可能写几个文件，记忆 agent 只回一段文字
MAX_TURNS = {"worker": 12, "memory": 2}

# 交互式会话的退出词（大小写不敏感；中文没有大小写）
EXIT_WORDS = {"exit", "quit", "q", "/exit", "/quit", "退出", "结束"}

# 清空记忆的命令：只清 memory.md，不删 workspace 里的产出文件
CLEAR_COMMAND = "/clear"

# 时间戳起点：日志里所有 t=xx.xs 都相对这一刻
T0 = time.monotonic()


def stamp() -> str:
    """统一的日志时间戳前缀。"""
    return f"[t={time.monotonic() - T0:6.1f}s]"


def log(role: str, message: str) -> None:
    """带角色名的时间线日志；flush 保证被管道捕获时也能实时看到。"""
    print(f"{stamp()} [{role}] {message}", flush=True)


# ============================================================
# 二、memory.md：读取、判断第一次、追加、压缩
# ============================================================

MEMORY_TITLE = "# 长期记忆（memory.md）"
MEMORY_INTRO = (
    "> 这个文件在会话之间保留，是 agent 的长期记忆。\n"
    "> 每完成一件事，记忆 agent 会把「用户输入 + agent 输出」压缩成一条记忆追加到这里；\n"
    "> 下次进入会话时，只要这里有内容，就会在用户输入之前整份发给 AI。"
)
MEMORY_TRIM_NOTE_PREFIX = "> 更早的记忆已按长度上限省略"
MEMORY_TRIM_NOTE = MEMORY_TRIM_NOTE_PREFIX + "，仅保留最近若干条。"

_SECTION_RE = re.compile(r"(?m)^## ")  # 每条记忆都以 "## 时间戳" 开头


@dataclass
class MemorySnapshot:
    """一次会话启动时对 memory.md 的判断结果。"""

    exists: bool
    text: str
    first_time: bool  # 文件不存在或内容为空 → 第一次进入


@dataclass
class WorkerResult:
    """主 agent 一次运行的产出。"""

    output: str
    files: list[str]


@dataclass
class TaskResult:
    """一件事从开始到记忆落盘的完整结果。"""

    user_input: str
    worker_output: str
    files: list[str]
    memory_written: bool
    memory_size: int


def read_memory(path: Path | None = None) -> str:
    """读出 memory.md 的全文（去掉首尾空白）；文件不存在时返回空串。

    用 ``utf-8-sig`` 读取：用户用记事本编辑过的话文件开头可能带 BOM，
    不剥掉会让第一条记忆的 ``## `` 匹配不上（条数统计、压缩都会少一条）。
    """
    target = path or MEMORY_FILE
    if not target.is_file():
        return ""
    return target.read_text(encoding="utf-8-sig", errors="replace").strip()


def clear_memory(path: Path | None = None) -> int:
    """清空 memory.md 的全部内容，返回清空前的字符数。

    “清空”就是把文件截成 0 字节，而不是删除文件：下次启动看到的仍是一个
    存在的空文件，``load_memory`` 照样判为第一次进入（判断依据是内容，不是
    文件是否存在）。workspace 里的产出文件不动，用户想留着还能打开。
    """
    target = path or MEMORY_FILE
    before = len(read_memory(target))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("", encoding="utf-8")
    return before


def load_memory(path: Path | None = None) -> MemorySnapshot:
    """判断“是不是第一次进入这个会话”：只看 memory.md 的内容。

    * 文件不存在 → 第一次；
    * 文件存在但去掉空白后是空串 → 第一次；
    * 有任何内容 → 不是第一次，这段内容之后会被注入给 AI。

    判断只读文件，不创建、不修改——写记忆是记忆 agent 完成事情之后的事。
    """
    target = path or MEMORY_FILE
    exists = target.is_file()
    text = read_memory(target) if exists else ""
    return MemorySnapshot(exists=exists, text=text, first_time=not text.strip())


def count_memory_entries(text: str) -> int:
    """数 memory.md 里有几条记忆（以 "## " 开头的行）。"""
    return len(_SECTION_RE.findall(text or ""))


def render_memory_header() -> str:
    """新建 memory.md 时的固定表头：说明这个文件是什么、怎么用。"""
    return "\n".join([MEMORY_TITLE, "", MEMORY_INTRO])


def _strip_trim_note(header: str) -> str:
    """去掉上一次压缩留下的说明行，避免每压缩一次就多一行。"""
    lines = [line for line in header.splitlines() if not line.startswith(MEMORY_TRIM_NOTE_PREFIX)]
    return "\n".join(lines).strip()


def _join_memory(header: str, sections: list[str], trimmed: bool) -> str:
    """把表头和各条记忆拼回完整文本；``trimmed`` 时加一行“已省略”的说明。"""
    head = header.rstrip()
    if trimmed:
        head += "\n\n" + MEMORY_TRIM_NOTE
    return head + "\n\n" + "\n\n".join(sections) + "\n"


def append_memory_entry(
    existing: str,
    entry: str,
    timestamp: str,
    max_chars: int = MAX_MEMORY_CHARS,
) -> str:
    """把一条新记忆追加到已有文本末尾，返回新的 memory.md 全文（纯函数）。

    超过 ``max_chars`` 时从**最旧**的条目开始丢，并在表头后标一行说明；
    如果连最新的一条都装不下，就对整段做显式截断（带上“已截断”标记）。
    """
    body = (entry or "").strip()
    if not body:
        raise ValueError("记忆内容为空，不写入")

    section = f"## {timestamp}\n\n{body}"
    base = (existing or "").strip()

    # 新文件：先写表头，再写第一条
    if not base:
        base = render_memory_header()

    combined = base.rstrip() + "\n\n" + section
    if len(combined) + 1 <= max_chars:
        return combined + "\n"

    # 超长：拆成“表头 + 各条记忆”，从最旧的开始丢
    parts = _SECTION_RE.split(combined)
    if len(parts) > 1:
        header = _strip_trim_note(parts[0]).rstrip() or render_memory_header()
        sections = ["## " + part.strip() for part in parts[1:] if part.strip()]
    else:
        header, sections = render_memory_header(), [section]

    trimmed = False
    while len(sections) > 1:
        candidate = _join_memory(header, sections, trimmed=True)
        if len(candidate) <= max_chars:
            break
        sections.pop(0)  # 丢掉最旧的一条
        trimmed = True

    text = _join_memory(header, sections, trimmed)
    if len(text) > max_chars:
        note = "…（已截断）"
        text = text[: max(0, max_chars - len(note) - 1)].rstrip() + note + "\n"
    return text


def clean_memory_entry(raw: str) -> str:
    """清理记忆 agent 的回复：去代码围栏、去掉它自己加的标题、压到上限。

    时间戳标题由编排层统一加，所以模型自己写的 "# 记忆" 之类要剥掉，否则会
    出现两层标题；模型偶尔还会包 ``` 围栏，也一并处理。
    """
    text = (raw or "").strip()
    if not text:
        return ""

    text = re.sub(r"^```[^\n]*\n?", "", text)  # 开头围栏
    text = re.sub(r"\n?```\s*$", "", text).strip()  # 结尾围栏

    # 去掉开头的空行和标题行（只处理开头，正文里的小标题保留）
    lines = text.splitlines()
    while lines and (not lines[0].strip() or lines[0].lstrip().startswith("#")):
        lines.pop(0)
    text = "\n".join(lines).strip()
    if not text:
        return ""

    if len(text) > MAX_ENTRY_CHARS:
        note = f"\n…（记忆过长，已截断，原文 {len(text)} 字符）"
        text = text[: max(0, MAX_ENTRY_CHARS - len(note))].rstrip() + note
    return text


def fallback_memory_entry(user_input: str, output: str, files: list[str], reason: str) -> str:
    """记忆 agent 失败时的兜底：写一条原始摘录，至少别让这次事情凭空消失。"""
    produced = "、".join(files) if files else "本次没有产出文件"
    return (
        f"- 用户想要：{truncate(user_input, 160)}"
        f"\n- 结果：{truncate(output, 400)}"
        f"\n- 产出：{produced}"
        f"\n- 备注：记忆 agent 本次没有成功（{truncate(reason, 120)}），以上为自动摘录。"
    )


def append_memory_to_file(entry: str, timestamp: str) -> str:
    """把一条记忆写入 MEMORY_FILE，返回写入后的全文。"""
    text = append_memory_entry(read_memory(), entry, timestamp)
    MEMORY_FILE.parent.mkdir(parents=True, exist_ok=True)
    MEMORY_FILE.write_text(text, encoding="utf-8")
    return text


def new_timestamp() -> str:
    """记忆条目的时间戳（到秒，避免同一分钟内两件事标题相同）。"""
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ============================================================
# 三、提示词：记忆永远排在用户输入之前
# ============================================================


def render_memory_block(memory_text: str) -> str:
    """把 memory.md 渲染成“发给 AI 的一段话”；没有内容时返回空串。"""
    text = (memory_text or "").strip()
    if not text:
        return ""
    return (
        "【长期记忆 memory.md：这里记录着之前发生过什么】\n"
        f"{text}\n"
        "【长期记忆结束】"
    )


def task_prompt(user_input: str, memory_text: str) -> str:
    """一次用户输入的完整提示：记忆在前，本次输入在后。

    这就是需求 3 的落点：只要 memory.md 有内容，它一定出现在用户输入**之前**；
    没有内容时明确告诉模型“这是第一次进入”，避免它编造根本不存在的历史。
    """
    blocks: list[str] = []

    memory_block = render_memory_block(memory_text)
    if memory_block:
        blocks.append(memory_block)
    else:
        blocks.append(
            "【会话说明】memory.md 目前是空的：这是你第一次进入这个会话，"
            "没有任何历史记忆，不要假装记得之前发生的事。"
        )

    blocks.append(f"【本次用户输入】\n{user_input.strip()}")
    blocks.append("请先读懂上面的记忆（如果有），再完成本次用户输入里的事情。")
    return "\n\n".join(blocks)


def memory_prompt(
    user_input: str,
    agent_output: str,
    files: list[str],
    memory_text: str,
    timestamp: str,
) -> str:
    """交给记忆 agent 的一次性输入：这次要记的原料 + 旧记忆背景 + 输出要求。"""
    files_block = (
        "\n".join(f"- workspace/steps/{name}" for name in files)
        if files
        else "（本次没有产出文件）"
    )
    current = (memory_text or "").strip()

    return (
        "# 一件已经完成的事（请把它写成一条长期记忆）\n\n"
        f"- 完成时间：{timestamp}\n\n"
        "## 用户的原始输入\n"
        f"{truncate(user_input, 1200)}\n\n"
        "## 主 agent 的输出\n"
        f"{truncate(agent_output, MAX_OUTPUT_CHARS)}\n\n"
        "## 本次产出的文件\n"
        f"{files_block}\n\n"
        "## 现有的 memory.md（只作背景，避免重复，不要照抄）\n"
        f"{truncate(current, MAX_MEMORY_IN_PROMPT) or '（空：这是第一条记忆）'}\n\n"
        "## 你要输出的记忆\n"
        "直接输出一条中文记忆（不要调用工具、不要客套、不要加标题）：\n"
        "- 3~6 行，每行一个要点；\n"
        "- 必须写清：用户想要什么 / 主 agent 做了什么 / 结果与产出 / 遗留或下一步（没有就写“无”）；\n"
        "- 只写这次新增的事实；memory.md 里已经有的旧内容不要重复；\n"
        "- 不要编造没出现过的文件、数字或结论；\n"
        f"- 总长度控制在 {MAX_ENTRY_CHARS} 字以内。"
    )


# ============================================================
# 四、通用小工具：超时执行、截断、路径防护
# ============================================================


async def run_agent(agent: Agent, prompt: str, turns: int, timeout: float = AGENT_TIMEOUT):
    """给单次 agent 运行加超时。

    ``Runner.run`` 本身没有超时参数：网关卡住时整个 await 会一直挂着，
    整个会话就停在这里。用 ``asyncio.wait_for`` 兜一层，转成带角色名的明确错误，
    上层据此判断“这一次事情没有完成”。
    """
    try:
        return await asyncio.wait_for(Runner.run(agent, prompt, max_turns=turns), timeout=timeout)
    except asyncio.TimeoutError as exc:
        raise RuntimeError(
            f"agent「{agent.name}」本地超时取消（>{timeout:.0f}s；"
            "上游会记录为客户端断开，属本地主动取消）"
        ) from exc


def truncate(text: str, limit: int) -> str:
    """超长文本截断并标注，避免把整份内容塞进提示词。"""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n…（已截断，原文共 {len(text)} 字符）"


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


# ============================================================
# 五、两个 agent：主 agent 做事，记忆 agent 整理
# ============================================================

# 主 agent 本轮写过的文件名。工具是闭包，编排层读它来核对“到底产出了什么”。
_WRITTEN: list[str] = []


def build_worker(model: Any) -> Agent:
    """主 agent：读记忆、做这次输入里的事、把产出写到 workspace/steps/。"""

    async def write_deliverable(filename: str, content: str) -> str:
        """把这次事情的产出写成一个文件（只能落在 workspace/steps/）。

        Args:
            filename: 文件名，例如 "01_周报.md"；只能是文件名，不能带目录。
            content: 文件全文（Markdown 文本）。
        """
        if len(content) > FILE_LIMIT:
            return (
                f"内容太长（{len(content)} 字符，上限 {FILE_LIMIT}），"
                "请压到 2000 字以内；需要多份就拆成多个文件，但一次最多写 3 个。"
            )
        try:
            path = safe_child(STEPS_DIR, filename)
        except ValueError as exc:
            return f"写入失败：{exc}"
        STEPS_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        _WRITTEN.append(path.name)  # 供编排层判断“到底产出了什么”，不依赖模型自述
        return f"已写入 workspace/steps/{path.name}（{len(content)} 字符）"

    async def read_deliverable(filename: str) -> str:
        """读取之前写过的某个文件，用于补写或核对。

        Args:
            filename: 文件名，例如 "01_周报.md"。
        """
        try:
            path = safe_child(STEPS_DIR, filename)
        except ValueError as exc:
            return f"读取失败：{exc}"
        if not path.is_file():
            return f"{path.name} 不存在。"
        return truncate(path.read_text(encoding="utf-8"), 6000)

    async def list_deliverables() -> str:
        """列出 workspace/steps/ 里已有的产出文件。"""
        if not STEPS_DIR.is_dir():
            return "（还没有任何产出文件）"
        files = sorted(path.name for path in STEPS_DIR.glob("*") if path.is_file())
        return "\n".join(files) if files else "（还没有任何产出文件）"

    return Agent(
        name="主agent",
        model=model,
        # 限制单次回复长度：不设上限时模型可能一次写十几 KB 的长文，容易撞超时
        model_settings=ModelSettings(max_tokens=6000),
        tools=[
            function_tool(write_deliverable, name_override="write_deliverable"),
            function_tool(read_deliverable, name_override="read_deliverable"),
            function_tool(list_deliverables, name_override="list_deliverables"),
        ],
        instructions=(
            "你是用户的主 agent，运行在一个会跨会话记住事情的 agent loop 里。\n"
            "每次你会收到两段内容：可能有一段【长期记忆 memory.md】（之前发生过什么），"
            "然后是【本次用户输入】。\n"
            "工作要求：\n"
            "1. 先读懂长期记忆（如果有）。用户提到“上次、继续、那个”时，按记忆里的前情延续，"
            "不要假装不记得；没有记忆时就按第一次合作处理，不要编造历史；\n"
            "2. 完成本次用户输入里的事情。需要交付文件时用 write_deliverable 写到 "
            "workspace/steps/，文件名带两位编号（如 01_周报.md）；不需要文件时直接回答即可；\n"
            "3. 一次最多写 3 个文件，每个 800~2000 字，写完就停，不要为了“更完整”反复扩写；\n"
            "4. 内容要具体可交付，不要写“我将会…”“建议进一步…”这种空话；\n"
            "5. 不要声称做了没做的事、写了没写的文件；不要自己去改 memory.md；\n"
            "6. 收尾用 2~4 句中文说明：做了什么、产出哪些文件、结果如何。"
        ),
    )


def build_memory_agent(model: Any) -> Agent:
    """记忆 agent：主 agent 每完成一件事，就单独启动它整理一条记忆。

    它没有工具、没有主 agent 的对话历史，只拿到记忆 agent 提示里的原料。
    “单独启动”体现在：每次都是一次全新的 ``Runner.run`` 对话，而不是把主
    agent 的上下文续着用；这样它只对“这次发生了什么”负责，不会被主 agent
    的自述带偏。
    """
    return Agent(
        name="记忆agent",
        model=model,
        model_settings=ModelSettings(max_tokens=800),  # 只输出一小段记忆
        instructions=(
            "你是记忆整理 agent。主 agent 每完成一件事情，你都会被单独启动一次。\n"
            "你会收到：用户的原始输入、主 agent 的输出、本次产出的文件、当前 memory.md。\n"
            "你的唯一任务是：把这一次发生的事情压缩成一条简短、具体、可复用的中文记忆，"
            "直接输出文本。\n"
            "不要调用工具，不要问问题，不要输出标题、代码围栏或客套话；\n"
            "只记录事实，不要编造；memory.md 里已经有的旧内容不要重复。"
        ),
    )


# ============================================================
# 六、编排：主 agent 做完 → 记忆 agent 写 memory.md
# ============================================================


async def run_worker(worker: Agent, user_input: str, memory_text: str) -> WorkerResult:
    """跑主 agent 的一次输入；返回它的回答和真实写出的文件。"""
    _WRITTEN.clear()  # 这一件事写了什么，从零开始记
    result = await run_agent(
        worker,
        task_prompt(user_input, memory_text),
        turns=MAX_TURNS["worker"],
    )
    output = (result.final_output or "").strip()
    if not output:
        raise RuntimeError("主 agent 没有给出任何输出")
    return WorkerResult(output=output, files=sorted(set(_WRITTEN)))


async def update_memory(
    memory_agent: Agent,
    user_input: str,
    agent_output: str,
    files: list[str],
    memory_text: str,
) -> tuple[bool, int]:
    """这件事完成后：单独启动记忆 agent，把总结写进 memory.md。

    记忆 agent 失败不阻断主流程：写一条自动摘录兜底，保证这次事情在下次会话
    里至少还能被看到。返回值 = (是否写入成功, 写入后文件长度)。
    """
    timestamp = new_timestamp()
    log("记忆agent", "→ 事情已完成，单独启动记忆 agent 整理这次输入与输出")

    entry = ""
    try:
        ran = await run_agent(
            memory_agent,
            memory_prompt(user_input, agent_output, files, memory_text, timestamp),
            turns=MAX_TURNS["memory"],
        )
        entry = clean_memory_entry(ran.final_output or "")
        if not entry:
            raise RuntimeError("记忆 agent 没有给出可用的总结")
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
        log("记忆agent", f"⚠ 本次失败（{reason}），改写入自动摘录")
        entry = fallback_memory_entry(user_input, agent_output, files, reason)

    try:
        text = append_memory_to_file(entry, timestamp)
    except Exception as exc:  # 磁盘问题等；主流程已经完成，不把整件事判失败
        log("记忆agent", f"✗ 写入 memory.md 失败：{type(exc).__name__}: {exc}")
        return False, len(read_memory())

    log("记忆agent", f"← 已写入 memory.md（{count_memory_entries(text)} 条 / {len(text)} 字符）")
    return True, len(text)


async def process_task(
    worker: Agent,
    memory_agent: Agent,
    user_input: str,
    memory_text: str,
) -> TaskResult:
    """一件事的完整闭环：主 agent 做完 → 记忆 agent 总结 → 追加 memory.md。

    ``memory_text`` 是这次输入之前读到的旧记忆（可能为空）。记忆写入成功后，
    同一进程里的下一件事会重新读到它，于是“同会话内的后续任务”也能拿到前情。
    """
    result = await run_worker(worker, user_input, memory_text)
    log(
        "主agent",
        f"← 完成，产出 {len(result.files)} 个文件"
        + (f"：{', '.join(result.files)}" if result.files else ""),
    )

    wrote, size = await update_memory(
        memory_agent,
        user_input,
        result.output,
        result.files,
        memory_text,
    )
    return TaskResult(
        user_input=user_input,
        worker_output=result.output,
        files=result.files,
        memory_written=wrote,
        memory_size=size,
    )


# ============================================================
# 七、agent loop：一次进程 = 一次会话，循环处理用户的每件事
# ============================================================


def print_banner(snapshot: MemorySnapshot) -> None:
    """启动横幅：明确告诉用户这次是第一次还是会话恢复。"""
    print("=" * 60)
    print("history-demo：会跨会话记住事情的 agent loop")
    print(f"记忆文件：{MEMORY_FILE}")
    print("=" * 60)
    if snapshot.first_time:
        log("会话", "首次进入会话：memory.md 不存在或内容为空 → 这次不注入记忆")
    else:
        entries = count_memory_entries(snapshot.text)
        log(
            "会话",
            f"再次进入会话：memory.md 有 {entries} 条记忆（{len(snapshot.text)} 字符）"
            " → 每次用户输入前会先发给 AI",
        )


def prompt_user() -> str | None:
    """交互式读一条输入；Ctrl+C / EOF 返回 None 表示结束会话。"""
    try:
        return input("\n请输入你想让我做的事（/clear 清空记忆，/exit 退出）：")
    except (EOFError, KeyboardInterrupt):
        print()
        return None


def is_exit(text: str) -> bool:
    """退出词判断（大小写不敏感）。"""
    return text.strip().lower() in EXIT_WORDS


def is_clear(text: str) -> bool:
    """清空记忆命令判断：只认 /clear，避免把“clear the cache”之类的任务吞掉。"""
    return text.strip().lower() == CLEAR_COMMAND


async def run_session(one_shot: str | None = None) -> int:
    """一次会话：判断第一次 → 循环「用户输入 → 主 agent → 记忆 agent」。"""
    # 目录和记忆文件先就位；memory.md 内容为空时 load_memory 仍判为第一次
    MEMORY_FILE.parent.mkdir(parents=True, exist_ok=True)
    MEMORY_FILE.touch(exist_ok=True)
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    STEPS_DIR.mkdir(parents=True, exist_ok=True)

    snapshot = load_memory()
    print_banner(snapshot)

    # 一次性命令：python main.py /clear —— 只清记忆，不加载模型、不调用任何 agent
    if one_shot is not None and is_clear(one_shot):
        before = clear_memory()
        if before:
            print(f"\nmemory.md 已清空（原 {before} 字符）：下次进入将按第一次会话处理。", flush=True)
        else:
            print("\nmemory.md 本来就是空的，无需清理。", flush=True)
        return 0

    config = OpenAIConfig.from_env()
    print(f"模型配置：{config.describe()}", flush=True)
    model = build_model(config)

    worker = build_worker(model)
    memory_agent = build_memory_agent(model)

    failures = 0
    task_no = 0

    while True:
        # ---- 1) 拿到这次用户输入（交互式 or 命令行一次跑完）----
        if one_shot is not None:
            user_input = one_shot.strip()
            if not user_input:
                print("需求为空，退出。", file=sys.stderr)
                return 1
        else:
            raw = prompt_user()
            if raw is None:  # Ctrl+C / EOF
                break
            user_input = raw.strip()
            if not user_input:
                continue

            # /clear：清空记忆后继续会话；不占“第几件事”，也不启动任何 agent
            if is_clear(user_input):
                before = clear_memory()
                if before:
                    log("会话", f"/clear：已清空 memory.md（{before} 字符）→ 下一件事按第一次会话处理")
                    print("memory.md 已清空：从现在起，下一次输入（以及下次进入）都会当作全新的会话。")
                    task_no = 0  # 重新计数，让后续日志读起来像新会话
                else:
                    print("memory.md 已经是空的，不需要清理。")
                continue

            if is_exit(user_input):
                print("再见。")
                break

        task_no += 1

        # ---- 2) 每次输入前重新读记忆：刚写完的那条，下一件事立刻能用到 ----
        current_memory = read_memory()
        log(
            "会话",
            f"第 {task_no} 件事开始；memory.md "
            + ("有内容，会先发给 AI" if current_memory else "为空，按第一次会话处理"),
        )
        log("主agent", f"→ 开始处理：{truncate(user_input, 60)}")

        # ---- 3) 主 agent 做事 → 记忆 agent 总结 ----
        try:
            task = await process_task(worker, memory_agent, user_input, current_memory)
        except Exception as exc:
            failures += 1
            message = f"{type(exc).__name__}: {exc}"
            log("会话", f"✗ 这件事没有完成：{message}")
            print(f"\n这件事没有完成：{message}", file=sys.stderr)
            log("会话", "→ 未完成的事不写记忆")
            if one_shot is not None:
                break
            continue

        print("\n" + "=" * 60)
        print("主 agent 的回答")
        print("=" * 60)
        print(task.worker_output)
        if task.files:
            print("\n产出文件：")
            for name in task.files:
                print(f"  workspace/steps/{name}")
        if task.memory_written:
            print(f"\n记忆已更新：{MEMORY_FILE}（{task.memory_size} 字符）")
        else:
            print("\n记忆这次没有写入成功（不影响这件事本身的结果）。", file=sys.stderr)

        if one_shot is not None:
            break

    if task_no == 0 and failures == 0:
        log("会话", "没有做任何事，退出。")
    return 0 if failures == 0 else 2


def main() -> None:
    # Windows 控制台默认 GBK，中文日志和总结直接 print 会炸；统一成 UTF-8
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    one_shot = " ".join(sys.argv[1:]).strip() or None
    try:
        code = asyncio.run(run_session(one_shot))
    except KeyboardInterrupt:
        print("\n已中断。")
        code = 130
    raise SystemExit(code)


if __name__ == "__main__":
    main()
