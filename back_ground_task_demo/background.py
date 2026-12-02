"""后台任务：CreateProcess 启动、监控 agent 观察、完成后投递回主循环。

这个模块负责需求 2~5 的“后台”那一半：

* **启动**：``BackgroundTaskManager.launch`` 调 ``win_process.create_process``，
  用 Windows API 起一个完全独立的进程，stdout/stderr 落到
  ``workspace/background/bg-NN.log``；
* **监控**：启动成功后立刻为这个任务创建一个独立的「后台任务监控agent」。
  监控 agent 通过两个工具观察任务：
    - ``wait_for_change``：阻塞到“有新终端输出”或“进程退出”，返回 PID 状态；
    - ``read_log_tail``：读完整日志末尾，用于复核；
* **判定**：PID 不存在 / 进程句柄有信号 = 已结束；终端输出里的
  ``[TASK_DONE]`` / ``[TASK_FAILED]`` 只是线索，不能单独作为结束依据。
  进程没结束就返回结论的监控 agent 会被编排层拦下，继续确定性等待；
* **投递**：完成后把结果交给 ``DeliveryRouter``：
    - 主循环正在跑一轮 → 排进 ``pending``，这一轮结束后**立刻**转给主循环；
    - 主循环空闲 → 直接放进 ``inbox``，主循环被唤醒、立即启动新一轮 agent；
* **兜底**：监控 agent 超时/报错时，用退出码 + 日志末尾生成确定性报告，
  不会让任务“完成了却没人知道”。

这个文件不打印最终回答，也不碰会话历史；它只产出 ``BackgroundResult``。
"""

from __future__ import annotations

import asyncio  # 监控循环、事件投递都在同一个事件循环里
import datetime as dt  # 报告里的开始/结束时间
import json  # 监控 agent 的结构化结论、任务元数据
import os  # 环境变量覆盖默认参数
import re  # 从模型输出里抠 JSON、识别 Python 命令
import subprocess  # 只用来做 Windows 命令行转义，不启动进程
import sys  # 把 `python xxx.py` 换成当前解释器
import time  # 耗时、时间戳
from collections import deque  # 待投递队列
from dataclasses import dataclass, field  # 结果、结论用数据类
from pathlib import Path  # 路径
from typing import Any, Callable  # 模型对象/回调类型

from agents import Agent, ModelSettings, Runner, function_tool  # SDK 入口

from runlog import log  # 统一时间线日志
from win_process import (
    LogTailer,
    StartedProcess,
    create_process,
    pid_alive,
    query_process,
    read_log_tail,
)

# ============================================================
# 一、常量与可调参数
# ============================================================

# 轮询间隔：0.5 秒足够演示“实时”，又不会把 CPU 占满
POLL_INTERVAL = float(os.environ.get("BG_POLL_INTERVAL", "0.5"))

# 监控 agent 单次 wait_for_change 的默认等待上限（秒）
MONITOR_WAIT_SECONDS = float(os.environ.get("BG_MONITOR_WAIT_SECONDS", "30"))

# 监控 agent 一轮对话最多允许的模型轮数（每次工具调用算一轮）
MONITOR_MAX_TURNS = int(os.environ.get("BG_MONITOR_MAX_TURNS", "40"))

# 监控 agent 的整体本地超时；超时后改成确定性等待，不让主流程卡住
MONITOR_AGENT_TIMEOUT = float(os.environ.get("BG_MONITOR_TIMEOUT", "1800"))

# 监控 agent 提前收工、或超时后，编排层最多再等进程多久（秒）
TASK_MAX_SECONDS = float(os.environ.get("BG_TASK_MAX_SECONDS", "7200"))

# 单次交给监控 agent 的新增输出上限；完整内容始终在日志文件里
OUTPUT_CHUNK_CHARS = int(os.environ.get("BG_OUTPUT_CHUNK_CHARS", "4000"))

# 报告里保留的日志末尾长度
REPORT_TAIL_CHARS = int(os.environ.get("BG_REPORT_TAIL_CHARS", "6000"))

# 状态 → 中文，用于日志和报告
STATUS_LABELS = {
    "running": "运行中",
    "success": "成功",
    "failed": "失败",
    "timeout": "监控超时（进程可能仍在运行）",
    "unknown": "结果未知",
}

# 模型可能给出的各种“成功/失败”说法
_SUCCESS_WORDS = {
    "success",
    "succeeded",
    "ok",
    "done",
    "completed",
    "complete",
    "passed",
    "成功",
    "完成",
    "通过",
    "正常",
}
_FAILED_WORDS = {
    "failed",
    "failure",
    "error",
    "errored",
    "crashed",
    "失败",
    "出错",
    "不通过",
    "异常",
}


# ============================================================
# 二、任务对象：一个进程 + 它的日志与状态
# ============================================================


class BackgroundTask:
    """一个已经启动的后台任务。

    ``poll()`` 是唯一会更新状态的地方：读增量日志 + 查 PID/句柄。监控 agent
    的工具、管理器的状态查询、收尾前的确定性等待都复用它，保证“三方看到的是
    同一份状态”。
    """

    def __init__(
        self,
        *,
        task_id: str,
        name: str,
        command: str,
        process: StartedProcess,
        poll_interval: float = POLL_INTERVAL,
    ):
        self.task_id = task_id
        self.name = name
        self.command = command
        self.process = process
        self.poll_interval = poll_interval

        self.tailer = LogTailer(process.log_path)
        self._buffer: list[str] = []  # 还没被监控 agent 取走的增量输出
        self.output_chars = 0  # 累计输出字符数（只用于展示）

        self.finished = False  # 进程是否已经结束（或监控已放弃）
        self.exit_code: int | None = None
        self.finished_at: float | None = None
        self.status = "running"
        self.done_marker: str | None = None  # [TASK_DONE] / [TASK_FAILED]
        self.poll_error = ""  # 最近一次探测失败的原因（正常为空）
        self.report: BackgroundResult | None = None
        self.monitor_agent: Agent | None = None

    # --------------------------------------------------------
    # 状态
    # --------------------------------------------------------

    @property
    def pid(self) -> int:
        return self.process.pid

    @property
    def log_path(self) -> Path:
        return self.process.log_path

    @property
    def started_at(self) -> float:
        return self.process.started_at

    def duration(self) -> float:
        """已运行秒数；结束后固定为总耗时。"""
        end = self.finished_at if self.finished_at is not None else time.time()
        return max(0.0, end - self.started_at)

    def status_line(self) -> str:
        """一行状态，给工具返回值、日志、/status 共用。"""
        if not self.finished:
            return f"运行中（PID {self.pid}，已运行 {self.duration():.1f} 秒）"
        code = "未知" if self.exit_code is None else str(self.exit_code)
        return f"已结束（退出码 {code}，耗时 {self.duration():.1f} 秒）"

    def is_alive(self) -> bool:
        """当前是否还活着；会顺带更新一次状态。"""
        self.poll()
        return not self.finished

    def pid_exists(self) -> bool:
        """绕开缓存的 ``finished``，直接问 Windows“这个 PID 还在不在”。"""
        return pid_alive(self.pid, self.process.creation_time_ns or None)

    # --------------------------------------------------------
    # 轮询：增量日志 + 进程状态
    # --------------------------------------------------------

    def poll(self) -> bool:
        """更新一次状态，返回“是否有变化”（新输出或刚结束）。

        幂等：结束后重复调用只返回 False，不会重复触发完成流程。
        """
        if self.finished:
            return False

        changed = False

        # 1) 先收终端输出：进程刚退出时，最后几行可能还没来得及读
        chunk = self.tailer.read_new()
        if chunk:
            self._append_output(chunk)
            changed = True

        # 2) 再问 Windows：句柄有信号 = 退出；句柄没信号时再用 PID 复核
        try:
            status = query_process(self.process)
        except OSError as exc:
            # 句柄异常（极少见）：不要永远卡在运行中，按“未知退出”收尾
            self.poll_error = f"{type(exc).__name__}: {exc}"
            self._mark_finished(exit_code=None)
            return True

        if not status.alive:
            tail = self.tailer.drain()  # 最后一行可能没有换行符
            if tail:
                self._append_output(tail)
            self._mark_finished(exit_code=status.exit_code, reason=status.reason)
            changed = True

        return changed

    def _append_output(self, chunk: str) -> None:
        """缓存增量输出，同时识别任务自己打的完成标记。"""
        if not chunk:
            return
        self._buffer.append(chunk)
        self.output_chars += len(chunk)
        upper = chunk.upper()
        if "[TASK_FAILED]" in upper:
            self.done_marker = "TASK_FAILED"
        elif "[TASK_DONE]" in upper:
            self.done_marker = "TASK_DONE"

    def _mark_finished(self, *, exit_code: int | None, reason: str = "exited") -> None:
        self.finished = True
        self.exit_code = exit_code
        self.finished_at = time.time()
        if exit_code == 0:
            self.status = "success"
        elif exit_code is None:
            self.status = "unknown"
        else:
            self.status = "failed"
        log(
            "后台任务",
            f"{self.task_id} 进程已结束（PID {self.pid}，退出码 "
            f"{'未知' if exit_code is None else exit_code}，{reason}）",
        )

    # --------------------------------------------------------
    # 输出
    # --------------------------------------------------------

    def take_output(self) -> str:
        """取走“还没给监控 agent 看过”的增量输出。"""
        text = "".join(self._buffer)
        self._buffer.clear()
        return text

    def output_tail(self, max_chars: int = REPORT_TAIL_CHARS) -> str:
        """读日志末尾（不消费增量缓冲），用于报告/兜底。"""
        return read_log_tail(self.log_path, max_chars)

    # --------------------------------------------------------
    # 给监控 agent 的快照
    # --------------------------------------------------------

    def snapshot_text(self, chunk: str = "") -> str:
        """把当前状态渲染成一段给模型看的中文快照。"""
        lines = [
            f"任务：{self.task_id}（{self.name}）",
            f"命令：{self.command}",
            f"PID：{self.pid}",
            f"进程状态：{self.status_line()}",
            f"累计终端输出：{self.output_chars} 字符；日志：{self.log_path}",
        ]
        if self.done_marker:
            lines.append(f"任务自报标记：{self.done_marker}（只是线索，仍以 PID/退出码为准）")
        if self.poll_error:
            lines.append(f"探测异常：{self.poll_error}")

        if chunk:
            lines.append("本次新增终端输出：")
            lines.append("```text")
            lines.append(_truncate(chunk, OUTPUT_CHUNK_CHARS))
            lines.append("```")
        else:
            lines.append("本次没有新增终端输出。")

        if self.finished:
            lines.append(
                "结论：进程已经结束。请不要再调用 wait_for_change，立即输出最终 JSON 报告。"
            )
        else:
            lines.append(
                "结论：进程仍在运行，不能下“已完成”的结论。请继续调用 wait_for_change 等待。"
            )
        return "\n".join(lines)

    # --------------------------------------------------------
    # 元数据
    # --------------------------------------------------------

    def meta(self) -> dict[str, Any]:
        """落盘的 ``bg-NN.json``：即使主进程重启也能知道这个 PID 是谁。"""
        return {
            "id": self.task_id,
            "name": self.name,
            "command": self.command,
            "cwd": str(self.process.cwd),
            "pid": self.pid,
            "creation_time_ns": self.process.creation_time_ns,
            "log": str(self.log_path),
            "started_at": _format_time(self.started_at),
            "finished_at": _format_time(self.finished_at) if self.finished_at else None,
            "duration_seconds": round(self.duration(), 2),
            "finished": self.finished,
            "exit_code": self.exit_code,
            "status": self.status,
            "done_marker": self.done_marker,
            "report": str(self.report.report_path) if self.report and self.report.report_path else None,
        }


# ============================================================
# 三、完成结果与监控结论
# ============================================================


@dataclass
class BackgroundResult:
    """后台任务完成后的最终结果：编排层只认这个对象。"""

    task_id: str
    name: str
    command: str
    status: str  # success / failed / timeout / unknown
    exit_code: int | None
    started_at: str
    finished_at: str
    duration: float
    summary: str
    highlights: list[str]
    errors: list[str]
    output_tail: str
    log_path: Path
    report_path: Path | None = None
    source: str = "monitor_agent"  # monitor_agent / fallback

    @property
    def status_label(self) -> str:
        return STATUS_LABELS.get(self.status, self.status)

    def describe(self) -> str:
        """一行摘要，用于日志。"""
        return (
            f"{self.task_id}（{self.name}）{self.status_label}"
            f"，退出码 {'未知' if self.exit_code is None else self.exit_code}"
            f"，耗时 {self.duration:.1f}s，来源 {self.source}"
        )


@dataclass
class MonitorVerdict:
    """监控 agent 的判定结果（或兜底判定）。"""

    status: str
    summary: str
    highlights: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


# ============================================================
# 四、通用小工具
# ============================================================


def _truncate(text: str, limit: int) -> str:
    """截断并标注，避免把几 MB 日志塞进提示词。"""
    text = text or ""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n…（已截断，原文 {len(text)} 字符）"


def _clean_text(value: Any) -> str:
    """清理模型输出里的替换字符，避免报告在 GBK 控制台上打不出来。

    兼容网关偶尔会在流式返回里带一个损坏的 UTF-8 字符（解码后是 U+FFFD）。
    它不影响判定，但会让 ``print`` 到 GBK 控制台时抛 UnicodeEncodeError；
    统一换成 ``?``，报告仍然可读。
    """
    return str(value or "").replace("\ufffd", "?").strip()


def _format_time(timestamp: float | None) -> str | None:
    if timestamp is None:
        return None
    return dt.datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")


def _now_text() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def normalize_command(command: str) -> str:
    """把模型写的命令整理成 CreateProcessW 能直接用的命令行。

    只做两件小事，不碰 shell：

    1. 以 ``python`` / ``py`` 开头的命令，换成**当前解释器**的绝对路径。
       模型经常写 ``python slow_task.py``，但 PATH 里的 python 未必是
       ``.venv`` 里那个；换成 ``sys.executable`` 才能 import 到本项目的依赖。
    2. 直接以 ``.py`` 文件开头的命令，自动补上当前解释器。

    其余命令原样返回（含空格的 exe 路径请自己加引号）。
    """
    text = (command or "").strip()
    if not text:
        raise ValueError("后台任务命令不能为空")

    match = re.match(r'^(?P<exe>"[^"]+"|\S+)(?P<rest>.*)$', text, flags=re.S)
    if not match:
        return text

    exe = match.group("exe")
    rest = match.group("rest")
    bare = exe.strip('"')
    lowered = bare.lower()

    if lowered in {"python", "python.exe", "python3", "python3.exe", "py", "py.exe"}:
        return subprocess.list2cmdline([sys.executable]) + rest

    if lowered.endswith(".py"):
        return subprocess.list2cmdline([sys.executable, bare]) + rest

    return text


def safe_workdir(root: Path, workdir: str | None) -> Path:
    """把后台任务的工作目录限制在 demo 根目录内。

    这是个本地 demo，但 agent 生成的命令仍然不应该把工作目录指到
    ``C:\\Windows`` 之类的地方；允许 root 及其子目录（workspace 就在里面）。
    """
    base = Path(root).resolve()
    target = (base / workdir).resolve() if workdir else base
    if not target.is_dir():
        raise ValueError(f"工作目录不存在：{target}")
    if target != base and base not in target.parents:
        raise ValueError(f"工作目录必须在 {base} 内：{target}")
    return target


def _normalize_status(value: Any, exit_code: int | None) -> str:
    """把模型给的状态词归一化，并让退出码拥有最终否决权。"""
    text = str(value or "").strip().lower()
    if text in _SUCCESS_WORDS:
        status = "success"
    elif text in _FAILED_WORDS:
        status = "failed"
    elif text in {"timeout", "timed_out", "超时", "仍在运行"}:
        status = "timeout"
    else:
        status = "success" if exit_code == 0 else ("failed" if exit_code is not None else "unknown")

    # 进程退出码是最硬的证据：非 0 一律失败，不采信模型的“成功”
    if exit_code is not None and exit_code != 0:
        status = "failed"
    return status


def extract_json_object(text: str) -> dict[str, Any] | None:
    """从模型输出里找出第一个完整的 JSON 对象。

    模型经常包 ```json 围栏、或者在 JSON 前后加解释；这里不依赖“整段必须是
    JSON”，而是从每个 ``{`` 开始尝试 ``raw_decode``，第一个能解析成 dict 的
    就用它。
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return None
    cleaned = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)

    decoder = json.JSONDecoder()
    for index, char in enumerate(cleaned):
        if char != "{":
            continue
        try:
            value, _ = decoder.raw_decode(cleaned[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    return None


def _string_list(value: Any, limit: int = 8) -> list[str]:
    """把 list/字符串整理成最多 ``limit`` 条非空字符串。"""
    if value is None:
        return []
    if isinstance(value, str):
        items = [_clean_text(line.strip(" -•\t")) for line in value.splitlines()]
    elif isinstance(value, (list, tuple)):
        items = [_clean_text(item) for item in value]
    else:
        items = [_clean_text(value)]
    return [item for item in items if item][:limit]


def parse_verdict(raw: str, *, exit_code: int | None) -> MonitorVerdict:
    """解析监控 agent 的最终输出；解析失败时退化成“按退出码判断”。"""
    data = extract_json_object(raw)
    if data is None:
        status = _normalize_status("", exit_code)
        summary = _clean_text(raw)
        if not summary:
            summary = "监控 agent 没有给出可解析的报告。"
        errors = []
        if exit_code not in (None, 0):
            errors.append(f"进程退出码 {exit_code}")
        return MonitorVerdict(
            status=status,
            summary=_truncate(summary, 800),
            highlights=[],
            errors=errors,
        )

    status = _normalize_status(data.get("status"), exit_code)
    summary = _clean_text(data.get("summary") or data.get("conclusion"))
    if not summary:
        summary = _truncate(_clean_text(raw), 800) or "监控 agent 没有写摘要。"

    highlights = _string_list(data.get("highlights") or data.get("key_points"))
    errors = _string_list(data.get("errors") or data.get("problems"))
    if exit_code not in (None, 0):
        message = f"进程退出码 {exit_code}"
        if message not in errors:
            errors.append(message)

    return MonitorVerdict(
        status=status,
        summary=_truncate(summary, 800),
        highlights=highlights,
        errors=errors[:8],
    )


def fallback_verdict(task: BackgroundTask, reason: str = "") -> MonitorVerdict:
    """不调用模型时的确定性报告：退出码 + 日志末尾。"""
    if task.exit_code is None:
        status = (
            "timeout"
            if any(word in reason for word in ("超时", "仍在运行", "未结束", "超过上限"))
            else "unknown"
        )
    elif task.exit_code == 0:
        status = "success"
    else:
        status = "failed"

    if status == "success":
        summary = f"后台进程已正常结束（退出码 0），累计输出 {task.output_chars} 字符。"
    elif status == "failed":
        summary = f"后台进程已结束，但退出码为 {task.exit_code}，按失败处理。"
    elif status == "timeout":
        summary = "监控已停止，但无法确认进程正常结束（可能仍在运行或退出码未知）。"
    else:
        summary = "进程已结束，但退出码未知，无法确认成功。"

    highlights = [
        f"PID {task.pid}",
        f"耗时 {task.duration():.1f} 秒",
        f"日志 {task.log_path.name}",
    ]
    if task.done_marker:
        highlights.append(f"任务自报标记 {task.done_marker}")

    errors: list[str] = []
    if reason:
        errors.append(reason)
    if task.exit_code not in (None, 0):
        message = f"进程退出码 {task.exit_code}"
        if message not in errors:
            errors.append(message)

    return MonitorVerdict(status=status, summary=summary, highlights=highlights, errors=errors)


def make_result(task: BackgroundTask, verdict: MonitorVerdict, *, source: str) -> BackgroundResult:
    """把“任务状态 + 监控结论”合成最终投递对象。"""
    return BackgroundResult(
        task_id=task.task_id,
        name=task.name,
        command=task.command,
        status=verdict.status,
        exit_code=task.exit_code,
        started_at=_format_time(task.started_at) or "",
        finished_at=_format_time(task.finished_at) or _now_text(),
        duration=task.duration(),
        summary=verdict.summary,
        highlights=list(verdict.highlights),
        errors=list(verdict.errors),
        output_tail=task.output_tail(REPORT_TAIL_CHARS),
        log_path=task.log_path,
        source=source,
    )


# ============================================================
# 五、监控 agent
# ============================================================


def build_monitor_agent(model: Any, task: BackgroundTask) -> Agent:
    """为**单个**后台任务创建监控 agent。

    每个任务一个 agent、一套工具闭包，工具只认自己的 ``task``；这样多个后台
    任务并发时，监控 agent 之间不会串台。监控 agent 没有会话历史，也不写入
    主 agent 的 session——它只对“这个进程结束没有”负责。
    """

    async def wait_for_change(timeout_seconds: float = MONITOR_WAIT_SECONDS) -> str:
        """等待后台进程产生新输出或退出，然后返回当前状态快照。

        这个工具会阻塞（在事件循环里 await，不占 CPU），直到：
        - 进程产生了新的终端输出；或
        - 进程退出（PID 不存在 / 退出码可读）；或
        - 等待超时。

        Args:
            timeout_seconds: 最多等多少秒，建议 15~60；超时只代表“这段时间没变化”，
                不代表任务失败。进程未结束时请继续调用。
        """
        try:
            timeout = float(timeout_seconds)
        except (TypeError, ValueError):
            timeout = MONITOR_WAIT_SECONDS
        timeout = max(1.0, min(timeout, 120.0))

        task.poll()
        chunk = task.take_output()
        if chunk or task.finished:
            return task.snapshot_text(chunk)

        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(task.poll_interval)
            changed = task.poll()
            if task.finished or changed:
                return task.snapshot_text(task.take_output())

        return task.snapshot_text("")

    async def read_log(tail_chars: int = 6000) -> str:
        """读取后台任务日志文件的末尾若干字符（用于复核完整输出）。

        Args:
            tail_chars: 最多返回多少字符，建议 2000~8000。
        """
        try:
            limit = int(tail_chars)
        except (TypeError, ValueError):
            limit = 6000
        limit = max(500, min(limit, 20_000))
        task.poll()
        text = task.output_tail(limit)
        return (
            f"日志文件：{task.log_path}\n"
            f"累计输出：{task.output_chars} 字符\n"
            "```text\n"
            f"{text or '（日志为空）'}\n"
            "```"
        )

    return Agent(
        name=f"监控agent-{task.task_id}",
        model=model,
        model_settings=ModelSettings(max_tokens=1200),
        tools=[
            function_tool(wait_for_change, name_override="wait_for_change"),
            function_tool(read_log, name_override="read_log_tail"),
        ],
        instructions=(
            f"你是「后台任务监控agent」，独立于主 agent 运行，只负责任务 {task.task_id}。\n"
            "你的职责：观察这个后台进程的终端输出和 PID，判断它是否结束，并在结束后给出结论。\n"
            "\n"
            "【判定规则】\n"
            "1. 进程是否结束以 PID/退出码为准：wait_for_change 返回“已结束（退出码 …）”\n"
            "   或 PID 不再存在，才算结束；\n"
            "2. 终端输出里的 [TASK_DONE] / [TASK_FAILED] 只是任务自己打的线索，\n"
            "   不能单独作为结束依据；进程没结束就不能下结论；\n"
            "3. 退出码非 0、或输出里有明确报错，判为 failed；退出码 0 且没有明确报错，判为 success；\n"
            "4. 不要编造日志里没有的内容，不要猜测文件内容；\n"
            "5. 进程没结束时不要输出最终 JSON，继续调用 wait_for_change（它会阻塞等待变化）。\n"
            "\n"
            "【工作方式】\n"
            "- 先调用 wait_for_change；看到“进程仍在运行”就继续调用；\n"
            "- 需要复核完整输出时调用 read_log_tail；\n"
            "- 确认进程结束后，直接输出一个 JSON 对象（不要代码围栏、不要多余解释）：\n"
            '{"status":"success|failed","summary":"一句话结论",'
            '"highlights":["关键进展/产出"],"errors":["错误或为空"]}\n'
            "\n"
            "【边界】\n"
            "- 你不需要、也不允许重启/杀死这个进程；\n"
            "- 你不需要向用户说话，报告会由编排层转给主 agent；\n"
            "- 如果等待很久都没有输出，继续等；只有进程结束或工具明确报错才收工。"
        ),
    )


def monitor_prompt(task: BackgroundTask) -> str:
    """监控 agent 的启动提示：把任务事实一次交代清楚。"""
    return (
        "# 开始监控一个后台任务\n\n"
        f"- 任务 ID：{task.task_id}\n"
        f"- 名称：{task.name}\n"
        f"- 命令：{task.command}\n"
        f"- PID：{task.pid}\n"
        f"- 工作目录：{task.process.cwd}\n"
        f"- 日志文件：{task.log_path}\n"
        f"- 启动时间：{_format_time(task.started_at)}\n\n"
        "请按系统提示里的规则，调用 wait_for_change 观察这个进程；"
        "确认它结束后再输出最终 JSON。\n"
        "注意：现在进程可能已经有了一些输出，也可能什么都还没打印；"
        "第一次 wait_for_change 会把已有输出一起带回来。\n"
    )


# ============================================================
# 六、投递路由：主循环忙 → 排队；主循环空闲 → 立即唤醒
# ============================================================


@dataclass
class InboxEvent:
    """主循环收到的一条事件：用户输入 / 后台完成 / EOF。"""

    kind: str  # user / background / eof
    text: str = ""
    result: BackgroundResult | None = None


class DeliveryRouter:
    """决定“后台任务完成”这条消息什么时候进入主循环。

    需求 4 和 5 的分叉就在这里：

    * ``busy=True``（主 agent 正在跑一轮）：结果进 ``pending``，不打断这一轮；
      ``end_turn()`` 会在这一轮结束的瞬间把 pending 全部放进 inbox，于是主循环
      的下一件事就是它——这就是“排队在主循环后面，主循环完成后立刻传送”。
    * ``busy=False``（主循环空闲，正在等用户输入）：直接放进 inbox，主循环被
      唤醒并立即启动一轮 agent；这一轮带着 session 里的历史，所以 AI 能看到
      “之前聊了什么”，继续任务（需求 5）。
    """

    def __init__(self) -> None:
        self.busy = False
        self.pending: deque[BackgroundResult] = deque()
        self.inbox: asyncio.Queue[InboxEvent] | None = None
        self.delivered = 0
        self.queued = 0

    def bind_inbox(self, inbox: asyncio.Queue[InboxEvent]) -> None:
        self.inbox = inbox

    def begin_turn(self) -> None:
        """主循环开始跑一轮 agent。"""
        self.busy = True

    def end_turn(self) -> list[BackgroundResult]:
        """主循环这一轮结束：把排队的结果立刻送进 inbox。"""
        self.busy = False
        drained = list(self.pending)
        self.pending.clear()
        for result in drained:
            log("编排", f"{result.task_id} 之前已排队 → 主循环刚结束，立即投递给主 agent")
            self._enqueue(result)
        return drained

    def submit(self, result: BackgroundResult) -> None:
        """监控 agent 完成时的入口（在事件循环里调用）。"""
        if self.busy:
            self.queued += 1
            self.pending.append(result)
            log(
                "编排",
                f"{result.task_id} 完成，但主循环仍在进行 → 排在第 "
                f"{len(self.pending)} 位，等这一轮结束立刻送过去",
            )
            return
        log("编排", f"{result.task_id} 完成，主循环空闲 → 立即唤醒主循环，启动新一轮 agent")
        self._enqueue(result)

    def _enqueue(self, result: BackgroundResult) -> None:
        if self.inbox is None:
            raise RuntimeError("DeliveryRouter 还没有 bind_inbox，无法投递后台结果")
        self.inbox.put_nowait(InboxEvent(kind="background", result=result))
        self.delivered += 1


# ============================================================
# 七、后台任务管理器
# ============================================================


MonitorFactory = Callable[[Any, BackgroundTask], Agent]


class BackgroundTaskManager:
    """管理所有后台任务：启动、监控、收尾、写元数据与报告。"""

    def __init__(
        self,
        root: Path,
        *,
        model: Any = None,
        monitor_factory: MonitorFactory | None = build_monitor_agent,
        router: DeliveryRouter | None = None,
        poll_interval: float = POLL_INTERVAL,
        monitor_timeout: float = MONITOR_AGENT_TIMEOUT,
        max_task_seconds: float = TASK_MAX_SECONDS,
    ):
        self.root = Path(root).resolve()
        self.dir = self.root / "workspace" / "background"
        self.dir.mkdir(parents=True, exist_ok=True)

        self.model = model
        self.monitor_factory = monitor_factory
        self.router = router
        self.poll_interval = poll_interval
        self.monitor_timeout = monitor_timeout
        self.max_task_seconds = max_task_seconds

        self.tasks: dict[str, BackgroundTask] = {}
        self._counter = 0
        self._monitor_tasks: set[asyncio.Task] = set()
        self.completed = 0

    # --------------------------------------------------------
    # 启动
    # --------------------------------------------------------

    def launch(self, name: str, command: str, workdir: str | None = None) -> BackgroundTask:
        """启动一个后台任务，并立刻为它创建监控 agent。

        这是同步函数（CreateProcess 很快），但必须在事件循环线程里调用，因为
        监控 agent 要 ``asyncio.create_task``。主 agent 的工具是 async 的，
        天然满足这个条件。
        """
        label = (name or "").strip()
        if not label:
            raise ValueError("后台任务名称不能为空")

        cwd = safe_workdir(self.root, workdir)
        normalized = normalize_command(command)
        self._counter += 1
        task_id = f"bg-{self._counter:02d}"

        log_path = self.dir / f"{task_id}.log"
        process = create_process(normalized, cwd=cwd, log_path=log_path)
        task = BackgroundTask(
            task_id=task_id,
            name=label,
            command=normalized,
            process=process,
            poll_interval=self.poll_interval,
        )
        self.tasks[task_id] = task
        self._write_meta(task)
        log(
            "后台任务",
            f"→ 已启动 {task_id}「{label}」：PID {task.pid}，日志 {log_path}",
        )

        if self.monitor_factory is not None and self.model is not None:
            try:
                agent = self.monitor_factory(self.model, task)
            except Exception as exc:  # 创建 agent 失败不阻断任务本身
                log("监控agent", f"⚠ 创建失败（{type(exc).__name__}: {exc}），改为确定性监控")
                self._start_watcher(task)
            else:
                task.monitor_agent = agent
                self._start_monitor(task, agent)
        else:
            log("监控agent", "（未配置模型/监控工厂：仅启动进程，不创建监控 agent）")

        return task

    def _start_monitor(self, task: BackgroundTask, agent: Agent) -> None:
        """为任务创建一个独立的 asyncio 监控任务。"""
        log("监控agent", f"→ 已创建「{agent.name}」，开始观察 PID {task.pid} 的终端输出")
        monitor = asyncio.create_task(self._run_monitor(task, agent), name=f"monitor-{task.task_id}")
        self._monitor_tasks.add(monitor)
        monitor.add_done_callback(self._monitor_tasks.discard)

    def _start_watcher(self, task: BackgroundTask) -> None:
        """没有可用监控 agent 时的确定性兜底：只等进程结束。"""
        watcher = asyncio.create_task(self._run_watcher(task), name=f"watcher-{task.task_id}")
        self._monitor_tasks.add(watcher)
        watcher.add_done_callback(self._monitor_tasks.discard)

    async def _run_watcher(self, task: BackgroundTask) -> None:
        try:
            finished = await self._wait_until_finished(
                task, self._remaining_budget(task)
            )
            if finished:
                verdict = fallback_verdict(task, "未配置监控 agent，按退出码与日志生成报告")
                self._finalize(task, make_result(task, verdict, source="fallback"))
            else:
                verdict = fallback_verdict(
                    task,
                    f"超过 {self.max_task_seconds:.0f} 秒仍未结束，停止监控（进程不会被杀）",
                )
                self._finalize(task, make_result(task, verdict, source="fallback"))
        except Exception as exc:
            log("后台任务", f"✗ {task.task_id} 兜底监控异常：{type(exc).__name__}: {exc}")
            verdict = fallback_verdict(task, f"兜底监控异常：{type(exc).__name__}: {exc}")
            self._finalize(task, make_result(task, verdict, source="fallback"))

    def _remaining_budget(self, task: BackgroundTask) -> float:
        """任务从启动算起还剩多少监控预算（避免超时后重新获得完整时长）。"""
        return max(0.0, self.max_task_seconds - task.duration())

    # --------------------------------------------------------
    # 监控 agent 的生命周期
    # --------------------------------------------------------

    async def _run_monitor(self, task: BackgroundTask, agent: Agent) -> None:
        """跑监控 agent，并保证“只有进程真的结束才投递完成”。

        顺序：
        1. 监控 agent 自己调 wait_for_change，直到它认为结束；
        2. 编排层复核：如果进程其实还在跑（agent 被标记骗了/提前收工），
           不采信，继续确定性等待；
        3. 结束后解析 JSON；解析失败/超时/异常 → 确定性兜底报告；
        4. 写报告、写元数据、投递给 DeliveryRouter。
        """
        raw = ""
        failure = ""

        try:
            run = await asyncio.wait_for(
                Runner.run(agent, monitor_prompt(task), max_turns=MONITOR_MAX_TURNS),
                timeout=self.monitor_timeout,
            )
            raw = (run.final_output or "").strip()
        except asyncio.TimeoutError:
            failure = f"监控 agent 超过 {self.monitor_timeout:.0f} 秒没有给出结论"
            log("监控agent", f"⚠ {task.task_id} 本地超时 → 改为确定性等待进程结束")
        except Exception as exc:
            failure = f"监控 agent 异常：{type(exc).__name__}: {exc}"
            log("监控agent", f"⚠ {task.task_id} 运行失败（{failure}）→ 改为确定性等待")

        # 复核：不管模型怎么说，进程没结束就不算完成
        if not task.finished:
            remaining = self._remaining_budget(task)
            log(
                "监控agent",
                f"{task.task_id} 的 agent 已返回，但进程尚未结束 → 编排层继续等 PID 消失"
                f"（剩余预算 {remaining:.0f}s）",
            )
            finished = await self._wait_until_finished(task, remaining)
            if not finished:
                verdict = fallback_verdict(
                    task,
                    f"超过 {self.max_task_seconds:.0f} 秒仍未结束，停止监控；"
                    "后台进程完全独立，不会被杀死",
                )
                self._finalize(task, make_result(task, verdict, source="fallback"))
                return

        if raw and not failure:
            verdict = parse_verdict(raw, exit_code=task.exit_code)
            source = "monitor_agent"
            log(
                "监控agent",
                f"← {task.task_id} 结论：{STATUS_LABELS.get(verdict.status, verdict.status)}"
                f"（退出码 {task.exit_code}）",
            )
        else:
            verdict = fallback_verdict(task, failure or "监控 agent 没有给出报告")
            source = "fallback"
            log("监控agent", f"← {task.task_id} 使用确定性兜底报告（{failure or '无模型输出'}）")

        self._finalize(task, make_result(task, verdict, source=source))

    async def _wait_until_finished(self, task: BackgroundTask, timeout: float) -> bool:
        """确定性等待：反复 poll，直到进程结束或超过上限。"""
        deadline = asyncio.get_running_loop().time() + max(0.0, timeout)
        while not task.finished:
            task.poll()
            if task.finished:
                return True
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(task.poll_interval, remaining))
        return True

    def _finalize(self, task: BackgroundTask, result: BackgroundResult) -> None:
        """收尾：报告落盘、元数据更新、关闭句柄、投递结果（只执行一次）。"""
        if task.report is not None:
            return

        report_path = self.dir / f"{task.task_id}-report.md"
        result.report_path = report_path
        report_path.write_text(render_report(result), encoding="utf-8")

        task.report = result
        task.status = result.status
        task.finished = True
        if task.finished_at is None:
            task.finished_at = time.time()
        task.process.close()  # 只关父进程句柄，不杀进程
        self._write_meta(task)
        self.completed += 1

        log(
            "后台任务",
            f"← {result.describe()}；报告 {report_path.relative_to(self.root)}",
        )
        if self.router is not None:
            self.router.submit(result)

    # --------------------------------------------------------
    # 元数据 / 状态
    # --------------------------------------------------------

    def _write_meta(self, task: BackgroundTask) -> None:
        path = self.dir / f"{task.task_id}.json"
        try:
            path.write_text(
                json.dumps(task.meta(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError as exc:
            log("后台任务", f"⚠ 写元数据失败：{exc}")

    def active_tasks(self) -> list[BackgroundTask]:
        """还没收尾的任务（进程可能已结束，但监控/报告尚未完成）。"""
        return [task for task in self.tasks.values() if task.report is None]

    def get(self, task_id: str) -> BackgroundTask | None:
        return self.tasks.get(task_id.strip())

    def describe_tasks(self, *, include_finished: bool = True) -> str:
        """给 ``/status`` 和主 agent 工具用的任务列表。"""
        tasks = list(self.tasks.values())
        if not include_finished:
            tasks = [task for task in tasks if task.report is None]
        if not tasks:
            return "（当前没有任何后台任务）"

        lines: list[str] = []
        for task in tasks:
            task.poll()  # 刷新最新状态
            if task.report is not None:
                state = f"已收尾：{task.report.status_label}"
            elif task.finished:
                state = "进程已结束，等待监控收尾"
            else:
                state = "运行中"
            lines.append(
                f"- {task.task_id}「{task.name}」：{state}；"
                f"PID {task.pid}；已运行 {task.duration():.1f}s；"
                f"日志 {task.log_path.relative_to(self.root)}"
            )
        return "\n".join(lines)


# ============================================================
# 八、报告渲染
# ============================================================


def render_report(result: BackgroundResult) -> str:
    """把完成结果写成 ``bg-NN-report.md``。"""
    highlights = "\n".join(f"- {item}" for item in result.highlights) or "- （无）"
    errors = "\n".join(f"- {item}" for item in result.errors) or "- （无）"
    return (
        f"# 后台任务报告：{result.task_id}（{result.name}）\n\n"
        f"- 状态：{result.status_label}\n"
        f"- 退出码：{'未知' if result.exit_code is None else result.exit_code}\n"
        f"- 命令：`{result.command}`\n"
        f"- 开始：{result.started_at}\n"
        f"- 结束：{result.finished_at}\n"
        f"- 耗时：{result.duration:.1f} 秒\n"
        f"- 日志：`{result.log_path}`\n"
        f"- 报告来源：{'监控 agent' if result.source == 'monitor_agent' else '确定性兜底'}\n\n"
        "## 摘要\n\n"
        f"{result.summary}\n\n"
        "## 要点\n\n"
        f"{highlights}\n\n"
        "## 错误\n\n"
        f"{errors}\n\n"
        "## 终端输出末尾\n\n"
        "```text\n"
        f"{result.output_tail or '（日志为空）'}\n"
        "```\n"
    )


def render_result_for_agent(result: BackgroundResult) -> str:
    """渲染成“后台任务完成通知”的核心内容，交给主 agent 的下一轮。"""
    highlights = "\n".join(f"- {item}" for item in result.highlights) or "- （无）"
    errors = "\n".join(f"- {item}" for item in result.errors) or "- （无）"
    return (
        "【后台任务完成通知】\n"
        "（这不是用户的新消息，是编排层把后台任务的结果送回来的。）\n\n"
        f"- 任务：{result.task_id}「{result.name}」\n"
        f"- 状态：{result.status_label}\n"
        f"- 退出码：{'未知' if result.exit_code is None else result.exit_code}\n"
        f"- 开始：{result.started_at}\n"
        f"- 结束：{result.finished_at}\n"
        f"- 耗时：{result.duration:.1f} 秒\n"
        f"- 命令：{result.command}\n"
        f"- 日志：{result.log_path}\n"
        f"- 报告：{result.report_path or '（未生成）'}\n\n"
        "【结论（监控 agent / 确定性兜底）】\n"
        f"{result.summary}\n\n"
        "【关键进展 / 产出】\n"
        f"{highlights}\n\n"
        "【错误 / 异常】\n"
        f"{errors}\n\n"
        "【终端输出末尾】\n"
        "```text\n"
        f"{_truncate(result.output_tail, REPORT_TAIL_CHARS) or '（日志为空）'}\n"
        "```\n"
    )
