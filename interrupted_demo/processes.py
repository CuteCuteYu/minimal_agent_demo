"""跨平台的命令与后台任务管理：只用 Python 标准库，不碰任何平台专有 API。

这里的“跨平台”不是一句口号，具体落到三件事上：

1. **不经过 shell**：``program`` 和 ``args`` 分开传给 ``subprocess.Popen``。
   Windows 上底层是 ``CreateProcessW``，POSIX 上是 ``execvp``；Python 自己处理
   引号与参数转义，不需要 ``shell=True``，也就不存在 ``cmd`` / ``/bin/sh``
   这一层中间进程——所以“杀掉命令”只需要杀掉一个直接子进程。
2. **前台命令可取消**：``CommandRunner.run`` 把阻塞的 ``communicate`` 放进
   线程里，外层 ``await`` 可以随时被取消；取消/超时时调用 ``Popen.kill()``，
   Windows 与 POSIX 都支持。
3. **后台任务可清场**：``BackgroundTasks`` 保存 ``Popen`` 句柄，打断或退出时
   逐个 ``kill()``。不依赖 ``taskkill``、``Job Object``、``ctypes`` 或
   ``CREATE_NEW_PROCESS_GROUP``。

**边界**：只杀直接子进程，不递归杀进程树。因为不经过 shell，一个命令就是
一个进程；需要管道/多步逻辑时，让模型写一个 Python 脚本再运行，而不是拼
shell 命令。如果子进程自己又启动了孙进程，本模块不会追踪（README 里写明）。
"""

from __future__ import annotations

import asyncio  # to_thread：把阻塞的 communicate 挪出事件循环
import json  # 工具返回值序列化
import os  # 环境变量、平台判断
import shlex  # POSIX 下把 argv 拼成可读命令
import subprocess  # 跨平台启动/结束进程
import sys  # 识别 "python" 别名、拿当前解释器
import time  # 计时
from dataclasses import dataclass  # 结果/任务结构
from pathlib import Path  # 工作目录与日志路径
from typing import Callable  # on_start 回调类型

IS_WINDOWS = os.name == "nt"

# 单次命令的超时范围：太短会误杀正常命令，太长会让 Ctrl+C 之外还要等很久
MIN_TIMEOUT = 1.0
MAX_TIMEOUT = 300.0
DEFAULT_TIMEOUT = 60.0

# 返回给模型的单段输出上限：避免一次命令把上下文撑爆
MAX_OUTPUT_CHARS = 4000


# ============================================================
# 一、命令解析与输出解码
# ============================================================


def resolve_program(program: str) -> str:
    """把模型写的程序名换成真正可执行的路径。

    只做一件“聪明事”：``python`` / ``python3`` / ``py`` 统一指向当前解释器
    （``sys.executable``），保证子进程和 demo 用的是同一个虚拟环境。
    其它程序名原样交给 ``Popen``，找不到就报错，不猜。
    """
    text = (program or "").strip()
    if not text:
        raise ValueError("program 不能为空")
    if text.lower() in {"python", "python3", "py"}:
        return sys.executable
    return text


def resolve_argv(program: str, args: list[str] | None) -> list[str]:
    """``program + args`` → 完整 argv；参数只接受字符串，避免隐式转换出怪命令。"""
    resolved = resolve_program(program)
    argv = [resolved]
    for item in args or []:
        if not isinstance(item, str):
            raise ValueError(f"args 里只能是字符串，收到 {type(item).__name__}")
        argv.append(item)
    return argv


def format_argv(argv: list[str]) -> str:
    """把 argv 拼成给人看的命令行（仅用于日志/提示，不拿去执行）。"""
    if IS_WINDOWS:
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


def decode_output(data: bytes) -> str:
    """解码子进程输出：UTF-8 → GBK → 带替换字符的 UTF-8。

    Python 子进程会被注入 ``PYTHONIOENCODING=utf-8``，但 demo 也允许运行任意
    程序（比如输出 GBK 的旧工具），所以多试一种编码。
    """
    if not data:
        return ""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        return data.decode("gbk")
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="replace")


def truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    """超长输出截断并标注原长度；返回给模型的内容必须有上限。"""
    text = text or ""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n…（已截断，原文共 {len(text)} 字符）"


# ============================================================
# 二、结束进程：只杀直接子进程
# ============================================================


def kill_process(process: subprocess.Popen, timeout: float = 3.0) -> bool:
    """结束一个 ``Popen``；返回“调用前它是否还活着”。

    Windows 的 ``Popen.kill()`` 是 ``TerminateProcess``，POSIX 是 ``SIGKILL``；
    两边都不需要额外的平台 API。已经退出的进程直接返回 False，重复调用安全。
    """
    if process.poll() is not None:
        return False
    try:
        process.kill()
    except OSError:
        return False
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        # 极少数卡在不可中断状态；保留句柄，至少没有继续等
        pass
    return True


# ============================================================
# 三、前台命令：可以超时、可以被取消
# ============================================================


@dataclass
class CommandResult:
    """一次前台命令的完整结果（也会被序列化给模型）。"""

    ok: bool
    command: str
    pid: int
    exit_code: int | None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    duration_seconds: float = 0.0
    error: str = ""

    def to_json(self) -> str:
        """工具返回值：JSON 字符串，模型不需要自己拼格式。"""
        payload = {
            "ok": self.ok,
            "command": self.command,
            "pid": self.pid,
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "duration_seconds": round(self.duration_seconds, 2),
            "stdout": truncate(self.stdout),
            "stderr": truncate(self.stderr),
            "error": self.error,
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)


class CommandRunner:
    """管理“当前正在跑的前台命令”。

    ``_live`` 保存 pid → (Popen, 命令行)。``kill_all()`` 在打断收尾时调用：
    即使某个工具协程没来得及走 ``finally``，这里也能把进程补杀掉。
    """

    def __init__(
        self,
        workdir: Path,
        *,
        on_start: Callable[[subprocess.Popen], None] | None = None,
    ) -> None:
        self.workdir = Path(workdir)
        self._live: dict[int, tuple[subprocess.Popen, str]] = {}
        self._on_start = on_start

    def live_commands(self) -> list[str]:
        """当前仍在运行的命令（pid + 命令行），用于 /status 和打断报告。"""
        alive: list[str] = []
        for pid, (process, command) in list(self._live.items()):
            if process.poll() is None:
                alive.append(f"前台命令 {command}（pid {pid}）")
        return alive

    async def run(
        self,
        program: str,
        args: list[str] | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT,
    ) -> CommandResult:
        """跑一条前台命令，等它结束；超时/取消时杀掉它。

        取消来自上层 ``result.cancel()``：``asyncio.to_thread`` 里的
        ``communicate`` 不会立刻停，但这里会在取消分支里 ``kill()``，
        线程随之返回，不会留下孤儿进程。
        """
        try:
            argv = resolve_argv(program, args)
        except ValueError as exc:
            return CommandResult(
                ok=False,
                command="",
                pid=0,
                exit_code=None,
                error=str(exc),
            )

        command = format_argv(argv)
        try:
            timeout = float(timeout_seconds)
        except (TypeError, ValueError):
            timeout = DEFAULT_TIMEOUT
        timeout = max(MIN_TIMEOUT, min(MAX_TIMEOUT, timeout))

        env = os.environ.copy()
        # 让 Python 子进程按 UTF-8、无缓冲输出，日志才实时可读
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONUTF8"] = "1"

        started = time.monotonic()
        try:
            process = subprocess.Popen(
                argv,
                cwd=str(self.workdir),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                close_fds=True,
            )
        except OSError as exc:
            return CommandResult(
                ok=False,
                command=command,
                pid=0,
                exit_code=None,
                duration_seconds=time.monotonic() - started,
                error=f"启动失败：{type(exc).__name__}: {exc}",
            )

        self._live[process.pid] = (process, command)
        if self._on_start is not None:
            try:
                self._on_start(process)
            except Exception:  # noqa: BLE001 - 回调只用于日志，不能影响命令本身
                pass

        timed_out = False

        def communicate() -> tuple[bytes, bytes]:
            """在线程里阻塞等待；超时就地杀掉再收尾，返回已有输出。"""
            nonlocal timed_out
            try:
                return process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                kill_process(process)
                return process.communicate()

        try:
            out, err = await asyncio.to_thread(communicate)
        except asyncio.CancelledError:
            # Ctrl+C → result.cancel() 会取消工具任务，走到这里
            kill_process(process)
            raise
        except Exception as exc:  # noqa: BLE001 - 线程里的意外错误也要收干净
            kill_process(process)
            return CommandResult(
                ok=False,
                command=command,
                pid=process.pid,
                exit_code=process.poll(),
                duration_seconds=time.monotonic() - started,
                error=f"{type(exc).__name__}: {exc}",
            )
        finally:
            # 正常结束、超时、取消、异常都在这里兜一次底
            if process.poll() is None:
                kill_process(process)
            self._live.pop(process.pid, None)

        duration = time.monotonic() - started
        stdout = decode_output(out)
        stderr = decode_output(err)
        if timed_out:
            return CommandResult(
                ok=False,
                command=command,
                pid=process.pid,
                exit_code=process.returncode,
                stdout=stdout,
                stderr=stderr,
                timed_out=True,
                duration_seconds=duration,
                error=f"命令超过 {timeout:.0f} 秒被终止",
            )

        return CommandResult(
            ok=process.returncode == 0,
            command=command,
            pid=process.pid,
            exit_code=process.returncode,
            stdout=stdout,
            stderr=stderr,
            duration_seconds=duration,
        )

    def kill_all(self) -> list[str]:
        """结束所有仍在跑的前台命令；返回被结束的命令描述。"""
        stopped: list[str] = []
        for pid, (process, command) in list(self._live.items()):
            if process.poll() is None and kill_process(process):
                stopped.append(f"前台命令 {command}（pid {pid}）")
            self._live.pop(pid, None)
        return stopped


# ============================================================
# 四、后台任务：启动后立刻返回，打断/退出时清场
# ============================================================


@dataclass
class BackgroundTask:
    """一个已启动的后台进程；日志直接写文件，不经过父进程管道。"""

    id: str
    label: str
    command: str
    popen: subprocess.Popen
    log_path: Path
    started_at: float

    @property
    def pid(self) -> int:
        return int(self.popen.pid)

    def is_running(self) -> bool:
        return self.popen.poll() is None

    def status_text(self) -> str:
        """给人和模型看的一行状态。"""
        code = self.popen.poll()
        if code is None:
            elapsed = time.monotonic() - self.started_at
            return f"{self.label}（{self.id}，pid {self.pid}）运行中，已 {elapsed:.0f} 秒"
        return f"{self.label}（{self.id}，pid {self.pid}）已退出，退出码 {code}"

    def stop(self) -> bool:
        """结束这个后台进程；返回是否真的结束了。"""
        return kill_process(self.popen)


class BackgroundTasks:
    """后台任务表：只负责启动、查询、停止，不替模型做判断。"""

    def __init__(self, workdir: Path, log_dir: Path) -> None:
        self.workdir = Path(workdir)
        self.log_dir = Path(log_dir)
        self._tasks: dict[str, BackgroundTask] = {}
        self._counter = 0

    def start(
        self,
        label: str,
        program: str,
        args: list[str] | None = None,
    ) -> BackgroundTask:
        """启动一个后台进程并立即返回；stdout/stderr 写到 ``log_dir/<id>.log``。"""
        argv = resolve_argv(program, args)
        command = format_argv(argv)
        self._counter += 1
        task_id = f"task-{self._counter:02d}"

        self.log_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.log_dir / f"{task_id}.log"

        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONUTF8"] = "1"

        log_file = log_path.open("wb", buffering=0)
        try:
            process = subprocess.Popen(
                argv,
                cwd=str(self.workdir),
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                env=env,
                close_fds=True,
            )
        except OSError:
            log_file.close()
            raise
        finally:
            # 子进程已经拿到自己的句柄副本；父进程这边可以关了
            if not log_file.closed:
                log_file.close()

        task = BackgroundTask(
            id=task_id,
            label=(label or "").strip() or task_id,
            command=command,
            popen=process,
            log_path=log_path,
            started_at=time.monotonic(),
        )
        self._tasks[task_id] = task
        return task

    def get(self, task_id: str) -> BackgroundTask | None:
        return self._tasks.get((task_id or "").strip())

    def list(self) -> list[BackgroundTask]:
        """按启动顺序返回所有任务（包括已经退出的，便于排查）。"""
        return list(self._tasks.values())

    def running(self) -> list[BackgroundTask]:
        return [task for task in self._tasks.values() if task.is_running()]

    def running_descriptions(self) -> list[str]:
        """仍在运行的任务描述；与 ``stop_all()`` 的格式保持一致，便于去重。"""
        return [
            f"后台任务 {task.label}（{task.id}，pid {task.pid}）"
            for task in self.running()
        ]

    def describe(self) -> list[str]:
        """所有任务的一行状态；没有任务时返回空列表。"""
        return [task.status_text() for task in self._tasks.values()]

    def stop(self, task_id: str) -> bool:
        """停止指定任务；任务不存在或已退出返回 False。"""
        task = self.get(task_id)
        if task is None:
            return False
        return task.stop()

    def stop_all(self) -> list[str]:
        """结束所有仍在运行的任务；返回被结束的任务描述。"""
        stopped: list[str] = []
        for task in self._tasks.values():
            if task.is_running() and task.stop():
                stopped.append(f"后台任务 {task.label}（{task.id}，pid {task.pid}）")
        return stopped


def read_log_tail(path: Path, max_chars: int = 3000) -> str:
    """读取日志文件末尾约 ``max_chars`` 个字符（不加载整个文件）。"""
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > max_chars * 4:
                handle.seek(size - max_chars * 4)
            data = handle.read()
    except OSError:
        return ""
    return truncate(decode_output(data)[-max_chars:], max_chars)
