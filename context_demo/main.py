"""context_demo：上下文快满时，单独启动「压缩 agent」把历史压成摘要的 agent loop。

需求拆成三件事，分别由三个角色承担：

1. **每次输出之后检查上下文长度** —— ``ContextWatcher`` 挂在 ``Runner.run`` 的
   ``hooks`` 上，模型每回一次（含工具调用那几步）就记下这一次请求真实的
   ``input_tokens``；一轮结束后 ``check_context()`` 再用会话历史估算一次，
   两者取大，得到“下一次请求大概要占多少上下文”。

2. **接近 144k 就启动独立的压缩 agent** —— 触发线默认是窗口的 90%（= 129,600）。
   到线之后``compress_history()`` 用 ``Runner.run`` **新开一条对话**，把“更早的
   历史”单独交给压缩 agent；它看不到主 agent 正在做的事，只负责把旧历史压成摘要。

3. **用摘要替换会话历史** —— 压缩 agent 只输出文字，真正的“换历史”由编排层做：
   先 ``session.clear_session()``，再 ``session.add_items([摘要, *最近几条原样消息])``。
   这样模型下一次请求看到的是“一份摘要 + 最近几条原文”，长度立刻掉到窗口的一小部分。

为什么是“另一个 agent”，而不是让主 agent 自己总结：主 agent 的上下文已经快满了，
再让它在本就快溢出的上下文里做一次总结，等于在同一个窗口里再塞一段指令和一段输出，
既压不下去、又容易把要保留的内容截断。压缩 agent 是全新会话，上下文只有“要压的那段
历史 + 一段输出要求”，预算干净。

压缩是**有损**的，所以落盘留一份原文：每次压缩都把被压掉的旧对话完整写进
``workspace/context/transcript-NN.md``，主 agent 之后可以用 ``search_archive`` 工具
按关键词回查。摘要负责“记得住”，归档负责“查得到”。

运行（PowerShell）：

    uv run python main.py                                    # 交互式
    uv run python main.py "帮我写一份周报"                    # 只做这一件
    $env:CONTEXT_WINDOW_TOKENS=6000; uv run python main.py "..."   # 小窗口，几轮就能看到压缩
    uv run python main.py /reset                             # 清空会话历史（摘要、归档不动）

退出码：0 = 正常；2 = 有轮次失败；1 = 启动参数为空。
"""

from __future__ import annotations

import asyncio  # 协程调度：主 agent 一轮 → 检查 → 压缩 agent 串行 await
import datetime as dt  # 压缩审计、归档文件的时间戳
import json  # 渲染没见过的 item 类型时兜底
import os  # 允许用环境变量调小窗口，方便演示压缩
import re  # 解析归档文件名、清理模型输出
import sys  # 重设标准输出编码，避免 Windows 控制台 GBK 报错
import time  # 计时：日志里的 t=xx.xs 都相对进程启动
from dataclasses import dataclass, field  # 阈值 / 用量 / 压缩结果都用数据类承载
from pathlib import Path  # 所有路径用 Path，不手工拼字符串
from typing import Any  # 模型对象、session item 类型标注用 Any，不依赖 SDK 内部类型

from agents import Agent, ModelSettings, Runner, function_tool  # SDK 核心入口
from agents.lifecycle import RunHooksBase  # 挂在每次模型调用上的生命周期钩子
from agents.memory import SQLiteSession  # SDK 自带的会话存储（对话历史）

from config import OpenAIConfig, build_model  # 环境变量 → 兼容网关模型

# ============================================================
# 一、常量、路径与日志
# ============================================================

ROOT = Path(__file__).resolve().parent
WORKSPACE = ROOT / "workspace"  # 运行期产物都在这里（已被根 .gitignore 忽略）
FILES_DIR = WORKSPACE / "files"  # 主 agent 交付给用户的文件
CONTEXT_DIR = WORKSPACE / "context"  # 压缩审计 + 被压掉对话的原文归档
SESSION_DB = WORKSPACE / "session.db"  # 对话历史：SQLiteSession 的落盘位置

SESSION_ID = "context-demo"  # 一个库只放这条会话；/reset 清空的就是它

# 需求里给的窗口大小；“接近”取 90%，留 10% 给压缩过程本身
DEFAULT_WINDOW_TOKENS = 144_000
DEFAULT_TRIGGER_RATIO = 0.90
DEFAULT_KEEP_RECENT_ITEMS = 6  # 压缩时原样保留的最近消息条数
DEFAULT_RECENT_BUDGET = 24_000  # 原样保留部分的上限（0 = 按窗口比例自动算）

# 压缩 agent 自己的输入也受窗口限制：最多吃掉窗口的 90%（要放得下摘要 + 输出）
COMPACT_INPUT_RATIO = 0.90
MAX_SUMMARY_CHARS = 3_000  # 摘要正文上限（约 2,000 汉字）
MAX_SUMMARY_TOKENS = 1_500  # 压缩 agent 单次回复上限
MIN_SUMMARY_CHARS = 80  # 短于这个数说明模型没干活，按失败处理
MAX_ITEM_CHARS = 4_000  # 归档 / 渲染时单条消息最多留这么多字符
_MIN_ITEM_CHARS = 240  # 截断时一条消息至少留这么多字符，别截成空壳
MAX_FILE_CHARS = 12_000  # 主 agent 单个交付文件的上限（字符）
PROMPT_OVERHEAD_TOKENS = 900  # 系统提示词 + 工具定义的大致占用

# 压缩摘要的开头标记：用来识别“会话历史的第一条是不是上一版摘要”
SUMMARY_PREFIX = "【上下文压缩摘要"

MAX_TURNS = {"worker": 12, "compress": 2}
AGENT_TIMEOUT = float(os.environ.get("CONTEXT_AGENT_TIMEOUT", "600"))
COMPACT_TIMEOUT = float(os.environ.get("CONTEXT_COMPACT_TIMEOUT", "300"))

EXIT_WORDS = {"exit", "quit", "q", "/exit", "/quit", "退出", "结束"}
RESET_COMMAND = "/reset"

# 时间戳起点：日志里所有 t=xx.xs 都相对这一刻
T0 = time.monotonic()


def stamp() -> str:
    """统一的日志时间戳前缀。"""
    return f"[t={time.monotonic() - T0:6.1f}s]"


def log(role: str, message: str) -> None:
    """带角色名的时间线日志；flush 保证被管道捕获时也能实时看到。"""
    print(f"{stamp()} [{role}] {message}", flush=True)


def new_timestamp() -> str:
    """审计/归档条目的时间戳（到秒，同一分钟内两次压缩也能区分）。"""
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def format_tokens(value: int) -> str:
    """tokens 数字加千分位，一眼能看出量级。"""
    return f"{max(0, int(value)):,}"


def truncate(text: str, limit: int) -> str:
    """超长文本截断并标注，避免把整段内容塞进提示词。"""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    note = f"…（已截断，原文 {len(text)} 字符）"
    return text[: max(0, limit - 1)].rstrip() + "\n" + note


def display_path(path: Path | str) -> str:
    """日志里显示的路径：能相对 ROOT 就相对，不能（比如测试里的临时目录）就原样。"""
    try:
        return str(Path(path).relative_to(ROOT))
    except ValueError:
        return str(path)


# ============================================================
# 二、阈值：窗口 144k、触发线 90%，都可用环境变量覆盖
# ============================================================


@dataclass(frozen=True)
class CompactionPolicy:
    """一次运行使用的上下文预算。

    ``trigger_tokens`` 是“接近窗口”的具体数字：默认 144,000 × 90% = 129,600。
    到线就压缩，不等到 144,000——因为压缩 agent 自己也要把这段历史读一遍，
    触发线必须给它的输入、摘要输出留出余量。
    """

    window_tokens: int = DEFAULT_WINDOW_TOKENS
    trigger_ratio: float = DEFAULT_TRIGGER_RATIO
    keep_recent_items: int = DEFAULT_KEEP_RECENT_ITEMS
    keep_recent_tokens: int = 0  # 0 = 自动（窗口的 15%，最多 24,000）
    trigger_override: int | None = None  # CONTEXT_TRIGGER_TOKENS 直接给绝对阈值

    @property
    def trigger_tokens(self) -> int:
        if self.trigger_override is not None:
            return max(1, self.trigger_override)
        return max(1, int(self.window_tokens * self.trigger_ratio))

    @property
    def recent_budget_tokens(self) -> int:
        """压缩后“最近几条原样保留”的 token 预算。

        默认跟着窗口走（15%，最多 24,000）：窗口调到 6,000 做演示时，保留 24,000
        就毫无意义——压缩完还是超线，等于没压。
        """
        if self.keep_recent_tokens > 0:
            return self.keep_recent_tokens
        return max(300, min(DEFAULT_RECENT_BUDGET, int(self.window_tokens * 0.15)))

    @property
    def compact_input_tokens(self) -> int:
        """压缩 agent 一次能接收的旧对话上限（按字符估算的 tokens）。"""
        return max(1_000, int(self.window_tokens * COMPACT_INPUT_RATIO))

    @classmethod
    def from_env(cls) -> "CompactionPolicy":
        """允许用环境变量调小窗口，方便在几轮之内看到压缩真的发生。

        * ``CONTEXT_WINDOW_TOKENS``  —— 窗口大小（默认 144000）
        * ``CONTEXT_TRIGGER_RATIO``  —— 触发比例（默认 0.90）
        * ``CONTEXT_TRIGGER_TOKENS`` —— 直接给触发线，优先于上面两个
        * ``CONTEXT_KEEP_RECENT_ITEMS`` / ``CONTEXT_KEEP_RECENT_TOKENS`` —— 保留多少原文
        """
        return cls(
            window_tokens=_env_int("CONTEXT_WINDOW_TOKENS", DEFAULT_WINDOW_TOKENS, minimum=1_000),
            trigger_ratio=_env_float("CONTEXT_TRIGGER_RATIO", DEFAULT_TRIGGER_RATIO),
            keep_recent_items=_env_int(
                "CONTEXT_KEEP_RECENT_ITEMS", DEFAULT_KEEP_RECENT_ITEMS, minimum=0
            ),
            keep_recent_tokens=_env_int("CONTEXT_KEEP_RECENT_TOKENS", 0, minimum=0),
            trigger_override=_env_optional_int("CONTEXT_TRIGGER_TOKENS"),
        )


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    """读一个正整数环境变量；缺失或写错都回落到默认值，不让启动失败。"""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def _env_optional_int(name: str) -> int | None:
    """读一个可缺省的正整数环境变量；没有就返回 None。"""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        return max(1, int(raw))
    except ValueError:
        return None


def _env_float(name: str, default: float) -> float:
    """读一个 (0, 1] 区间的比例环境变量；写错或越界都回落到默认值。"""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if 0 < value <= 1 else default


# ============================================================
# 三、token 估算：字符数启发式（精确值永远以网关返回的 usage 为准）
# ============================================================

# CJK（含日文假名、韩文）大致 1 字符 ≈ 1 token；其余按 4 字符 ≈ 1 token
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]")


def estimate_tokens(text: str) -> int:
    """按字符粗略估算 tokens。

    * 中文/日文/韩文：1 字符按 1 token 算（略偏保守，宁早勿晚）；
    * 其余（英文、代码、JSON）：4 字符按 1 token 算。

    这个函数只用于“会话历史”这种拿不到精确用量的场景；每次请求真实发了多少，
    由网关返回的 ``usage.input_tokens`` 告诉 ``ContextWatcher``，那边才是准的。
    """
    if not text:
        return 0
    cjk = len(_CJK_RE.findall(text))
    other = len(text) - cjk
    return cjk + (other + 3) // 4


# ============================================================
# 四、会话历史：渲染、估算、切开（旧 / 最近）
# ============================================================


def _as_mapping(item: Any) -> dict[str, Any]:
    """把一条 session item 变成普通 dict。

    正常情况下 ``SQLiteSession`` 里存的就是 dict（JSON 落盘再读出来）；这里兼容
    直接传进来的 pydantic item，方便测试和手工调用。
    """
    if isinstance(item, dict):
        return item
    dump = getattr(item, "model_dump", None)
    if callable(dump):
        try:
            return dump(exclude_none=True)
        except Exception:  # pragma: no cover - 极少数自定义类型
            return {}
    return {}


def _content_text(content: Any) -> str:
    """把 message 的 content 拉成纯文本（字符串 / 分段列表都兼容）。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
                elif isinstance(part.get("output"), str):
                    parts.append(part["output"])
        return "\n".join(part for part in parts if part)
    return "" if content is None else str(content)


def _is_summary_text(text: str) -> bool:
    """这段文本是不是一份压缩摘要（而不是普通用户消息）。"""
    return (text or "").lstrip().startswith(SUMMARY_PREFIX)


def _is_summary_item(item: Any) -> bool:
    """这条 item 是不是上一版压缩摘要。"""
    data = _as_mapping(item)
    return data.get("role") == "user" and _is_summary_text(_content_text(data.get("content")))


def _is_user_message(item: Any) -> bool:
    """是不是一条普通用户消息（压缩时唯一安全的分割点）。"""
    data = _as_mapping(item)
    return data.get("role") == "user" and not data.get("type")


def render_item(item: Any, max_chars: int | None = None) -> str | None:
    """把一条 session item 渲染成一行可读文本。

    * ``reasoning``（模型的思考过程）返回 None：它占 token 但对压缩摘要没用，
      不喂给压缩 agent，也不必写进归档；
    * 工具调用保留“调用了什么工具 + 参数”，工具结果保留全文（后续会被截断）；
    * 认不出来的类型退回 JSON，宁可难看也别丢信息。
    """
    data = _as_mapping(item)
    kind = data.get("type")
    role = data.get("role")

    if kind == "reasoning":
        return None

    if kind == "function_call":
        name = data.get("name") or "tool"
        arguments = data.get("arguments")
        if not isinstance(arguments, str):
            arguments = json.dumps(arguments, ensure_ascii=False)
        text = f"[工具调用] {name}({truncate(arguments, 800)})"
    elif kind == "function_call_output":
        output = data.get("output")
        if not isinstance(output, str):
            output = json.dumps(output, ensure_ascii=False)
        text = f"[工具结果] {output}"
    elif role in ("user", "assistant", "system", "developer"):
        body = _content_text(data.get("content"))
        label = "压缩摘要" if (role == "user" and _is_summary_text(body)) else role
        text = f"[{label}] {body}"
    else:
        text = f"[{kind or 'item'}] {json.dumps(data, ensure_ascii=False)}"

    return truncate(text, max_chars) if max_chars is not None else text.strip()


def render_transcript(items: list[Any]) -> str:
    """把一组 session item 渲染成带编号的文本，供压缩 agent 阅读 / 归档。"""
    blocks: list[str] = []
    for index, item in enumerate(items, 1):
        text = render_item(item, MAX_ITEM_CHARS)
        if text:
            blocks.append(f"### 消息 {index}\n{text}")
    return "\n\n".join(blocks)


def estimate_item_tokens(item: Any) -> int:
    """单条 item 的估算 tokens：可见文本 + 一点消息头开销。"""
    text = render_item(item, None)
    if text is None:  # reasoning：虽然不喂给压缩 agent，但它确实占主 agent 的上下文
        text = json.dumps(_as_mapping(item), ensure_ascii=False)
    return estimate_tokens(text) + 4


def estimate_history_tokens(
    items: list[Any], overhead: int = PROMPT_OVERHEAD_TOKENS
) -> int:
    """整段会话历史的估算 tokens：系统提示词 + 工具定义 + 每条消息。"""
    return int(overhead) + sum(estimate_item_tokens(item) for item in items)


def _item_chars(item: Any) -> int:
    """一条 item 里可截断文本的总字符数（用于“压最长的那条”）。"""
    data = _as_mapping(item)
    total = 0
    content = data.get("content")
    if isinstance(content, str):
        total += len(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, str):
                total += len(part)
            elif isinstance(part, dict) and isinstance(part.get("text"), str):
                total += len(part["text"])
    output = data.get("output")
    if isinstance(output, str):
        total += len(output)
    return total


def shorten_item(item: Any, max_chars: int) -> Any:
    """把一条 item 里的长文本截断到 ``max_chars``，返回新对象。

    只动“纯文本”字段（``content`` / ``output``）：
    ``function_call.arguments`` 是 JSON，截断会让下一次请求直接报错，
    所以工具调用参数和 reasoning 一律原样保留。
    """
    data = _as_mapping(item)
    if not data:
        return item

    kind = data.get("type")
    if kind in ("function_call", "reasoning"):
        return item

    copy = dict(data)
    if kind == "function_call_output" or isinstance(copy.get("output"), str):
        output = copy.get("output")
        if isinstance(output, str) and len(output) > max_chars:
            copy["output"] = truncate(output, max_chars)
        return copy if copy != data else item

    content = copy.get("content")
    if isinstance(content, str):
        if len(content) > max_chars:
            copy["content"] = truncate(content, max_chars)
    elif isinstance(content, list):
        changed = False
        parts: list[Any] = []
        for part in content:
            if isinstance(part, str) and len(part) > max_chars:
                parts.append(truncate(part, max_chars))
                changed = True
            elif isinstance(part, dict) and isinstance(part.get("text"), str):
                if len(part["text"]) > max_chars:
                    trimmed = dict(part)
                    trimmed["text"] = truncate(part["text"], max_chars)
                    parts.append(trimmed)
                    changed = True
                else:
                    parts.append(part)
            else:
                parts.append(part)
        if changed:
            copy["content"] = parts

    return copy if copy != data else item


def fit_items(items: list[Any], budget_tokens: int, keep_min_items: int = 0) -> list[Any]:
    """把一组 item 压进 ``budget_tokens``：先截长文本，再从最旧的一端整组丢。

    顺序很重要：
    1. 反复截断当前最长的那条（工具结果通常最大），每条留个下限，别截成空壳；
    2. 还超预算，就按“用户消息”为边界整组丢弃——工具调用和它的结果是成组的，
       从消息中间砍会让下一次请求带着孤立的 ``function_call_output`` 直接报错。
    """
    work = list(items)

    while work and estimate_history_tokens(work, overhead=0) > budget_tokens:
        # 从最长的那条开始试，跳过没有可截文本的（工具调用参数、reasoning）
        order = sorted(
            range(len(work)), key=lambda i: estimate_item_tokens(work[i]), reverse=True
        )
        shrunk_any = False
        for index in order:
            chars = _item_chars(work[index])
            if chars <= _MIN_ITEM_CHARS:
                continue
            shrunk = shorten_item(work[index], max(_MIN_ITEM_CHARS, chars // 2))
            if shrunk != work[index]:
                work[index] = shrunk
                shrunk_any = True
                break
        if not shrunk_any:
            break  # 能截的都截到底了，剩下的只能整组丢

    while (
        len(work) > keep_min_items
        and estimate_history_tokens(work, overhead=0) > budget_tokens
    ):
        drop = 1
        while drop < len(work) and not _is_user_message(work[drop]):
            drop += 1
        work = work[drop:]

    return work


def split_history(
    items: list[Any], keep_recent_items: int
) -> tuple[list[Any], list[Any]]:
    """把历史切成 (更早的、要压缩的) 和 (最近的、原样保留的)。

    切点必须落在一条**用户消息**上：工具调用和它的输出是一个整体，从中间切开，
    保留下来的那半段就会以 ``function_call_output`` 开头，下一次请求直接 400。

    返回的 ``recent`` 要么为空，要么第一条一定是用户消息；两个列表拼起来等于原列表。
    """
    items = list(items)
    if keep_recent_items <= 0:
        return items, []
    if len(items) <= keep_recent_items:
        return [], items

    start = len(items) - keep_recent_items
    while start > 0 and not _is_user_message(items[start]):
        start -= 1
    if start <= 0:
        return [], items  # 找不到安全切点：这一轮先不切（上层会退化处理）
    return items[:start], items[start:]


def split_leading_summary(items: list[Any]) -> tuple[str, list[Any]]:
    """把“历史开头的上一版摘要”单独拿出来。

    摘要必须无条件带到下一版里，但它不属于“这次新压掉的内容”：如果混在归档文本里，
    一旦为了塞进压缩 agent 的预算而裁掉旧条目，最先被裁掉的恰好就是最该保留的摘要。
    """
    items = list(items)
    if items and _is_summary_item(items[0]):
        summary = _content_text(_as_mapping(items[0]).get("content")).strip()
        return summary, items[1:]
    return "", items


# ============================================================
# 五、上下文体检：实测用量 + 历史估算，取大
# ============================================================


@dataclass(frozen=True)
class ContextGauge:
    """一次“体检”的结论。"""

    tokens: int  # 下一次请求大概要占多少（和触发线比较的就是它）
    measured: int  # 网关返回的实测值（最后一次请求的 input + output）
    estimated: int  # 按会话历史字符数估算的值

    def describe(self, policy: CompactionPolicy) -> str:
        percent = self.tokens / max(1, policy.trigger_tokens) * 100
        if self.measured:
            source = f"实测 {format_tokens(self.measured)} / 估算 {format_tokens(self.estimated)}"
        else:
            source = f"网关未返回用量，按历史估算 {format_tokens(self.estimated)}"
        return (
            f"本轮上下文约 {format_tokens(self.tokens)} / 触发线 "
            f"{format_tokens(policy.trigger_tokens)}"
            f"（{format_tokens(policy.window_tokens)} 的 {policy.trigger_ratio:.0%}）"
            f" = {percent:.0f}%｜{source}"
        )


def gauge_context(
    items: list[Any], measured_tokens: int, policy: CompactionPolicy
) -> ContextGauge:
    """算“现在离触发线还有多远”。

    * ``measured_tokens``：``ContextWatcher`` 从网关 usage 里记下的真实数字；
    * ``estimated``：按会话历史字符数估算，网关不报 usage 时全靠它兜底。

    两者取大：估算偏保守（中文按 1 字符 1 token），实测才是准的；取大不会让上下文
    真的溢出，代价只是可能早压一点点。
    """
    estimated = estimate_history_tokens(items)
    measured = max(0, int(measured_tokens or 0))
    tokens = max(measured, estimated) if measured else estimated
    return ContextGauge(tokens=tokens, measured=measured, estimated=estimated)


# ============================================================
# 六、两个 agent：主 agent 干活，压缩 agent 压历史
# ============================================================

# 主 agent 本轮写过的文件名。工具是闭包，编排层读它来核对“到底产出了什么”。
_WRITTEN: list[str] = []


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


def search_archive_text(
    keyword: str, max_hits: int = 5, directory: Path | None = None
) -> str:
    """在压缩归档里按关键词搜索被压掉的原始对话（纯函数，方便单测）。

    归档是 Markdown 行文本，按行做大小写不敏感匹配，命中处带上下各一行上下文。
    """
    needle = (keyword or "").strip()
    if not needle:
        return "关键词为空。"

    target = directory or CONTEXT_DIR
    if not target.is_dir():
        return "（还没有任何压缩归档）"

    limit = max(1, min(int(max_hits or 5), 10))
    hits: list[str] = []
    total = 0
    for path in sorted(target.glob("transcript-*.md")):
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line_no, line in enumerate(lines):
            if needle.lower() not in line.lower():
                continue
            total += 1
            if len(hits) < limit:
                window = "\n".join(lines[max(0, line_no - 1) : line_no + 2])
                hits.append(f"{path.name}:{line_no + 1}\n{truncate(window, 600)}")
    if not hits:
        return f"归档里没有找到“{needle}”。"
    suffix = f"\n（共多处命中，只显示前 {len(hits)} 处）" if total > len(hits) else ""
    return "\n\n".join(hits) + suffix


def build_worker(model: Any) -> Agent:
    """主 agent：带着会话历史干活，需要时查压缩归档、把交付物写到 workspace/files/。"""

    async def write_file(filename: str, content: str) -> str:
        """把交付物写成一个文件（只能落在 workspace/files/）。

        Args:
            filename: 文件名，例如 "01_周报.md"；只能是文件名，不能带目录。
            content: 文件全文（Markdown 文本）。
        """
        if len(content) > MAX_FILE_CHARS:
            return (
                f"内容太长（{len(content)} 字符，上限 {MAX_FILE_CHARS}），"
                "请压到 2000 字以内；需要多份就拆成多个文件，但一次最多写 3 个。"
            )
        try:
            path = safe_child(FILES_DIR, filename)
        except ValueError as exc:
            return f"写入失败：{exc}"
        FILES_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        _WRITTEN.append(path.name)  # 供编排层判断“到底产出了什么”，不依赖模型自述
        return f"已写入 workspace/files/{path.name}（{len(content)} 字符）"

    async def read_file(filename: str) -> str:
        """读取 workspace/files/ 里之前写过的文件，用于补写或核对。

        Args:
            filename: 文件名，例如 "01_周报.md"。
        """
        try:
            path = safe_child(FILES_DIR, filename)
        except ValueError as exc:
            return f"读取失败：{exc}"
        if not path.is_file():
            return f"{path.name} 不存在。"
        return truncate(path.read_text(encoding="utf-8"), 4_000)

    async def list_files() -> str:
        """列出 workspace/files/ 里已有的交付文件。"""
        if not FILES_DIR.is_dir():
            return "（还没有任何交付文件）"
        names = sorted(path.name for path in FILES_DIR.glob("*") if path.is_file())
        return "\n".join(names) if names else "（还没有任何交付文件）"

    async def search_archive(keyword: str, max_hits: int = 5) -> str:
        """在被压缩掉的旧对话归档里按关键词搜索，找回摘要里没有的细节。

        Args:
            keyword: 要搜的关键词（大小写不敏感），比如文件名、函数名、用户原话片段。
            max_hits: 最多返回几条命中，默认 5。
        """
        return search_archive_text(keyword, max_hits)

    return Agent(
        name="主agent",
        model=model,
        # 限制单次回复长度：不设上限时模型可能一次写十几 KB 的长文，容易撞超时
        model_settings=ModelSettings(max_tokens=6000),
        tools=[
            function_tool(write_file, name_override="write_file"),
            function_tool(read_file, name_override="read_file"),
            function_tool(list_files, name_override="list_files"),
            function_tool(search_archive, name_override="search_archive"),
        ],
        instructions=(
            "你是用户的 agent，运行在一个“上下文快满会自动压缩”的 agent loop 里。\n"
            "你的对话历史由 SDK 的 session 保存，用户这一次输入之前可能已经有很多轮；"
            "历史最前面可能出现一条【上下文压缩摘要】：那是你把更早的对话压成的工作记忆。\n"
            "工作要求：\n"
            "1. 把压缩摘要当成你自己的记忆来用：里面已有的信息不要重复问用户，"
            "也不要向用户解释“我被压缩过”“我记不清了”——直接接着做；\n"
            "2. 摘要里没有的旧细节，用 search_archive 按关键词搜被压缩掉的原始对话，"
            "不要凭空猜，也不要假装记得；\n"
            "3. 完成这次输入里的事情。需要交付文件时用 write_file 写到 workspace/files/，"
            "文件名带两位编号（如 01_周报.md）；不需要文件时直接回答；\n"
            "4. 一次最多写 3 个文件，每个 800~2000 字，写完就停，不要为了“更完整”反复扩写；\n"
            "5. 内容要具体可交付，不要写“我将会…”“建议进一步…”这种空话；\n"
            "6. 不要声称做了没做的事、写了没写的文件；收尾用 2~4 句中文说明做了什么、"
            "产出哪些文件、结果如何。"
        ),
    )


def build_compress_agent(model: Any) -> Agent:
    """压缩 agent：上下文接近触发线时，单独启动它把旧历史压成一份摘要。

    它没有工具、没有主 agent 的对话历史，每次都是一次全新的 ``Runner.run``：
    输入只有“上一版摘要 + 这次要压的旧对话 + 输出要求”，输出只有一段中文摘要。
    这样它自己的上下文是干净的，预算全部花在“读懂旧历史”上。
    """
    return Agent(
        name="压缩agent",
        model=model,
        model_settings=ModelSettings(max_tokens=MAX_SUMMARY_TOKENS),
        instructions=(
            "你是压缩整理 agent。主 agent 的上下文快满时，你才会被单独启动一次。\n"
            "你会收到：上一版摘要（可能为空）、一段即将被丢弃的旧对话、一段输出要求。\n"
            "你的唯一任务：把这段旧对话压成一份信息密度极高的中文摘要，"
            "让主 agent 读完之后能无缝接着工作。\n"
            "不要调用工具，不要问问题，不要输出标题、代码围栏、日期前缀或客套话；"
            "只输出摘要正文。不确定的细节宁可写“未提及”，也不要编造。"
        ),
    )


# ============================================================
# 七、压缩的原料：提示词、清理、兜底
# ============================================================


def compaction_prompt(
    *,
    transcript: str,
    previous_summary: str,
    covered: int,
    tokens: int,
    omitted: int,
    version: int,
) -> str:
    """交给压缩 agent 的一次性输入：旧对话全文 + 上一版摘要 + 输出要求。"""
    previous = (previous_summary or "").strip()
    previous_block = (
        f"## 上一版摘要（第 {max(1, version - 1)} 次压缩的产物，必须合并进新版，不要照抄）\n"
        f"{previous}\n\n"
        if previous
        else "## 上一版摘要\n（空：这是第一次压缩）\n\n"
    )
    omitted_note = (
        f"\n（为了不撑爆你自己的窗口，最旧的 {omitted} 条已经先省略；"
        "它们仍在归档文件里，主 agent 可以自己查。）\n"
        if omitted
        else ""
    )
    return (
        "# 任务：把主 agent 的旧对话压成一份摘要\n\n"
        f"主 agent 的上下文已经接近上限，下面这 {covered} 条旧消息（约 {format_tokens(tokens)} "
        f"tokens）即将从它的历史里删掉，只留下你写的摘要。{omitted_note}\n"
        f"{previous_block}"
        f"## 本次要压缩的旧对话（共 {covered} 条）\n"
        f"{transcript}\n\n"
        "## 输出要求\n"
        "直接输出摘要正文（中文，不要标题、不要代码围栏、不要“以下是摘要”之类的话）：\n"
        "- 按下面六节组织，每节用 `- ` 列表；没有内容的节写“无”，不要编造：\n"
        "  1. 用户的目标与约束（他到底想要什么、明确说了不要什么）；\n"
        "  2. 已完成的事（按时间顺序，一条一行：做了什么 → 结果）；\n"
        "  3. 关键事实、数字、路径、命名（原样保留，不要改写）；\n"
        "  4. 用户的偏好与纠正（他说过“不要这样”“以后都…”这类，最容易丢）；\n"
        "  5. 未完成与下一步；\n"
        "  6. 仍有效的产出文件（workspace/files/ 下的文件名）。\n"
        "- 只写旧对话里出现过的事实，不要推测；\n"
        f"- 全文控制在 {MAX_SUMMARY_CHARS} 字符以内，越短越好，但不能丢上面六类信息；\n"
        "- 不要复述对话原文，不要保留客套与过程性描述。"
    )


def clean_compaction_summary(raw: str, max_chars: int = MAX_SUMMARY_CHARS) -> str:
    """清理压缩 agent 的回复：去代码围栏、去它自己加的标题、压到上限。

    返回空串表示“这次压缩不合格”，调用方会走确定性兜底——宁可用自动摘录，
    也不要往摘要里塞一段“好的，我来帮你总结”之类没有信息量的废话。
    """
    text = (raw or "").strip()
    if not text:
        return ""

    text = re.sub(r"^```[^\n]*\n?", "", text)  # 开头围栏
    text = re.sub(r"\n?```\s*$", "", text).strip()  # 结尾围栏

    # 去掉开头的空行和标题行（只处理开头，正文里的小节标题保留）
    lines = text.splitlines()
    while lines and (not lines[0].strip() or lines[0].lstrip().startswith("#")):
        lines.pop(0)
    text = "\n".join(lines).strip()

    if len(text) < MIN_SUMMARY_CHARS:
        return ""
    if len(text) > max_chars:
        note = f"\n…（摘要过长，已截断，原文 {len(text)} 字符）"
        text = text[: max(0, max_chars - len(note))].rstrip() + note
    return text


def fallback_compaction_summary(
    items: list[Any], reason: str, transcript_name: str
) -> str:
    """压缩 agent 失败时的兜底：不调用模型，按固定规则拼一段摘录。

    信息量远不如模型写的摘要，但保证三件事：这次压缩不会因为一次失败而卡住、
    上下文确实变小了、主 agent 知道原文在哪。
    """
    users: list[str] = []
    replies: list[str] = []
    files: list[str] = []
    for item in items:
        data = _as_mapping(item)
        if data.get("role") == "user":
            users.append(_content_text(data.get("content")))
        elif data.get("role") == "assistant":
            replies.append(_content_text(data.get("content")))
        rendered = render_item(item, 1_200) or ""
        for name in re.findall(r"workspace/files/[\w.\-\u4e00-\u9fff]+", rendered):
            if name not in files:
                files.append(name)

    def bullet(title: str, values: list[str], limit: int) -> str:
        picked = [truncate(value, limit) for value in values if value.strip()][-3:]
        if not picked:
            return f"- {title}：无"
        return f"- {title}：\n" + "\n".join(f"  - {value}" for value in picked)

    lines = [
        bullet("用户曾提出", users, 300),
        bullet("agent 曾完成", replies, 500),
        bullet("提到过的产出文件", files, 120),
        f"- 备注：压缩 agent 本次没有成功（{truncate(reason, 160)}），"
        "以上是自动摘录；需要原始细节请用 search_archive 查 "
        f"context/{transcript_name}。",
    ]
    return "\n".join(line for line in lines if line)


# ============================================================
# 八、压缩的落盘：摘要 item、归档、审计
# ============================================================


def build_compression_item(
    *, version: int, covered: int, kept: int, summary: str, transcript_name: str
) -> dict[str, Any]:
    """构造“替换历史用的那一条消息”。

    它是一条 ``role=user`` 的普通消息（不是系统消息）：各家兼容网关对 system 消息
    的位置限制不一样，user 消息最保险；内容里写清楚这是什么东西，模型才不会把它
    当成用户新提的要求。
    """
    header = (
        f"{SUMMARY_PREFIX} · 第 {version} 次 · 覆盖 {covered} 条更早的消息】\n"
        "这是你自己的工作记忆：更早的对话已经被压缩成下面这份摘要，"
        f"最近 {kept} 条消息仍原样保留在后面。\n"
        f"需要查原始细节时，用 search_archive 在 context/{transcript_name} 里搜索。\n\n"
    )
    return {"role": "user", "content": header + (summary or "").strip()}


def next_compaction_version(directory: Path | None = None) -> int:
    """本次是该目录里的第几次压缩：看已有几份 compact-NN.md。"""
    target = directory or CONTEXT_DIR
    if not target.is_dir():
        return 1
    versions = []
    for path in target.glob("compact-*.md"):
        match = re.match(r"compact-(\d+)\.md$", path.name)
        if match:
            versions.append(int(match.group(1)))
    return max(versions, default=0) + 1


def write_transcript(
    version: int, items: list[Any], previous_summary: str
) -> Path:
    """把被压缩掉的旧对话完整写进归档，供 search_archive 回查。

    落盘可以很大方（磁盘不要钱，上下文才要钱）：归档写全文，只对单条做
    4,000 字符的上限，避免一个巨大的工具输出把文件撑爆。
    """
    CONTEXT_DIR.mkdir(parents=True, exist_ok=True)
    path = CONTEXT_DIR / f"transcript-{version:02d}.md"
    blocks = [
        f"# 已压缩对话全文（第 {version} 次压缩）",
        "",
        f"- 时间：{new_timestamp()}",
        f"- 条数：{len(items)}",
        "",
        "> 这些消息已经被压缩摘要替代；摘要负责“记得住”，这份归档负责“查得到”。",
        "",
    ]
    if previous_summary:
        blocks += ["## 上一版摘要（本次已合并进新摘要）", "", previous_summary, ""]
    blocks.append(render_transcript(items))
    path.write_text("\n".join(blocks).rstrip() + "\n", encoding="utf-8")
    return path


def write_compaction_audit(
    *,
    version: int,
    policy: CompactionPolicy,
    before_items: int,
    after_items: int,
    before_tokens: int,
    after_tokens: int,
    covered: int,
    kept: int,
    used_fallback: bool,
    summary: str,
    transcript_name: str,
) -> Path:
    """写一份压缩审计：这次为什么压、压掉了什么、压完多大、模型看到的是哪版摘要。"""
    CONTEXT_DIR.mkdir(parents=True, exist_ok=True)
    path = CONTEXT_DIR / f"compact-{version:02d}.md"
    lines = [
        f"# 上下文压缩 #{version}",
        "",
        f"- 时间：{new_timestamp()}",
        f"- 触发线：{format_tokens(policy.trigger_tokens)} tokens"
        f"（窗口 {format_tokens(policy.window_tokens)} × {policy.trigger_ratio:.0%}）",
        f"- 压缩前：{before_items} 条历史 / 约 {format_tokens(before_tokens)} tokens",
        f"- 压缩后：{after_items} 条历史 / 约 {format_tokens(after_tokens)} tokens",
        f"- 覆盖：{covered} 条更早的消息（已归入摘要）",
        f"- 原样保留：最近 {kept} 条",
        f"- 摘要来源：{'确定性兜底（压缩 agent 失败）' if used_fallback else '压缩 agent'}",
        f"- 原文归档：context/{transcript_name}",
        "",
        "## 放进模型上下文的摘要",
        "",
        summary.strip(),
        "",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


async def apply_compaction(
    session: Any, summary_item: dict[str, Any], recent_items: list[Any]
) -> None:
    """用“摘要 + 最近几条原文”替换整个会话历史。

    这是“压缩”真正生效的一步，也是唯一会动 session 的地方：
    ``clear_session()`` 清空历史，``add_items()`` 写回新历史。下一次 ``Runner.run``
    读到的就是这段短历史了。
    """
    await session.clear_session()
    await session.add_items([summary_item, *recent_items])


# ============================================================
# 九、一轮对话：跑主 agent，记下这次真实用了多少 tokens
# ============================================================


class ContextWatcher(RunHooksBase):
    """挂在 ``Runner.run(hooks=...)`` 上的上下文探针。

    模型每回一次（包括“决定调用工具”的那几步），``on_llm_end`` 都会拿到这次请求的
    ``ModelResponse.usage``：``input_tokens`` 就是这一次实际发出去的上下文长度。
    一轮里可能有多次请求，取最大的那个；同时记下最后一次的输入/输出，用来推算
    “下一轮大概要占多少”。
    """

    def __init__(self, policy: CompactionPolicy) -> None:
        self.policy = policy
        self.requests = 0
        self.max_input_tokens = 0
        self.last_input_tokens = 0
        self.last_output_tokens = 0
        self.crossed = False  # 本轮里是否有一次请求已经到触发线

    async def on_llm_end(self, context: Any, agent: Any, response: Any) -> None:
        usage = getattr(response, "usage", None)
        if usage is None:
            return
        input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
        output_tokens = int(getattr(usage, "output_tokens", 0) or 0)

        self.requests += 1
        self.max_input_tokens = max(self.max_input_tokens, input_tokens)
        self.last_input_tokens = input_tokens
        self.last_output_tokens = output_tokens
        if input_tokens + output_tokens >= self.policy.trigger_tokens:
            self.crossed = True


@dataclass
class TurnResult:
    """一轮主 agent 运行的产出。"""

    output: str
    requests: int  # 这一轮发了几次模型请求（含工具调用的中间步）
    max_input_tokens: int
    last_input_tokens: int
    last_output_tokens: int
    files: list[str] = field(default_factory=list)  # 这一轮真实写出的文件

    @property
    def measured_tokens(self) -> int:
        """下一次请求的实测下界：最后一次请求的输入 + 这次请求新产出的内容。"""
        return max(self.max_input_tokens, self.last_input_tokens + self.last_output_tokens)


async def run_agent(
    agent: Agent,
    prompt: str,
    turns: int,
    *,
    hooks: Any = None,
    session: Any = None,
    timeout: float = AGENT_TIMEOUT,
):
    """给单次 agent 运行加超时。

    ``Runner.run`` 本身没有超时参数：网关卡住时整个 await 会一直挂着，
    整个会话就停在这里。用 ``asyncio.wait_for`` 兜一层，转成带角色名的明确错误，
    上层据此判断“这一轮没有完成”。
    """
    try:
        return await asyncio.wait_for(
            Runner.run(agent, prompt, max_turns=turns, hooks=hooks, session=session),
            timeout=timeout,
        )
    except asyncio.TimeoutError as exc:
        raise RuntimeError(
            f"agent「{agent.name}」本地超时取消（>{timeout:.0f}s；"
            "上游会记录为客户端断开，属本地主动取消）"
        ) from exc


async def run_turn(
    worker: Agent, prompt: str, session: Any, policy: CompactionPolicy
) -> TurnResult:
    """跑主 agent 的一轮：带 session（历史由 SDK 管）、带探针（记用量）。"""
    watcher = ContextWatcher(policy)
    _WRITTEN.clear()  # 这一轮写了什么，从零开始记
    result = await run_agent(
        worker,
        prompt,
        MAX_TURNS["worker"],
        hooks=watcher,
        session=session,
    )
    output = (result.final_output or "").strip()
    if not output:
        raise RuntimeError("主 agent 没有给出任何输出")
    return TurnResult(
        output=output,
        requests=watcher.requests,
        max_input_tokens=watcher.max_input_tokens,
        last_input_tokens=watcher.last_input_tokens,
        last_output_tokens=watcher.last_output_tokens,
        files=sorted(set(_WRITTEN)),
    )


# ============================================================
# 十、核心：检查上下文 → 到线就启动压缩 agent → 换掉历史
# ============================================================


@dataclass
class CompactionResult:
    """一次压缩的完整结果，用于日志、返回值与测试断言。"""

    version: int
    before_items: int
    after_items: int
    before_tokens: int
    after_tokens: int
    covered: int
    kept: int
    used_fallback: bool
    audit_path: Path
    transcript_path: Path

    def describe(self) -> str:
        fallback = "，兜底摘要" if self.used_fallback else ""
        return (
            f"第 {self.version} 次压缩：{self.before_items} 条 / "
            f"{format_tokens(self.before_tokens)} tokens → {self.after_items} 条 / "
            f"{format_tokens(self.after_tokens)} tokens"
            f"（摘要覆盖 {self.covered} 条，原样保留 {self.kept} 条{fallback}）"
        )


async def compress_history(
    *,
    session: Any,
    items: list[Any],
    gauge: ContextGauge,
    policy: CompactionPolicy,
    compress_agent: Agent,
    version: int,
) -> CompactionResult:
    """压缩一次：切分 → 归档全文 → 压缩 agent 写摘要 → 用摘要替换历史。

    顺序是刻意安排的：
    1. 先切分，并且只把“更早的”那部分交给压缩 agent——最近的几轮原样保留，
       细节不经过模型转述；
    2. 归档先落盘，再调用模型：就算压缩 agent 超时、进程被杀，原文也还在；
    3. 摘要替换历史之后，再量一次长度；万一还是超（最近几条自己就很大），
       就丢掉原样保留的部分，只留摘要，保证一次压缩一定能把长度降下来。
    """
    older, recent = split_history(items, policy.keep_recent_items)
    if not older:  # 找不到安全切点：退化成“全压”，否则长度下不来
        older, recent = list(items), []

    previous_summary, older_body = split_leading_summary(older)
    if not older_body and recent:
        # 切点落在“这一轮自己的用户消息”上：旧历史只剩上一版摘要，真正撑爆窗口的
        # 是最近这一轮本身。这时再保留原文就没有意义了，连它一起压掉。
        older, recent = list(items), []
        previous_summary, older_body = split_leading_summary(older)

    transcript_name = f"transcript-{version:02d}.md"
    write_transcript(version, older_body, previous_summary)

    # 压缩 agent 自己的窗口也要留够：摘要越长、指令越多，能塞的旧对话就越少
    budget = max(
        500,
        min(
            policy.compact_input_tokens
            - estimate_tokens(previous_summary)
            - PROMPT_OVERHEAD_TOKENS,
            policy.compact_input_tokens,
        ),
    )
    shown = fit_items(older_body, budget)
    omitted = max(0, len(older_body) - len(shown))
    transcript = render_transcript(shown)
    covered_tokens = estimate_history_tokens(older_body, overhead=0)

    log(
        "压缩agent",
        f"→ 上下文 {format_tokens(gauge.tokens)} ≥ 触发线 "
        f"{format_tokens(policy.trigger_tokens)}，单独启动压缩 agent"
        f"（要压 {len(older_body)} 条旧消息，约 {format_tokens(covered_tokens)} tokens）",
    )

    used_fallback = False
    try:
        ran = await run_agent(
            compress_agent,
            compaction_prompt(
                transcript=transcript,
                previous_summary=previous_summary,
                covered=len(older_body),
                tokens=covered_tokens,
                omitted=omitted,
                version=version,
            ),
            MAX_TURNS["compress"],
            timeout=COMPACT_TIMEOUT,
        )
        summary = clean_compaction_summary(ran.final_output or "")
        if not summary:
            raise RuntimeError("压缩 agent 没有给出可用的摘要")
        log(
            "压缩agent",
            f"← 摘要 {len(summary)} 字符（约 {format_tokens(estimate_tokens(summary))} tokens）",
        )
    except Exception as exc:
        used_fallback = True
        reason = f"{type(exc).__name__}: {exc}"
        log("压缩agent", f"⚠ 本次失败（{reason}），改用确定性兜底摘要")
        summary = fallback_compaction_summary(older_body, reason, transcript_name)

    # 最近几条原样保留，但也要有上限：不然“保留下来的部分”自己就能再撑满窗口
    recent = fit_items(recent, policy.recent_budget_tokens, keep_min_items=0)
    summary_item = build_compression_item(
        version=version,
        covered=len(older_body),
        kept=len(recent),
        summary=summary,
        transcript_name=transcript_name,
    )
    await apply_compaction(session, summary_item, recent)

    after_items = await session.get_items()
    after_tokens = estimate_history_tokens(after_items)

    if recent and after_tokens >= policy.trigger_tokens:
        log(
            "上下文",
            f"压缩后仍有 {format_tokens(after_tokens)} ≥ 触发线："
            "丢掉原样保留的最近消息，只留摘要",
        )
        recent = []
        await apply_compaction(
            session,
            build_compression_item(
                version=version,
                covered=len(older_body),
                kept=0,
                summary=summary,
                transcript_name=transcript_name,
            ),
            [],
        )
        after_items = await session.get_items()
        after_tokens = estimate_history_tokens(after_items)

    audit = write_compaction_audit(
        version=version,
        policy=policy,
        before_items=len(items),
        after_items=len(after_items),
        before_tokens=gauge.tokens,
        after_tokens=after_tokens,
        covered=len(older_body),
        kept=len(recent),
        used_fallback=used_fallback,
        summary=summary,
        transcript_name=transcript_name,
    )
    transcript_path = CONTEXT_DIR / transcript_name
    log(
        "上下文",
        f"← 已替换会话历史：{len(items)} 条 / {format_tokens(gauge.tokens)} → "
        f"{len(after_items)} 条 / {format_tokens(after_tokens)}；"
        f"审计 {display_path(audit)}",
    )

    return CompactionResult(
        version=version,
        before_items=len(items),
        after_items=len(after_items),
        before_tokens=gauge.tokens,
        after_tokens=after_tokens,
        covered=len(older_body),
        kept=len(recent),
        used_fallback=used_fallback,
        audit_path=audit,
        transcript_path=transcript_path,
    )


async def check_context(
    session: Any,
    policy: CompactionPolicy,
    compress_agent: Agent,
    measured_tokens: int = 0,
) -> CompactionResult | None:
    """每次输出之后都调用：量一次上下文，到线就压缩，否则什么都不做。

    这是整个 loop 里唯一决定“要不要压缩”的地方。返回 None 表示“没到线，没压”。
    """
    items = await session.get_items()
    gauge = gauge_context(items, measured_tokens, policy)
    log("上下文", gauge.describe(policy))

    if gauge.tokens < policy.trigger_tokens:
        return None

    return await compress_history(
        session=session,
        items=items,
        gauge=gauge,
        policy=policy,
        compress_agent=compress_agent,
        version=next_compaction_version(),
    )


# ============================================================
# 十一、agent loop：一次进程 = 一段可以连做多件事的对话
# ============================================================


def print_banner(policy: CompactionPolicy, items: list[Any]) -> None:
    """启动横幅：窗口多大、触发线在哪、会话里已经有什么。"""
    print("=" * 64)
    print("context-demo：上下文接近上限时自动压缩的 agent loop")
    print("=" * 64)
    print(f"窗口：{format_tokens(policy.window_tokens)} tokens")
    print(
        f"触发线：{format_tokens(policy.trigger_tokens)}"
        f"（{policy.trigger_ratio:.0%}）→ 到线就启动独立压缩 agent"
    )
    print(f"会话历史：{SESSION_DB}")
    print(f"压缩归档：{CONTEXT_DIR}")
    estimated = estimate_history_tokens(items)
    if items:
        leading = "（开头是一条压缩摘要）" if _is_summary_item(items[0]) else ""
        print(
            f"已有历史：{len(items)} 条 / 约 {format_tokens(estimated)} tokens{leading}"
            " —— 会接着用它"
        )
    else:
        log("会话", "这是新会话：没有任何历史，第一轮结束后开始按轮检查上下文")


def prompt_user() -> str | None:
    """交互式读一条输入；Ctrl+C / EOF 返回 None 表示结束会话。"""
    try:
        return input("\n请输入你想让我做的事（/reset 清空历史，/exit 退出）：")
    except (EOFError, KeyboardInterrupt):
        print()
        return None


def is_exit(text: str) -> bool:
    """退出词判断（大小写不敏感）。"""
    return text.strip().lower() in EXIT_WORDS


def is_reset(text: str) -> bool:
    """重置命令判断：只认 /reset，避免把“reset the form”之类的任务吞掉。"""
    return text.strip().lower() == RESET_COMMAND


def build_session() -> SQLiteSession:
    """SDK 自带的会话存储：对话历史存在本地 SQLite 里，进程重启也还在。"""
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    return SQLiteSession(SESSION_ID, db_path=SESSION_DB)


async def run_session(one_shot: str | None = None) -> int:
    """一次会话：每轮「用户输入 → 主 agent → 检查上下文 →（到线才）压缩」。"""
    for directory in (WORKSPACE, FILES_DIR, CONTEXT_DIR):
        directory.mkdir(parents=True, exist_ok=True)

    policy = CompactionPolicy.from_env()
    session = build_session()
    try:
        items = await session.get_items()
        print_banner(policy, items)

        # 一次性命令：python main.py /reset —— 只清历史，不加载模型、不调用任何 agent
        if one_shot is not None and is_reset(one_shot):
            await session.clear_session()
            print(
                f"\n会话历史已清空（原 {len(items)} 条）：下一轮按新会话处理。"
                "压缩归档与交付文件都还在。",
                flush=True,
            )
            return 0

        config = OpenAIConfig.from_env()
        print(f"模型配置：{config.describe()}", flush=True)
        model = build_model(config)

        worker = build_worker(model)
        compress_agent = build_compress_agent(model)

        failures = 0
        turn_no = 0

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

                # /reset：清空历史后继续会话；不占“第几轮”，也不启动任何 agent
                if is_reset(user_input):
                    before = len(await session.get_items())
                    await session.clear_session()
                    log("会话", f"/reset：已清空会话历史（{before} 条）→ 下一轮按新会话处理")
                    print("会话历史已清空：下一轮开始前不会再带着之前的上下文。")
                    turn_no = 0
                    continue

                if is_exit(user_input):
                    print("再见。")
                    break

            turn_no += 1
            history = await session.get_items()
            log(
                "会话",
                f"第 {turn_no} 轮开始；当前历史 {len(history)} 条 / "
                f"约 {format_tokens(estimate_history_tokens(history))} tokens",
            )
            log("主agent", f"→ 开始处理：{truncate(user_input, 60)}")

            # ---- 2) 主 agent 做事（历史由 session 自动带上、自动写回）----
            try:
                turn = await run_turn(worker, user_input, session, policy)
            except Exception as exc:
                failures += 1
                message = f"{type(exc).__name__}: {exc}"
                log("会话", f"✗ 这一轮没有完成：{message}")
                print(f"\n这一轮没有完成：{message}", file=sys.stderr)
                # 失败的一轮也可能已经往历史里写过东西，照样体检一次
                try:
                    await check_context(session, policy, compress_agent)
                except Exception as inner:
                    log("上下文", f"⚠ 失败后体检出错：{type(inner).__name__}: {inner}")
                if one_shot is not None:
                    break
                continue

            # ---- 3) 打印输出，然后检查上下文 ----
            print("\n" + "=" * 60)
            print("主 agent 的回答")
            print("=" * 60)
            print(turn.output)
            if turn.files:
                print("\n产出文件：")
                for name in turn.files:
                    print(f"  workspace/files/{name}")

            try:
                outcome = await check_context(
                    session, policy, compress_agent, turn.measured_tokens
                )
            except Exception as exc:
                outcome = None
                log("上下文", f"⚠ 压缩流程出错（本轮结果不受影响）：{type(exc).__name__}: {exc}")

            if outcome is not None:
                print(f"\n上下文已压缩：{outcome.describe()}")
                print(f"  审计：{display_path(outcome.audit_path)}")
                print(f"  原文：{display_path(outcome.transcript_path)}")

            if one_shot is not None:
                break

        if turn_no == 0 and failures == 0:
            log("会话", "没有做任何事，退出。")
        return 0 if failures == 0 else 2
    finally:
        session.close()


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
