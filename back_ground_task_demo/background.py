"""后台任务：一个 agent 同时负责“用 Python 启动进程”和“监控进程”。

这个模块负责需求 2~5 的“后台”那一半：

* **一个 agent 管完整生命周期**：主 agent 把长任务交给
  ``后台任务agent-bg-NN``；它的第一步必须调用工具 ``start_process``，
  用 Python ``subprocess.Popen`` 启动进程（Windows 底层仍是 CreateProcess，
  Linux/macOS 用 ``start_new_session``），随后在同一轮 agent loop 里反复
  ``wait_for_change`` 观察终端输出和 PID，进程结束后输出最终报告；
* **跨平台**：启动逻辑在 ``process_launcher.py``，不再直接依赖 Windows API；
* **判定**：PID 不存在 / 进程句柄有信号 = 已结束；终端输出里的
  ``[TASK_DONE]`` / ``[TASK_FAILED]`` 只是线索，不能单独作为结束依据；
  进程没结束就返回结论的 agent 会被编排层拦下，继续确定性等待；
* **投递**：完成后把结果交给 ``DeliveryRouter``：
    - 主循环正在跑一轮 → 排进 ``pending``，这一轮结束后**立刻**转给主循环；
    - 主循环空闲 → 直接放进 ``inbox``，主循环被唤醒、立即启动新一轮 agent；
* **兜底**：agent 超时/报错时，用退出码 + 日志末尾生成确定性报告。

这个文件不打印最终回答，也不碰会话历史；它只产出 ``BackgroundResult``。
"""

from __future__ import annotations

import asyncio  # 启动握手、监控循环、事件投递都在同一个事件循环里
import datetime as dt  # 报告里的开始/结束时间
import json  # agent 的结构化结论、任务元数据
import os  # 环境变量覆盖默认参数
import re  # 从模型输出里抠 JSON、识别 Python 命令
import sys  # 把 `python xxx.py` 换成当前解释器
import time  # 耗时、时间戳
from collections import deque  # 待投递队列
from dataclasses import dataclass, field  # 结果、结论用数据类
from pathlib import Path  # 路径
from typing import Any, Callable  # 模型对象/回调类型

from agents import Agent, ModelSettings, Runner, function_tool  # SDK 入口

from process_launcher import (  # 跨平台进程启动/日志读取
    LaunchedProcess,
    LogTailer,
    launch_process,
    pid_alive,
    quote_executable,
    read_log_tail,
)
from runlog import log  # 统一时间线日志

# ============================================================
# 一、常量与可调参数
# ============================================================

# 轮询间隔：0.5 秒足够演示“实时”，又不会把 CPU 占满
POLL_INTERVAL = float(os.environ.get("BG_POLL_INTERVAL", "0.5"))

# 主 agent 的工具等“后台任务agent 把进程启动起来”的上限；不是等任务完成
START_TIMEOUT = float(os.environ.get("BG_START_TIMEOUT", "45"))

# 后台任务agent 单次 wait_for_change 的默认等待上限（秒）
MONITOR_WAIT_SECONDS = float(os.environ.get("BG_MONITOR_WAIT_SECONDS", "30"))

# 后台任务agent 一轮对话最多允许的模型轮数（启动 + 多次观察 + 收尾）
MONITOR_MAX_TURNS = int(os.environ.get("BG_MONITOR_MAX_TURNS", "40"))

# 后台任务agent 的整体本地超时；超时后改成确定性等待，不让主流程卡住
MONITOR_AGENT_TIMEOUT = float(os.environ.get("BG_MONITOR_TIMEOUT", "1800"))

# agent 提前收工、或超时后，编排层最多再等进程多久（秒）
TASK_MAX_SECONDS = float(os.environ.get("BG_TASK_MAX_SECONDS", "7200"))

# 单次交给 agent 的新增输出上限；完整内容始终在日志文件里
OUTPUT_CHUNK_CHARS = int(os.environ.get("BG_OUTPUT_CHUNK_CHARS", "4000"))

# 报告里保留的日志末尾长度
REPORT_TAIL_CHARS = int(os.environ.get("BG_REPORT_TAIL_CHARS", "6000"))

# 状态 → 中文，用于日志和报告
STATUS_LABELS = {
    "running": "运行中",
    "starting": "启动中",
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
    """一个后台任务的完整状态。

    创建时只有命令、工作目录和日志路径；``start()`` 才真正启动进程（由
    ``后台任务agent`` 的 ``start_process`` 工具调用）。``poll()`` 是唯一会
    更新运行状态的地方：读增量日志 + 查 Popen 句柄/PID。agent 的工具、管理器
    的状态查询、收尾前的确定性等待都复用它，保证三方看到同一份状态。
    """

    def __init__(
        self,
        *,
        task_id: str,
        name: str,
        command: str,
        cwd: Path,
        log_path: Path,
        poll_interval: float = POLL_INTERVAL,
    ):
        self.task_id = task_id
        self.name = name
        self.command = command
        self.cwd = cwd
        self._log_path = log_path
        self.poll_interval = poll_interval

        # 进程由 agent 调用 start_process 后才存在
        self.process: LaunchedProcess | None = None
        self.started = False
        self.started_at: float | None = None
        self.started_event = asyncio.Event()
        self.start_error = ""  # 启动失败的原因（成功时为空）
        self.abandoned = False  # 启动握手失败/超时后不再接受启动

        self.tailer = LogTailer(log_path)
        self._buffer: list[str] = []  # 还没被 agent 取走的增量输出
        self._marker_tail = ""  # 最近一小段输出，用来识别被拆成多块的完成标记
        self.output_chars = 0  # 累计输出字符数（只用于展示）

        self.finished = False  # 进程是否已经结束（或监控已放弃）
        self.exit_code: int | None = None
        self.finished_at: float | None = None
        self.status = "starting"
        self.done_marker: str | None = None  # [TASK_DONE] / [TASK_FAILED]
        self.poll_error = ""  # 最近一次探测失败的原因（正常为空）
        self.report: BackgroundResult | None = None
        self.agent: Agent | None = None
        self.agent_task: asyncio.Task | None = None
        self.on_started: Callable[[BackgroundTask], None] | None = None

    # --------------------------------------------------------
    # 状态
    # --------------------------------------------------------

    @property
    def pid(self) -> int:
        return self.process.pid if self.process is not None else 0

    @property
    def log_path(self) -> Path:
        return self._log_path

    def duration(self) -> float:
        """已运行秒数；还没启动时为 0，结束后固定为总耗时。"""
        if self.started_at is None:
            return 0.0
        end = self.finished_at if self.finished_at is not None else time.time()
        return max(0.0, end - self.started_at)

    def status_line(self) -> str:
        """一行状态，给工具返回值、日志、/status 共用。"""
        if not self.started:
            if self.start_error:
                return f"启动失败（{self.start_error}）"
            return "尚未启动（等待后台任务agent调用 start_process）"
        if not self.finished:
            return f"运行中（PID {self.pid}，已运行 {self.duration():.1f} 秒）"
        code = "未知" if self.exit_code is None else str(self.exit_code)
        return f"已结束（退出码 {code}，耗时 {self.duration():.1f} 秒）"

    def is_alive(self) -> bool:
        """当前是否还活着；未启动返回 False。"""
        if not self.started:
            return False
        self.poll()
        return not self.finished

    def pid_exists(self) -> bool:
        """直接问操作系统“这个 PID 还在不在”；未启动返回 False。"""
        return self.started and pid_alive(self.pid)

    # --------------------------------------------------------
    # 启动：由后台任务agent 的 start_process 工具调用
    # --------------------------------------------------------

    def start(self) -> LaunchedProcess:
        """用 Python subprocess 启动进程；幂等，失败时记录原因并通知握手方。"""
        if self.abandoned:
            raise RuntimeError("任务已被编排层放弃，不再启动")
        if self.process is not None:
            return self.process

        try:
            process = launch_process(
                self.command,
                cwd=self.cwd,
                log_path=self.log_path,
            )
        except Exception as exc:
            self.start_error = f"{type(exc).__name__}: {exc}"
            self.started_event.set()  # 唤醒 manager.launch / 主 agent 的工具
            log("后台任务agent", f"✗ {self.task_id} 启动失败：{self.start_error}")
            raise

        if self.abandoned:  # 启动期间上层已超时放弃：立刻收掉刚起来的进程
            process.terminate()
            process.wait(1.0)
            raise RuntimeError("任务已被编排层放弃，启动结果作废")

        self.process = process
        self.command = process.command  # venv launcher 被改写成 base 解释器时同步展示
        self.started = True
        self.started_at = process.started_at
        self.status = "running"
        self.tailer = LogTailer(self.log_path)
        self.started_event.set()
        log(
            "后台任务agent",
            f"→ {self.task_id} 已用 Python subprocess 启动：PID {process.pid}，"
            f"日志 {self.log_path}",
        )
        if self.on_started is not None:
            self.on_started(self)
        return process

    # --------------------------------------------------------
    # 轮询：增量日志 + 进程状态
    # --------------------------------------------------------

    def poll(self) -> bool:
        """更新一次状态，返回“是否有变化”（新输出或刚结束）。

        幂等：结束后/未启动时返回 False，不会重复触发完成流程。
        """
        if self.finished or not self.started or self.process is None:
            return False

        changed = False

        # 1) 先收终端输出：进程刚退出时，最后几行可能还没来得及读
        chunk = self.tailer.read_new()
        if chunk:
            self._append_output(chunk)
            changed = True

        # 2) 再问进程句柄/PID
        try:
            status = self.process.status()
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
        """缓存增量输出，同时识别任务自己打的完成标记。

        标记可能被日志读取切成多块（例如先读到 ``[TASK_``，下一次才读到
        ``DONE]``），所以检测基于“最近 256 个字符”的滚动窗口，而不是只查
        当前 chunk。
        """
        if not chunk:
            return
        self._buffer.append(chunk)
        self.output_chars += len(chunk)
        self._marker_tail = (self._marker_tail + chunk)[-256:]
        upper = self._marker_tail.upper()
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
        """取走“还没给 agent 看过”的增量输出。"""
        text = "".join(self._buffer)
        self._buffer.clear()
        return text

    def output_tail(self, max_chars: int = REPORT_TAIL_CHARS) -> str:
        """读日志末尾（不消费增量缓冲），用于报告/兜底。"""
        return read_log_tail(self.log_path, max_chars)

    # --------------------------------------------------------
    # 给后台任务agent 的快照
    # --------------------------------------------------------

    def snapshot_text(self, chunk: str = "") -> str:
        """把当前状态渲染成一段给模型看的中文快照。"""
        if not self.started:
            return (
                f"任务：{self.task_id}（{self.name}）\n"
                "进程状态：尚未启动。请先调用 start_process。"
            )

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
            "cwd": str(self.cwd),
            "pid": self.pid or None,
            "log": str(self.log_path),
            "started": self.started,
            "started_at": _format_time(self.started_at),
            "finished_at": _format_time(self.finished_at),
            "duration_seconds": round(self.duration(), 2),
            "finished": self.finished,
            "exit_code": self.exit_code,
            "status": self.status,
            "done_marker": self.done_marker,
            "report": str(self.report.report_path) if self.report and self.report.report_path else None,
        }


# ============================================================
# 三、完成结果与判定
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
    source: str = "background_agent"  # background_agent / fallback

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
    """后台任务agent 的判定结果（或兜底判定）。"""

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
    """清理模型输出里的替换字符，避免报告在 GBK 控制台上打不出来。"""
    return str(value or "").replace("\ufffd", "?").strip()


def _format_time(timestamp: float | None) -> str | None:
    if timestamp is None:
        return None
    return dt.datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")


def _now_text() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def normalize_command(command: str) -> str:
    """把模型写的命令整理成跨平台启动器能直接用的命令行。

    * ``python`` / ``py`` 开头 → 换成**当前解释器**（保证用共享 .venv）；
    * 直接以 ``.py`` 开头 → 自动补当前解释器；
    * 其余命令原样返回（含空格的 exe 路径请自己加引号）。

    Windows 上由 CreateProcess 解析命令行；POSIX 上用 ``shlex.split`` 拆成
    argv，所以不要依赖 shell 的管道/重定向。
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
        return quote_executable(sys.executable) + rest

    if lowered.endswith(".py"):
        return quote_executable(sys.executable) + " " + quote_executable(bare) + rest

    return text


def safe_workdir(root: Path, workdir: str | None) -> Path:
    """把后台任务的工作目录限制在 demo 根目录内。"""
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

    if exit_code is not None and exit_code != 0:
        status = "failed"
    return status


def extract_json_object(text: str) -> dict[str, Any] | None:
    """从模型输出里找出第一个完整的 JSON 对象。"""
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


def parse_verdict(
    raw: str,
    *,
    exit_code: int | None,
    done_marker: str | None = None,
) -> MonitorVerdict:
    """解析后台任务agent 的最终输出；解析失败时退化成“按退出码判断”。

    ``done_marker`` 是任务自己打印的 ``[TASK_FAILED]`` / ``[TASK_DONE]``。
    它不是“任务已结束”的证据（结束仍看 PID/退出码），但如果任务明确打印了
    ``[TASK_FAILED]``，即使退出码是 0，也不应该被报告成成功。
    """
    data = extract_json_object(raw)
    if data is None:
        status = _normalize_status("", exit_code)
        summary = _clean_text(raw)
        if not summary:
            summary = "后台任务agent 没有给出可解析的报告。"
        errors = []
        if exit_code not in (None, 0):
            errors.append(f"进程退出码 {exit_code}")
        if done_marker == "TASK_FAILED":
            status = "failed"
            errors.append("任务输出包含 [TASK_FAILED]")
            summary = "任务输出包含 [TASK_FAILED]；按失败处理。"
        return MonitorVerdict(
            status=status,
            summary=_truncate(summary, 800),
            highlights=[],
            errors=errors,
        )

    status = _normalize_status(data.get("status"), exit_code)
    summary = _clean_text(data.get("summary") or data.get("conclusion"))
    if not summary:
        summary = _truncate(_clean_text(raw), 800) or "后台任务agent 没有写摘要。"

    highlights = _string_list(data.get("highlights") or data.get("key_points"))
    errors = _string_list(data.get("errors") or data.get("problems"))
    if exit_code not in (None, 0):
        message = f"进程退出码 {exit_code}"
        if message not in errors:
            errors.append(message)
    if done_marker == "TASK_FAILED":
        if status != "failed":
            summary = f"任务输出包含 [TASK_FAILED]；按失败处理。（agent 摘要：{summary}）"
        status = "failed"
        marker_error = "任务输出包含 [TASK_FAILED]"
        if marker_error not in errors:
            errors.append(marker_error)

    return MonitorVerdict(
        status=status,
        summary=summary,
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

    errors: list[str] = []
    if reason:
        errors.append(reason)
    if task.exit_code not in (None, 0):
        message = f"进程退出码 {task.exit_code}"
        if message not in errors:
            errors.append(message)

    # 任务自己明确打印了 TASK_FAILED，即使退出码是 0/未知，也不该报“成功”
    if task.done_marker == "TASK_FAILED":
        status = "failed"
        summary = "任务自报 [TASK_FAILED]；按失败处理（退出码只作参考）。"
        marker_error = "任务输出包含 [TASK_FAILED]"
        if marker_error not in errors:
            errors.append(marker_error)

    highlights = [
        f"PID {task.pid}",
        f"耗时 {task.duration():.1f} 秒",
        f"日志 {task.log_path.name}",
    ]
    if task.done_marker:
        highlights.append(f"任务自报标记 {task.done_marker}")

    return MonitorVerdict(status=status, summary=summary, highlights=highlights, errors=errors)


def make_result(task: BackgroundTask, verdict: MonitorVerdict, *, source: str) -> BackgroundResult:
    """把“任务状态 + agent 结论”合成最终投递对象。"""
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
# 五、后台任务agent：启动 + 监控
# ============================================================


def build_background_agent(model: Any, task: BackgroundTask) -> Agent:
    """创建**单个**“后台任务agent”：它先启动进程，再监控进程。

    这是本次重构的核心：不再由管理器直接启动进程 + 另建一个监控 agent，而是
    一个 agent 用 ``start_process`` 工具启动、再用 ``wait_for_change`` 监控。
    启动逻辑走 ``process_launcher.launch_process``（Python subprocess），所以
    Windows / Linux / macOS 都能用。
    """

    async def start_process() -> str:
        """第一步：用 Python subprocess 启动后台进程。

        这个工具会创建完全独立的进程：stdout/stderr 写入日志文件，stdin 关闭，
        Windows 使用独立进程组/无控制台窗口，POSIX 使用新 session。启动成功后
        返回 PID 和日志路径；失败会返回明确错误。

        Returns:
            启动结果（PID、日志路径），或失败原因。
        """
        if task.started:
            return f"进程已经启动过：PID {task.pid}；日志 {task.log_path}。请直接调用 wait_for_change。"
        try:
            process = task.start()
        except Exception as exc:
            return (
                f"启动失败：{type(exc).__name__}: {exc}\n"
                "不要用同样的命令重试；请直接输出失败报告，由主 agent 决定是否换命令。"
            )
        return (
            f"已启动后台进程。\n"
            f"- PID：{process.pid}\n"
            f"- 日志：{task.log_path}\n"
            "下一步：调用 wait_for_change 等待新输出或进程退出；"
            "进程没结束不能下结论。"
        )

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
        if not task.started:
            return "进程尚未启动。请先调用 start_process。"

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
        if not task.started:
            return "进程尚未启动，没有日志。请先调用 start_process。"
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
        name=f"后台任务agent-{task.task_id}",
        model=model,
        model_settings=ModelSettings(max_tokens=1200),
        tools=[
            function_tool(start_process, name_override="start_process"),
            function_tool(wait_for_change, name_override="wait_for_change"),
            function_tool(read_log, name_override="read_log_tail"),
        ],
        instructions=(
            f"你是「后台任务agent」，独立于主 agent 运行，负责 {task.task_id} 的"
            "启动和监控两件事。\n"
            "\n"
            "【第一步：启动】\n"
            "必须先调用 start_process 启动进程；在它返回成功之前不要输出最终结论。\n"
            "启动工具会使用 Python subprocess 创建独立进程（Windows 底层是 CreateProcess，"
            "Linux/macOS 使用新 session），你不需要自己写启动代码。\n"
            "\n"
            "【第二步：监控】\n"
            "1. 反复调用 wait_for_change；它会阻塞到有新输出或进程退出；\n"
            "2. 进程是否结束以 PID/退出码为准：返回“已结束（退出码 …）”或 PID 不存在，"
            "才算结束；\n"
            "3. 终端输出里的 [TASK_DONE] / [TASK_FAILED] 只是任务自己打的线索，"
            "不能单独作为结束依据；进程没结束就不能下结论；\n"
            "4. 退出码非 0、或输出里有明确报错，判为 failed；退出码 0 且没有明确报错，"
            "判为 success；\n"
            "5. 需要复核完整输出时调用 read_log_tail；\n"
            "6. 不要编造日志里没有的内容，不要猜测文件内容。\n"
            "\n"
            "【命令与环境变量】\n"
            "- start_process 不经过 shell：命令里的 `|`、`>`、`&&` 不会被解释。"
            "复杂逻辑应由主 agent 先用 write_task_script 写成脚本，命令只调用 "
            "`python workspace/scripts/xxx.py`；如果命令本身带 shell 语法，按启动/执行"
            "异常处理，不要假装它会被解释。\n"
            "- 子进程继承当前环境变量（包括 OPENAI_API_KEY 等敏感变量）。不要读取或输出"
            " os.environ，不要把密钥写进日志/报告/命令行；日志会展示 stdout/stderr。\n"
            "\n"
            "【最终输出】\n"
            "进程结束后，直接输出一个 JSON 对象（不要代码围栏、不要多余解释）：\n"
            '{"status":"success|failed","summary":"一句话结论",'
            '"highlights":["关键进展/产出"],"errors":["错误或为空"]}\n'
            "\n"
            "【边界】\n"
            "- 你不需要、也不允许重启/杀死这个进程；\n"
            "- 你不需要向用户说话，报告会由编排层转给主 agent；\n"
            "- 如果等待很久都没有输出，继续等；只有进程结束或工具明确报错才收工。"
        ),
    )


def background_agent_prompt(task: BackgroundTask) -> str:
    """后台任务agent 的启动提示：把任务事实一次交代清楚。"""
    return (
        "# 你接到了一个后台任务\n\n"
        f"- 任务 ID：{task.task_id}\n"
        f"- 名称：{task.name}\n"
        f"- 命令：{task.command}\n"
        f"- 工作目录：{task.cwd}\n"
        f"- 日志文件：{task.log_path}\n\n"
        "请严格按顺序执行：\n"
        "1. 调用 start_process 启动这个命令；\n"
        "2. 反复调用 wait_for_change，观察 PID 与终端输出；\n"
        "3. 确认进程结束后，输出最终 JSON 报告。\n\n"
        "注意：现在进程还没有启动；第一次 wait_for_change 之前必须先 start_process。\n"
        "命令不经过 shell（`|`、`>`、`&&` 不会被解释）；子进程继承当前环境变量，"
        "不要读取或输出 os.environ/密钥。\n"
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
        """后台任务agent 完成时的入口（在事件循环里调用）。"""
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


AgentFactory = Callable[[Any, BackgroundTask], Agent]


class BackgroundTaskManager:
    """管理所有后台任务：创建任务、等 agent 启动进程、收尾、写报告。"""

    def __init__(
        self,
        root: Path,
        *,
        model: Any = None,
        agent_factory: AgentFactory | None = build_background_agent,
        router: DeliveryRouter | None = None,
        poll_interval: float = POLL_INTERVAL,
        start_timeout: float = START_TIMEOUT,
        monitor_timeout: float = MONITOR_AGENT_TIMEOUT,
        max_task_seconds: float = TASK_MAX_SECONDS,
    ):
        self.root = Path(root).resolve()
        self.dir = self.root / "workspace" / "background"
        self.dir.mkdir(parents=True, exist_ok=True)

        self.model = model
        self.agent_factory = agent_factory
        self.router = router
        self.poll_interval = poll_interval
        self.start_timeout = start_timeout
        self.monitor_timeout = monitor_timeout
        self.max_task_seconds = max_task_seconds

        self.tasks: dict[str, BackgroundTask] = {}
        self._counter = self._discover_counter()
        self._bg_tasks: set[asyncio.Task] = set()
        self.completed = 0

    def _discover_counter(self) -> int:
        """从已有 ``bg-NN.json`` 里恢复计数，避免新进程覆盖上一轮的日志/报告。"""
        maximum = 0
        for path in self.dir.glob("bg-*.json"):
            match = re.fullmatch(r"bg-(\d+)\.json", path.name)
            if match:
                maximum = max(maximum, int(match.group(1)))
        return maximum

    # --------------------------------------------------------
    # 启动：交给后台任务agent；主 agent 只等到“进程已启动”
    # --------------------------------------------------------

    async def launch(self, name: str, command: str, workdir: str | None = None) -> BackgroundTask:
        """创建任务并等后台任务agent 把进程启动起来。

        注意：这里只等到 ``start_process`` 成功（毫秒级系统调用，加上 agent
        第一次模型调用的延迟），**不等任务完成**。主 agent 拿到 PID 后就可以
        向用户汇报并结束本轮。
        """
        label = (name or "").strip()
        if not label:
            raise ValueError("后台任务名称不能为空")

        cwd = safe_workdir(self.root, workdir)
        normalized = normalize_command(command)
        self._counter += 1
        task_id = f"bg-{self._counter:02d}"
        log_path = self.dir / f"{task_id}.log"

        task = BackgroundTask(
            task_id=task_id,
            name=label,
            command=normalized,
            cwd=cwd,
            log_path=log_path,
            poll_interval=self.poll_interval,
        )
        task.on_started = self._write_meta
        self.tasks[task_id] = task
        self._write_meta(task)
        log(
            "后台任务",
            f"→ 已创建 {task_id}「{label}」，交给后台任务agent 启动并监控：{normalized}",
        )

        if self.agent_factory is not None and self.model is not None:
            try:
                agent = self.agent_factory(self.model, task)
            except Exception as exc:
                reason = f"创建后台任务agent 失败：{type(exc).__name__}: {exc}"
                self._abandon(task, reason)
                raise RuntimeError(reason) from exc
            task.agent = agent
            self._start_background_agent(task, agent)
        else:
            # 没有模型时的确定性模式（测试/无模型环境）：管理器直接启动进程
            try:
                task.start()
            except Exception as exc:
                self._abandon(task, task.start_error or str(exc))
                raise
            self._start_watcher(task)

        try:
            await asyncio.wait_for(task.started_event.wait(), timeout=self.start_timeout)
        except asyncio.TimeoutError:
            reason = (
                f"后台任务agent 在 {self.start_timeout:.0f} 秒内没有调用 start_process"
            )
            self._abandon(task, reason)
            raise RuntimeError(reason) from None

        if task.start_error:
            reason = task.start_error
            self._abandon(task, reason)
            raise RuntimeError(reason)

        if task.process is None:
            reason = "后台任务agent 返回了，但进程没有启动"
            self._abandon(task, reason)
            raise RuntimeError(reason)

        return task

    def _start_background_agent(self, task: BackgroundTask, agent: Agent) -> None:
        """为任务创建一个独立的 asyncio 任务来跑“后台任务agent”。"""
        log(
            "后台任务agent",
            f"→ 已创建「{agent.name}」，它负责启动并持续监控 {task.task_id}",
        )
        bg_task = asyncio.create_task(
            self._run_background_agent(task, agent),
            name=f"background-agent-{task.task_id}",
        )
        task.agent_task = bg_task
        self._bg_tasks.add(bg_task)
        bg_task.add_done_callback(self._bg_tasks.discard)

    def _start_watcher(self, task: BackgroundTask) -> None:
        """没有可用 agent 时的确定性兜底：只等进程结束。"""
        watcher = asyncio.create_task(
            self._run_watcher(task),
            name=f"watcher-{task.task_id}",
        )
        task.agent_task = watcher
        self._bg_tasks.add(watcher)
        watcher.add_done_callback(self._bg_tasks.discard)

    def _abandon(self, task: BackgroundTask, reason: str) -> None:
        """启动握手失败：不再跟踪这个任务，也不投递结果（主 agent 已拿到错误）。"""
        if task.report is not None:
            return
        task.abandoned = True
        task.start_error = reason
        task.status = "failed"
        task.finished = True
        task.finished_at = time.time()
        if task.process is not None:
            task.process.terminate()
            try:
                task.process.wait(1.0)  # 回收子进程，避免 POSIX 僵尸/句柄泄漏
            except Exception:
                pass
        if task.agent_task is not None and not task.agent_task.done():
            task.agent_task.cancel()
        self.tasks.pop(task.task_id, None)
        self._write_meta(task)
        log("后台任务", f"✗ {task.task_id} 未启动成功，已放弃：{reason}")

    async def _run_watcher(self, task: BackgroundTask) -> None:
        """无 agent 模式：直接等进程结束，再用确定性报告收尾。"""
        try:
            finished = await self._wait_until_finished(task, self._remaining_budget(task))
            if finished:
                verdict = fallback_verdict(task, "未配置后台任务agent，按退出码与日志生成报告")
            else:
                verdict = fallback_verdict(
                    task,
                    f"超过 {self.max_task_seconds:.0f} 秒仍未结束，停止监控（进程不会被杀）",
                )
            self._finalize(task, make_result(task, verdict, source="fallback"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log("后台任务", f"✗ {task.task_id} 兜底监控异常：{type(exc).__name__}: {exc}")
            verdict = fallback_verdict(task, f"兜底监控异常：{type(exc).__name__}: {exc}")
            self._finalize(task, make_result(task, verdict, source="fallback"))

    def _remaining_budget(self, task: BackgroundTask) -> float:
        """任务从启动算起还剩多少监控预算（避免超时后重新获得完整时长）。"""
        return max(0.0, self.max_task_seconds - task.duration())

    # --------------------------------------------------------
    # 后台任务agent 的生命周期
    # --------------------------------------------------------

    async def _run_background_agent(self, task: BackgroundTask, agent: Agent) -> None:
        """跑 agent：它自己启动、自己监控；编排层负责复核与兜底。

        顺序：
        1. agent 第一步调用 start_process；如果它没启动就返回/报错，
           通过 ``started_event`` 唤醒正在等待的 ``launch``；
        2. agent 反复 wait_for_change，直到它认为结束；
        3. 编排层复核：如果进程其实还在跑（被标记骗了/提前收工），不采信，
           继续确定性等待；
        4. 结束后解析 JSON；解析失败/超时/异常 → 确定性兜底报告；
        5. 写报告、写元数据、投递给 DeliveryRouter。
        """
        raw = ""
        failure = ""

        try:
            run = await asyncio.wait_for(
                Runner.run(agent, background_agent_prompt(task), max_turns=MONITOR_MAX_TURNS),
                timeout=self.monitor_timeout,
            )
            raw = (run.final_output or "").strip()
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            failure = f"后台任务agent 超过 {self.monitor_timeout:.0f} 秒没有给出结论"
            log("后台任务agent", f"⚠ {task.task_id} 本地超时 → 改为确定性等待进程结束")
        except Exception as exc:
            failure = f"后台任务agent 异常：{type(exc).__name__}: {exc}"
            log("后台任务agent", f"⚠ {task.task_id} 运行失败（{failure}）→ 改为确定性等待")

        # 如果 agent 没启动进程（或启动失败），主 agent 的工具还在等握手
        if not task.started:
            reason = failure or task.start_error or "后台任务agent 没有调用 start_process"
            task.start_error = reason
            task.started_event.set()
            log("后台任务agent", f"✗ {task.task_id} 没有启动进程：{reason}")
            return

        # 复核：不管模型怎么说，进程没结束就不算完成
        if not task.finished:
            remaining = self._remaining_budget(task)
            log(
                "后台任务agent",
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
            verdict = parse_verdict(
                raw,
                exit_code=task.exit_code,
                done_marker=task.done_marker,
            )
            source = "background_agent"
            log(
                "后台任务agent",
                f"← {task.task_id} 结论：{STATUS_LABELS.get(verdict.status, verdict.status)}"
                f"（退出码 {task.exit_code}）",
            )
        else:
            verdict = fallback_verdict(task, failure or "后台任务agent 没有给出报告")
            source = "fallback"
            log(
                "后台任务agent",
                f"← {task.task_id} 使用确定性兜底报告（{failure or '无模型输出'}）",
            )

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
        try:
            report_path.write_text(render_report(result), encoding="utf-8")
        except OSError as exc:
            # 报告写不出去也不能阻止结果投递：主 agent 仍然应该收到通知
            log("后台任务", f"⚠ 写报告失败（{exc}），继续投递结果")

        task.report = result
        task.status = result.status
        task.finished = True
        if task.finished_at is None:
            task.finished_at = time.time()
        self._write_meta(task)
        self.completed += 1

        log(
            "后台任务",
            f"← {result.describe()}；报告 {report_path.relative_to(self.root)}",
        )
        if self.router is not None:
            try:
                self.router.submit(result)
            except Exception as exc:
                # 投递失败不应让监控任务带着未处理异常退出；至少日志里留痕
                log("后台任务", f"⚠ 投递结果到主循环失败：{type(exc).__name__}: {exc}")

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
        """还没收尾的任务（可能启动中、运行中，或进程结束但监控尚未收尾）。"""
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
            elif not task.started:
                state = "启动中（等待后台任务agent）"
            elif task.finished:
                state = "进程已结束，等待监控收尾"
            else:
                state = "运行中"
            pid = task.pid or "—"
            lines.append(
                f"- {task.task_id}「{task.name}」：{state}；"
                f"PID {pid}；已运行 {task.duration():.1f}s；"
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
        f"- 报告来源：{'后台任务agent' if result.source == 'background_agent' else '确定性兜底'}\n\n"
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
        "【结论（后台任务agent / 确定性兜底）】\n"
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
