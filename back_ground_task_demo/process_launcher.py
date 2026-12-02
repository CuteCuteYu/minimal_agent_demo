"""跨平台后台进程启动器：Python ``subprocess.Popen`` + 日志文件 + 独立会话。

为什么从 Windows API 改成 Python 代码：

* 这个 demo 要在 Windows / Linux / macOS 上都能启动后台任务；
* ``subprocess.Popen`` 在 Windows 上底层仍然调用 ``CreateProcessW``，只是由
  CPython 处理句柄继承、命令行转义等细节；在 POSIX 上用 ``start_new_session``
  让子进程脱离当前终端的会话（父进程退出不会带走它）；
* stdout/stderr 仍然直接重定向到日志文件，不经过父进程管道——父进程退出后，
  子进程继续往文件里写，不会遇到“管道断了”的问题。

“完全独立”的实现方式：

| 平台 | 关键参数 | 效果 |
| --- | --- | --- |
| Windows | ``CREATE_NEW_PROCESS_GROUP`` / ``CREATE_NO_WINDOW`` / 尽量 ``CREATE_BREAKAWAY_FROM_JOB`` | 新进程组、无控制台窗口、尽量脱离 Job |
| POSIX | ``start_new_session=True`` | 新 session，脱离父进程的控制终端与进程组 |

本模块同时提供跨平台的日志增量读取（``LogTailer``）与 PID 存活检查。

还有一个 Windows 专有细节：venv 的 ``python.exe`` 是 launcher，直接 Popen 它会让
“报告 PID”和“脚本里的 os.getpid()”对不上。``_prepare_python_command`` 会改为启动
base 解释器并传入 ``__PYVENV_LAUNCHER__``，既保持 venv 的 site-packages，又只有
一个进程、PID 完全一致。
"""

from __future__ import annotations

import os  # 平台判断、环境变量、PID 检查
import re  # 识别命令的第一个 token
import shlex  # POSIX 命令行拆分
import subprocess  # 跨平台启动进程
import sys  # 识别 venv launcher / base 解释器
import time  # 启动时间
from dataclasses import dataclass  # 进程状态/句柄
from pathlib import Path  # 日志路径

IS_WINDOWS = os.name == "nt"

# Windows CreateProcess 标志（subprocess 直接透传给底层 CreateProcessW）
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000
CREATE_BREAKAWAY_FROM_JOB = 0x01000000

# OpenProcess / GetExitCodeProcess
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x00100000
STILL_ACTIVE = 259

ERROR_ACCESS_DENIED = 5


# ============================================================
# 一、跨平台进程状态
# ============================================================


@dataclass(frozen=True)
class ProcessStatus:
    """一次探测的结果。"""

    alive: bool
    exit_code: int | None
    reason: str  # running / exited / pid_gone

    def describe(self) -> str:
        if self.alive:
            return "运行中"
        if self.exit_code is None:
            return f"已结束（{self.reason}，退出码未知）"
        return f"已结束（退出码 {self.exit_code}，{self.reason}）"


def _windows_kernel32():
    """只在 Windows 上加载 kernel32，并缓存函数签名（避免每次 poll 重复设置）。"""
    global _WINDOWS_KERNEL32
    if _WINDOWS_KERNEL32 is not None:
        return _WINDOWS_KERNEL32

    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    _WINDOWS_KERNEL32 = (kernel32, ctypes, wintypes)
    return _WINDOWS_KERNEL32


_WINDOWS_KERNEL32 = None


def pid_alive(pid: int) -> bool:
    """判断 PID 对应的进程是否仍然存在（跨平台）。

    * POSIX：``os.kill(pid, 0)``；``ProcessLookupError`` = 不存在，
      ``PermissionError`` = 存在但没权限；
    * Windows：``OpenProcess`` + ``GetExitCodeProcess``；错误码 5（拒绝访问）
      说明进程存在。

    注意：PID 可能被系统复用；本模块的 ``LaunchedProcess.status()`` 优先用
    ``Popen.poll()``（保留的进程句柄），PID 检查只是二次复核。
    """
    if pid <= 0:
        return False

    if not IS_WINDOWS:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        return True

    kernel32, ctypes, wintypes = _windows_kernel32()
    handle = kernel32.OpenProcess(
        PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE,
        False,
        int(pid),
    )
    if not handle:
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED
    try:
        code = wintypes.DWORD()
        if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            if code.value != STILL_ACTIVE:
                return False
        return True
    finally:
        kernel32.CloseHandle(handle)


# ============================================================
# 二、启动进程
# ============================================================


@dataclass
class LaunchedProcess:
    """一个已经启动的后台进程。

    ``popen`` 保留进程句柄：``poll()`` 是判断退出最可靠的方式；同时保留 pid
    供 ``pid_alive`` 复核和写入任务元数据。
    """

    popen: subprocess.Popen
    pid: int
    command: str
    cwd: Path
    log_path: Path
    started_at: float

    def status(self) -> ProcessStatus:
        """非阻塞探测：优先看 Popen 句柄，再用 PID 复核。"""
        code = self.popen.poll()
        if code is not None:
            return ProcessStatus(False, int(code), "exited")
        if pid_alive(self.pid):
            return ProcessStatus(True, None, "running")
        return ProcessStatus(False, None, "pid_gone")

    def wait(self, timeout: float | None = None) -> ProcessStatus:
        """阻塞等待退出（测试/收尾用；agent loop 里用 ``status``）。"""
        try:
            code = self.popen.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return self.status()
        return ProcessStatus(False, int(code), "exited")

    def terminate(self) -> bool:
        """强制结束（仅测试清理；正常流程不杀后台任务）。"""
        if self.popen.poll() is not None:
            return False
        try:
            self.popen.kill()
        except OSError:
            return False
        return True


def quote_executable(path: str) -> str:
    """按当前平台的规则给可执行文件路径加引号。"""
    if IS_WINDOWS:
        return subprocess.list2cmdline([path])
    return shlex.quote(path)


def _popen_windows(
    command: str,
    *,
    cwd: Path,
    log_file,
    env: dict[str, str],
) -> subprocess.Popen:
    """Windows：用 subprocess 透传 CreateProcess 的独立进程标志。"""
    common = {
        "cwd": str(cwd),
        "stdin": subprocess.DEVNULL,
        "stdout": log_file,
        "stderr": subprocess.STDOUT,
        "env": env,
        "close_fds": True,
    }
    base_flags = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    try:
        return subprocess.Popen(
            command,
            creationflags=base_flags | CREATE_BREAKAWAY_FROM_JOB,
            **common,
        )
    except OSError as exc:
        # 父进程不在 Job（或 Job 不允许 breakaway）时，CreateProcess 会以
        # ERROR_ACCESS_DENIED 拒绝；退回普通启动不影响“父进程退出后子进程继续”。
        if getattr(exc, "winerror", None) == ERROR_ACCESS_DENIED:
            return subprocess.Popen(command, creationflags=base_flags, **common)
        raise


def _same_path(left: str, right: str) -> bool:
    """跨平台比较两个路径是否指向同一个文件（忽略 Windows 大小写）。"""
    try:
        return os.path.normcase(os.path.abspath(left)) == os.path.normcase(
            os.path.abspath(right)
        )
    except OSError:
        return False


def _prepare_python_command(command: str) -> tuple[str, dict[str, str]]:
    """Windows venv 专用：绕开 ``python.exe`` launcher，直接启动 base 解释器。

    背景：Windows venv 里的 ``.venv\\Scripts\\python.exe`` 不是真正的解释器，而是一个
    launcher；它 ``CreateProcess`` 出 base 解释器后自己等待。于是：

    * 我们 Popen 到的是 launcher 的 PID；
    * 脚本里 ``os.getpid()`` 打印的是 base 解释器的 PID；
    * 两个 PID 不一致，监控/报告看起来像“对不上”。

    解决办法是启动 ``sys._base_executable``（真正的解释器），并设置
    ``__PYVENV_LAUNCHER__`` 指向 venv 的 launcher。base 解释器看到这个变量后，
    仍然使用 venv 的 ``pyvenv.cfg`` / site-packages，``sys.prefix`` 还是 venv；
    但进程只有一个，PID 完全一致。

    只有命令的第一个 token 确实是我们自己的 ``sys.executable`` 时才改写；
    用户显式指定别的解释器（系统 python / python3.11）时不动。
    """
    if not IS_WINDOWS:
        return command, {}

    base = getattr(sys, "_base_executable", "") or ""
    if not base or _same_path(base, sys.executable):
        return command, {}  # 不是 venv，或 base 就是自己

    match = re.match(r'^(?P<exe>"[^"]+"|\S+)(?P<rest>.*)$', command, flags=re.S)
    if not match:
        return command, {}

    token = match.group("exe").strip('"')
    if not _same_path(token, sys.executable):
        return command, {}

    rewritten = quote_executable(base) + match.group("rest")
    return rewritten, {"__PYVENV_LAUNCHER__": sys.executable}


def launch_process(
    command: str,
    *,
    cwd: Path | str | None = None,
    log_path: Path | str,
    extra_env: dict[str, str] | None = None,
) -> LaunchedProcess:
    """跨平台启动一个独立后台进程，stdout/stderr 写入 ``log_path``。

    Args:
        command: 完整命令行。Windows 交给 CreateProcess（如果第一个 token 是
            当前 venv 的 ``python.exe``，会自动改写为 base 解释器以统一 PID）；
            POSIX 用 ``shlex.split`` 拆成 argv（不经过 shell，不支持管道/重定向）。
        cwd: 工作目录；None 表示当前目录。
        log_path: 日志文件；每次启动清空重写。
        extra_env: 追加/覆盖环境变量。

    Returns:
        ``LaunchedProcess``：Popen 句柄、pid、命令行、日志路径。

    Raises:
        OSError / ValueError: 工作目录不存在、命令为空、可执行文件找不到等。
    """
    text = (command or "").strip()
    if not text:
        raise ValueError("command 不能为空")

    actual_command, venv_env = _prepare_python_command(text)

    workdir = Path(cwd or os.getcwd()).resolve()
    if not workdir.is_dir():
        raise FileNotFoundError(f"工作目录不存在：{workdir}")

    target_log = Path(log_path).resolve()
    target_log.parent.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    env.update(venv_env)
    env.update(
        {
            # 让 Python 子进程输出 UTF-8、不缓冲，后台任务agent 才能实时看到进度
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUNBUFFERED": "1",
            "PYTHONUTF8": "1",
        }
    )
    if extra_env:
        env.update({key: str(value) for key, value in extra_env.items() if key})

    # 二进制、无缓冲：父进程关闭文件对象后，子进程继承的句柄仍然有效
    log_file = target_log.open("wb", buffering=0)
    try:
        if IS_WINDOWS:
            popen = _popen_windows(actual_command, cwd=workdir, log_file=log_file, env=env)
        else:
            args = shlex.split(actual_command)
            if not args:
                raise ValueError("command 解析后为空")
            popen = subprocess.Popen(
                args,
                cwd=str(workdir),
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                env=env,
                close_fds=True,
                start_new_session=True,  # 新 session：父进程退出不会带走它
            )
    finally:
        log_file.close()  # 子进程已有自己的副本

    return LaunchedProcess(
        popen=popen,
        pid=int(popen.pid),
        command=actual_command,
        cwd=workdir,
        log_path=target_log,
        started_at=time.time(),
    )


# ============================================================
# 三、日志读取
# ============================================================


def decode_output(data: bytes) -> str:
    """把子进程输出解码成文本。

    子进程环境强制了 ``PYTHONIOENCODING=utf-8``；也允许启动任意命令（比如输出
    GBK 的老工具），所以按 UTF-8 → GBK 严格试一次，最后才用替换字符兜底。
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


def read_log_tail(path: Path | str, max_chars: int = 6000) -> str:
    """读取日志文件末尾约 ``max_chars`` 个字符（跨平台）。"""
    target = Path(path)
    if not target.is_file():
        return ""
    try:
        size = target.stat().st_size
        with target.open("rb") as handle:
            if size > max_chars * 4:
                handle.seek(size - max_chars * 4)
            data = handle.read()
    except OSError:
        return ""
    return decode_output(data)[-max_chars:]


class LogTailer:
    """按字节偏移增量读取日志，只返回“已经写完的完整行”。

    长任务日志可能有几 MB，每 0.5 秒全量解码既慢又浪费。这里记录字节偏移，
    每次只读新增部分；不完整的最后一行留在 ``_pending`` 里，等换行符到了再
    一起交出（避免把 UTF-8 多字节字符从中间切断）。
    """

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.offset = 0
        self._pending = b""

    def read_new(self) -> str:
        """读取自上次调用以来新增的完整行；没有新内容时返回空串。"""
        try:
            size = self.path.stat().st_size
        except OSError:
            return ""
        if size <= self.offset:
            return ""

        try:
            with self.path.open("rb") as handle:
                handle.seek(self.offset)
                data = handle.read()
        except OSError:
            return ""

        if not data:
            return ""
        self.offset += len(data)
        self._pending += data

        cut = self._pending.rfind(b"\n") + 1
        if cut <= 0:
            return ""  # 只有半行，等下一段
        chunk = self._pending[:cut]
        self._pending = self._pending[cut:]
        return decode_output(chunk)

    def drain(self) -> str:
        """进程结束时把最后没有换行符的半行也交出来。"""
        chunk, self._pending = self._pending, b""
        return decode_output(chunk)

    def total_read(self) -> int:
        """已经从文件里读走的字节数（不含 pending）。"""
        return self.offset - len(self._pending)
