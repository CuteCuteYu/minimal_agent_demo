"""用 Windows API ``CreateProcessW`` 启动“完全独立”的后台进程，并观测它。

为什么不用 ``subprocess.Popen``：

* ``subprocess`` 最终也走 CreateProcess，但它把子进程的 stdin/stdout/stderr
  接成当前进程的管道，父进程一退出/管道一关，子进程的写入就可能失败；
* 这里要的是“主 agent 结束本轮、甚至整个主进程退出之后，后台任务还继续跑”，
  所以把子进程的 stdout/stderr **直接重定向到日志文件**，不经过父进程的管道，
  父进程只做两件事：记下 PID/句柄，定时读日志文件。

本模块只做四件事（全部是同步、几十微秒级的系统调用）：

1. ``create_process()``：CreateProcessW 启动进程，stdout/stderr 落日志，
   环境变量强制 Python 用 UTF-8、不缓冲；
2. ``pid_alive()``：用 ``OpenProcess`` + 进程创建时间判断“这个 PID 是否还是
   原来那个进程”（避免 PID 复用误判）；
3. ``query_process()``：用保留的进程句柄 ``WaitForSingleObject`` + 
   ``GetExitCodeProcess`` 判断是否退出、退出码是多少；
4. ``LogTailer``：按字节偏移增量读取日志，只交出“完整行”。

“完全独立”的几层保证：

* ``CREATE_NEW_PROCESS_GROUP``：新的进程组，父进程的 Ctrl+C 不会打给它；
* ``CREATE_NO_WINDOW``：没有控制台窗口；
* ``CREATE_BREAKAWAY_FROM_JOB``：尽量从父进程所在的 Job 里脱离（失败就重试，
  不影响启动）；
* 不创建 Job Object、不持有会杀死子进程的句柄：父进程退出不会带走子进程。

注意：本模块只能在 Windows 上导入（demo 的定位就是展示 Windows API）。
"""

from __future__ import annotations

import ctypes  # 调 kernel32 的唯一入口
import os  # 构造子进程环境变量块
import sys  # 平台检查 + 默认解释器路径
import time  # started_at / 等待退出
from ctypes import wintypes  # Windows 基础类型
from dataclasses import dataclass, field  # 进程句柄与状态用数据类承载
from pathlib import Path  # 日志路径

if sys.platform != "win32":  # 整个 demo 依赖 kernel32
    raise ImportError("win_process 只能在 Windows 上使用（需要 kernel32 的 CreateProcessW）")

# ============================================================
# 一、kernel32 常量与结构体
# ============================================================

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value

# CreateFileW
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
CREATE_ALWAYS = 2
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x00000080

# 句柄可继承
HANDLE_FLAG_INHERIT = 0x00000001

# STARTUPINFOW.dwFlags
STARTF_USESHOWWINDOW = 0x00000001
STARTF_USESTDHANDLES = 0x00000100

# ShowWindow
SW_HIDE = 0

# CreateProcessW.dwCreationFlags
CREATE_BREAKAWAY_FROM_JOB = 0x01000000  # 尽量脱离父进程的 Job
CREATE_NEW_PROCESS_GROUP = 0x00000200  # 新进程组：父进程 Ctrl+C 不影响它
CREATE_NO_WINDOW = 0x08000000  # 不创建控制台窗口
CREATE_UNICODE_ENVIRONMENT = 0x00000400  # 环境变量块是 UTF-16

# WaitForSingleObject
WAIT_OBJECT_0 = 0x00000000
WAIT_TIMEOUT = 0x00000102
WAIT_FAILED = 0xFFFFFFFF

# OpenProcess / GetExitCodeProcess
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x00100000
STILL_ACTIVE = 259

# 常见 Win32 错误码
ERROR_ACCESS_DENIED = 5
ERROR_FILE_NOT_FOUND = 2
ERROR_PATH_NOT_FOUND = 3
ERROR_BAD_EXE_FORMAT = 193


class STARTUPINFOW(ctypes.Structure):
    """STARTUPINFOW：只用到标准句柄和“隐藏窗口”两个字段。"""

    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class PROCESS_INFORMATION(ctypes.Structure):
    """PROCESS_INFORMATION：pid、主线程句柄、进程句柄。"""

    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


class SECURITY_ATTRIBUTES(ctypes.Structure):
    """CreateFileW 的安全属性：让日志句柄可被继承。"""

    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", wintypes.LPVOID),
        ("bInheritHandle", wintypes.BOOL),
    ]


class FILETIME(ctypes.Structure):
    """FILETIME：进程创建时间，用来识别 PID 复用。"""

    _fields_ = [
        ("dwLowDateTime", wintypes.DWORD),
        ("dwHighDateTime", wintypes.DWORD),
    ]


# ------------------------------------------------------------
# 函数签名：不声明 argtypes/restype 在 64 位下会把指针截成 int
# ------------------------------------------------------------

kernel32.CreateProcessW.argtypes = [
    wintypes.LPCWSTR,  # lpApplicationName
    wintypes.LPWSTR,  # lpCommandLine（可写缓冲区）
    ctypes.POINTER(SECURITY_ATTRIBUTES),  # lpProcessAttributes
    ctypes.POINTER(SECURITY_ATTRIBUTES),  # lpThreadAttributes
    wintypes.BOOL,  # bInheritHandles
    wintypes.DWORD,  # dwCreationFlags
    wintypes.LPVOID,  # lpEnvironment
    wintypes.LPCWSTR,  # lpCurrentDirectory
    ctypes.POINTER(STARTUPINFOW),  # lpStartupInfo
    ctypes.POINTER(PROCESS_INFORMATION),  # lpProcessInformation
]
kernel32.CreateProcessW.restype = wintypes.BOOL

kernel32.CreateFileW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
    ctypes.POINTER(SECURITY_ATTRIBUTES),
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.HANDLE,
]
kernel32.CreateFileW.restype = wintypes.HANDLE

kernel32.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
kernel32.SetHandleInformation.restype = wintypes.BOOL

kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel32.WaitForSingleObject.restype = wintypes.DWORD

kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
kernel32.GetExitCodeProcess.restype = wintypes.BOOL

kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE

kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL

kernel32.GetProcessTimes.argtypes = [
    wintypes.HANDLE,
    ctypes.POINTER(FILETIME),
    ctypes.POINTER(FILETIME),
    ctypes.POINTER(FILETIME),
    ctypes.POINTER(FILETIME),
]
kernel32.GetProcessTimes.restype = wintypes.BOOL

kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
kernel32.TerminateProcess.restype = wintypes.BOOL

# ============================================================
# 二、数据结构
# ============================================================


@dataclass
class StartedProcess:
    """一个已经启动的后台进程：保留句柄，供后续轮询退出状态。"""

    pid: int
    handle: int
    creation_time_ns: int  # 1601-01-01 起的 100ns 数，用于识别 PID 复用
    command_line: str
    cwd: Path
    log_path: Path
    started_at: float  # time.time()，写报告用
    _closed: bool = field(default=False, repr=False)

    def close(self) -> None:
        """关闭父进程这边的句柄。

        只关闭句柄，不杀进程：后台进程是独立的，关掉句柄它照样跑。
        """
        if not self._closed and self.handle:
            kernel32.CloseHandle(self.handle)
        self._closed = True
        self.handle = 0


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


# ============================================================
# 三、内部工具：Win32 错误、时间、编码
# ============================================================


def _win_error(code: int | None = None) -> OSError:
    """把 GetLastError 变成一个带可读原因的 OSError。"""
    error = ctypes.get_last_error() if code is None else code
    return ctypes.WinError(error)


def _launch_error(command_line: str) -> OSError:
    """CreateProcess 失败时给出比“参数错误”更有用的提示。"""
    error = ctypes.get_last_error()
    if error == ERROR_FILE_NOT_FOUND:
        reason = "找不到可执行文件（命令的第一个参数要能被系统解析到）"
    elif error == ERROR_PATH_NOT_FOUND:
        reason = "工作目录或可执行文件路径不存在"
    elif error == ERROR_BAD_EXE_FORMAT:
        reason = "目标文件不是可执行程序"
    elif error == ERROR_ACCESS_DENIED:
        reason = "拒绝访问（可能被安全软件拦截，或需要管理员权限）"
    else:
        reason = ctypes.FormatError(error).strip() or f"Win32 错误 {error}"
    return OSError(
        error,
        f"CreateProcessW 失败：{reason}；命令：{command_line}",
    )


def _filetime_to_ns(value: FILETIME) -> int:
    """FILETIME（100ns）→ 纳秒整数，方便比较。"""
    ticks = (int(value.dwHighDateTime) << 32) | int(value.dwLowDateTime)
    return ticks * 100


def _get_creation_time_ns(handle: int) -> int:
    """读取进程创建时间；读不到返回 0（调用方把它当成“不做复用校验”）。"""
    created = FILETIME()
    exited = FILETIME()
    kernel = FILETIME()
    user = FILETIME()
    ok = kernel32.GetProcessTimes(
        handle,
        ctypes.byref(created),
        ctypes.byref(exited),
        ctypes.byref(kernel),
        ctypes.byref(user),
    )
    return _filetime_to_ns(created) if ok else 0


def _get_exit_code(handle: int) -> int | None:
    """读取退出码；进程还活着时返回 None（STILL_ACTIVE 不算退出码）。"""
    code = wintypes.DWORD()
    if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
        return None
    if code.value == STILL_ACTIVE:
        return None
    return int(code.value)


def decode_output(data: bytes) -> str:
    """把子进程输出解码成文本。

    子进程环境里强制了 ``PYTHONIOENCODING=utf-8``，所以 Python 任务都是 UTF-8；
    但也允许 agent 启动任意命令（比如输出 GBK 的老工具），所以按 UTF-8 → GBK
    的顺序严格试一次，最后才用替换字符兜底。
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
    """读取日志文件末尾约 ``max_chars`` 个字符。

    先按 UTF-8 每字符最多 4 字节粗估要读多少字节，再解码、截断。日志是持续
    追加的，这里只用于“给监控 agent / 主 agent 看最后一段”，不追求精确。
    """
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


# ============================================================
# 四、环境变量块：强制 Python 子进程 UTF-8 + 不缓冲
# ============================================================


def build_environment_block(extra: dict[str, str] | None = None) -> ctypes.Array:
    """构造 CreateProcessW 需要的 UTF-16 环境变量块。

    格式是 ``KEY=VALUE\\0KEY=VALUE\\0\\0``。默认给 Python 子进程加三件事：

    * ``PYTHONIOENCODING=utf-8``：重定向到文件时 Python 默认按系统代码页（中文
      机器是 GBK）写，读日志会乱码；
    * ``PYTHONUNBUFFERED=1``：不缓冲，监控 agent 才能实时看到进度；
    * ``PYTHONUTF8=1``：Python 3.7+ 的 UTF-8 模式，双保险。

    非 Python 命令会忽略这些变量，没有副作用。
    """
    merged = {key: value for key, value in os.environ.items() if key and "=" not in key}
    merged.update(
        {
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUNBUFFERED": "1",
            "PYTHONUTF8": "1",
        }
    )
    if extra:
        merged.update({key: str(value) for key, value in extra.items() if key})

    # Windows 的约定是大小写不敏感排序；不排序也能用，排了更接近系统行为
    entries = [f"{key}={value}" for key, value in merged.items()]
    entries.sort(key=str.lower)
    data = "\0".join(entries) + "\0\0"
    return ctypes.create_unicode_buffer(data, len(data) + 1)


# ============================================================
# 五、启动进程
# ============================================================


def _open_log(path: Path) -> int:
    """打开（清空）日志文件，并设置成可继承句柄。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = kernel32.CreateFileW(
        str(path),
        GENERIC_WRITE,
        FILE_SHARE_READ | FILE_SHARE_WRITE,  # 父进程要能同时读
        None,
        CREATE_ALWAYS,
        FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if handle in (None, 0, INVALID_HANDLE_VALUE):
        raise _win_error()
    if not kernel32.SetHandleInformation(handle, HANDLE_FLAG_INHERIT, HANDLE_FLAG_INHERIT):
        kernel32.CloseHandle(handle)
        raise _win_error()
    return int(handle)


def _open_nul() -> int:
    """打开 NUL 作为子进程 stdin：后台任务不应该等待键盘输入。"""
    handle = kernel32.CreateFileW(
        "NUL",
        GENERIC_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE,
        None,
        OPEN_EXISTING,
        0,
        None,
    )
    if handle in (None, 0, INVALID_HANDLE_VALUE):
        raise _win_error()
    if not kernel32.SetHandleInformation(handle, HANDLE_FLAG_INHERIT, HANDLE_FLAG_INHERIT):
        kernel32.CloseHandle(handle)
        raise _win_error()
    return int(handle)


def _create_process_once(
    command_line: str,
    *,
    cwd: Path,
    log_handle: int,
    nul_handle: int,
    environment: ctypes.Array,
    flags: int,
):
    """调一次 CreateProcessW；失败返回 None 并保留 GetLastError。"""
    startup = STARTUPINFOW()
    startup.cb = ctypes.sizeof(STARTUPINFOW)
    startup.dwFlags = STARTF_USESTDHANDLES | STARTF_USESHOWWINDOW
    startup.wShowWindow = SW_HIDE
    startup.hStdInput = nul_handle
    startup.hStdOutput = log_handle
    startup.hStdError = log_handle

    command_buffer = ctypes.create_unicode_buffer(command_line)
    info = PROCESS_INFORMATION()

    ok = kernel32.CreateProcessW(
        None,  # 不指定 application name：从命令行第一个 token 解析
        ctypes.cast(command_buffer, wintypes.LPWSTR),
        None,
        None,
        True,  # bInheritHandles：日志/NUL 句柄要传给子进程
        flags,
        ctypes.cast(environment, wintypes.LPVOID),
        str(cwd),
        ctypes.byref(startup),
        ctypes.byref(info),
    )
    if not ok:
        return None
    return info


def create_process(
    command_line: str,
    *,
    cwd: Path | str | None = None,
    log_path: Path | str,
    extra_env: dict[str, str] | None = None,
) -> StartedProcess:
    """用 CreateProcessW 启动一个独立进程，stdout/stderr 写入 ``log_path``。

    Args:
        command_line: 完整命令行（第一个 token 是 exe；含空格的路径要加引号）。
        cwd: 工作目录；None 表示当前目录。
        log_path: 日志文件；每次启动都会清空重写。
        extra_env: 追加/覆盖的环境变量。

    Returns:
        ``StartedProcess``：pid、进程句柄、创建时间、日志路径。

    Raises:
        OSError: CreateProcessW 失败（带 Win32 错误码与可读提示）。
    """
    text = (command_line or "").strip()
    if not text:
        raise ValueError("command_line 不能为空")

    workdir = Path(cwd or os.getcwd()).resolve()
    if not workdir.is_dir():
        raise OSError(ERROR_PATH_NOT_FOUND, f"工作目录不存在：{workdir}")

    target_log = Path(log_path).resolve()
    log_handle = _open_log(target_log)
    nul_handle = 0
    try:
        nul_handle = _open_nul()
        environment = build_environment_block(extra_env)

        # 先尝试“从 Job 里脱离”；父进程不在 Job（或 Job 不允许）时 CreateProcess
        # 会以 ERROR_ACCESS_DENIED 失败，这时退回普通启动即可。
        base_flags = (
            CREATE_NO_WINDOW
            | CREATE_NEW_PROCESS_GROUP
            | CREATE_UNICODE_ENVIRONMENT
        )
        info = _create_process_once(
            text,
            cwd=workdir,
            log_handle=log_handle,
            nul_handle=nul_handle,
            environment=environment,
            flags=base_flags | CREATE_BREAKAWAY_FROM_JOB,
        )
        if info is None and ctypes.get_last_error() == ERROR_ACCESS_DENIED:
            info = _create_process_once(
                text,
                cwd=workdir,
                log_handle=log_handle,
                nul_handle=nul_handle,
                environment=environment,
                flags=base_flags,
            )
        if info is None:
            raise _launch_error(text)

        pid = int(info.dwProcessId)
        process_handle = int(info.hProcess)
        kernel32.CloseHandle(info.hThread)  # 主线程句柄用不到，立刻关掉

        creation_time = _get_creation_time_ns(process_handle)
        return StartedProcess(
            pid=pid,
            handle=process_handle,
            creation_time_ns=creation_time,
            command_line=text,
            cwd=workdir,
            log_path=target_log,
            started_at=time.time(),
        )
    finally:
        # 子进程已经继承了副本，父进程这边的句柄可以关
        if nul_handle:
            kernel32.CloseHandle(nul_handle)
        kernel32.CloseHandle(log_handle)


# ============================================================
# 六、判断进程是否还活着
# ============================================================


def pid_alive(pid: int, creation_time_ns: int | None = None) -> bool:
    """判断 PID 对应的进程是否仍然存在（可选校验创建时间，防 PID 复用）。

    * ``OpenProcess`` 失败且错误是“参数无效” → 进程已不存在；
    * 错误是“拒绝访问” → 进程存在，只是没权限，保守返回 True；
    * 拿到句柄后比对创建时间：对不上说明 PID 被系统复用给了新进程 → False；
    * 再用 ``GetExitCodeProcess`` 排除“句柄还在、进程已退出”的窗口。
    """
    if pid <= 0:
        return False
    handle = kernel32.OpenProcess(
        PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE,
        False,
        int(pid),
    )
    if handle in (None, 0, INVALID_HANDLE_VALUE):
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED
    try:
        if creation_time_ns:
            actual = _get_creation_time_ns(int(handle))
            if actual and actual != creation_time_ns:
                return False  # PID 已经属于另一个进程
        code = wintypes.DWORD()
        if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            if code.value != STILL_ACTIVE:
                return False
        return True
    finally:
        kernel32.CloseHandle(handle)


def query_process(process: StartedProcess) -> ProcessStatus:
    """探测进程状态：优先用创建时保留的句柄，再用 PID 复核。

    这里不阻塞（等待 0 毫秒），适合在主循环/监控循环里反复调用。
    """
    if process._closed or not process.handle:
        # 句柄已被关闭时只能退回 PID 检查（退出码就查不到了）
        alive = pid_alive(process.pid, process.creation_time_ns or None)
        return ProcessStatus(alive=alive, exit_code=None, reason="running" if alive else "pid_gone")

    code = kernel32.WaitForSingleObject(process.handle, 0)
    if code == WAIT_OBJECT_0:
        return ProcessStatus(
            alive=False,
            exit_code=_get_exit_code(process.handle),
            reason="exited",
        )
    if code == WAIT_TIMEOUT:
        # 句柄没信号，但 PID 可能已经消失（例如句柄被复制/异常场景），按需求再查一次 PID
        if pid_alive(process.pid, process.creation_time_ns or None):
            return ProcessStatus(alive=True, exit_code=None, reason="running")
        return ProcessStatus(
            alive=False,
            exit_code=_get_exit_code(process.handle),
            reason="pid_gone",
        )
    raise _win_error()


def wait_for_exit(process: StartedProcess, timeout: float = 60.0) -> ProcessStatus:
    """阻塞等待进程退出（只给测试/CLI 收尾用，agent loop 里不要调）。"""
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        status = query_process(process)
        if not status.alive:
            return status
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return status
        time.sleep(min(0.1, remaining))


def terminate_process(process: StartedProcess, exit_code: int = 1) -> bool:
    """强制结束进程（仅用于测试清理；正常流程不杀后台任务）。"""
    if process._closed or not process.handle:
        return False
    if not pid_alive(process.pid, process.creation_time_ns or None):
        return False
    return bool(kernel32.TerminateProcess(process.handle, int(exit_code)))


# ============================================================
# 七、日志增量读取
# ============================================================


class LogTailer:
    """按字节偏移增量读取日志，只返回“已经写完的完整行”。

    为什么不每次读整个文件：长任务日志可能有几 MB，每 0.5 秒全量解码一次
    既慢又浪费。这里记录字节偏移，每次只读新增部分；不完整的最后一行留在
    ``_pending`` 里，等下一次换行符到了再一起交出（避免把 UTF-8 多字节字符
    从中间切断）。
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
