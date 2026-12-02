"""folder 权限下注入子进程的审计钩子（PEP 578）。

父进程（``permissions.PrivilegePolicy.build_command``）启动 Python 子进程时做两件事：

* 把本文件所在目录放进 ``PYTHONPATH``——Python 启动时会自动 ``import sitecustomize``；
* 设置 ``PRIVILEGE_MODE=folder`` 与 ``PRIVILEGE_ROOT=<根目录>``。

本文件只做一件事：用 ``sys.addaudithook`` 注册钩子，把子进程的**写入**限制在根目录内，
**读取**限制在根目录 + Python 运行时（解释器 / 标准库 / 站点包，因为 import 必须读它们），
并禁止启动新进程、禁止 import ``ctypes``——这两条是绕过 Python 层路径检查最常见的出口。

为什么不只靠 ``cwd``：``subprocess`` 的 ``cwd`` 只决定相对路径的起点，脚本里写
``open(r"C:\\Windows\\x", "w")`` 照样成功。审计钩子是 Python 解释器自己每次文件操作都会
路过的地方，所以能把「脚本内部」也一起管住。

它不 import demo 里任何模块：子进程的工作目录、``sys.path`` 都可能与父进程不同。
"""

from __future__ import annotations

import os
import sys

# os.open 的写标志：只要有任意一个，就按「写」处理
_WRITE_FLAGS = (
    os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
)

# 这些模块能用原生内存调用绕过 Python 层的路径检查，folder 模式下直接不让加载
_DENY_IMPORTS = frozenset({"ctypes", "_ctypes", "cffi"})

# 会拉起新进程的事件：新进程不会继承本钩子，必须挡住
_DENY_SPAWN_EVENTS = frozenset(
    {
        "os.system",
        "os.exec",
        "os.spawn",
        "os.posix_spawn",
        "os.startfile",
        "subprocess.Popen",
    }
)

# 只带一个路径参数的修改类事件
_MUTATE_EVENTS = frozenset(
    {
        "os.remove",
        "os.rmdir",
        "os.mkdir",
        "os.makedirs",
        "os.chmod",
        "os.chown",
        "os.utime",
        "os.truncate",
        "os.link",
        "os.symlink",
        "os.mkfifo",
        "os.mknod",
    }
)

# 两个路径参数的修改类事件
_RENAME_EVENTS = frozenset({"os.rename", "os.replace"})

# 只读的目录遍历事件
_READ_EVENTS = frozenset({"os.listdir", "os.scandir"})


def _text(path: object) -> str | None:
    """把审计事件里的路径统一成 str；fd（int）和 None 不做路径检查。"""
    if isinstance(path, bytes):
        return os.fsdecode(path)
    if isinstance(path, str):
        return path
    if isinstance(path, os.PathLike):
        return os.fspath(path)
    return None


def _real(path: str) -> str:
    """归一化：绝对路径 → 解析符号链接/junction → Windows 不区分大小写。"""
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def _prefix(path: str) -> str:
    """把前缀补成「目录 + 分隔符」，避免 ``c:\\demo`` 误匹配 ``c:\\demo-x``。"""
    return path if path.endswith(os.sep) else path + os.sep


def _under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(_prefix(prefix))


def _install(root_raw: str) -> None:
    """按 PRIVILEGE_ROOT 安装钩子；root_raw 只用于报错信息里的可读路径。"""
    root = _real(root_raw)

    # Python 运行时的根：import 标准库/站点包要读这些目录，属于必要例外
    runtime: list[str] = []
    for attr in ("base_prefix", "prefix", "base_exec_prefix", "exec_prefix"):
        value = getattr(sys, attr, None)
        if value:
            runtime.append(_real(value))
    executable = getattr(sys, "executable", "")
    if executable:
        runtime.append(_real(os.path.dirname(executable)))
    runtime_dirs = tuple(dict.fromkeys(p for p in runtime if p))

    def deny(action: str, target: object, detail: str = "") -> None:
        raise PermissionError(
            f"[folder权限] 已拒绝{action}：{target}{detail}；"
            f"本次只允许在 {root_raw} 内操作"
        )

    def guard(path: str, action: str, *, writing: bool) -> None:
        absolute = _real(path)
        if _under(absolute, root):
            return
        # 读运行时是 import 的硬需求；写运行时同样不允许
        if not writing and any(_under(absolute, d) for d in runtime_dirs):
            return
        deny(action, path, "（路径不在根目录内）")

    def hook(event: str, args: tuple[object, ...]) -> None:
        if event == "open":
            path = _text(args[0]) if args else None
            if path is None or path == "":
                return
            mode = args[1] if len(args) > 1 else None
            flags = args[2] if len(args) > 2 else None
            writing = (
                isinstance(mode, str) and any(ch in mode for ch in "wax+")
            ) or (mode is None and isinstance(flags, int) and bool(flags & _WRITE_FLAGS))
            guard(path, "写入" if writing else "读取", writing=writing)
        elif event == "import":
            module = args[0] if args else None
            if module in _DENY_IMPORTS:
                deny("加载原生扩展", module, "（ctypes/cffi 可以绕过路径检查）")
        elif event in _DENY_SPAWN_EVENTS:
            deny("启动新进程", event, "（新进程不受本钩子约束）")
        elif event in _RENAME_EVENTS:
            if len(args) >= 2:
                guard(_text(args[0]) or "", "重命名", writing=True)
                guard(_text(args[1]) or "", "重命名", writing=True)
        elif event in _MUTATE_EVENTS:
            path = _text(args[0]) if args else None
            if path:
                guard(path, "修改", writing=True)
        elif event in _READ_EVENTS:
            path = _text(args[0]) if args else None
            if path:
                guard(path, "列目录", writing=False)
        elif event == "os.chdir":
            path = _text(args[0]) if args else None
            if path:
                guard(path, "切换目录", writing=True)

    # 钩子一旦装上就无法移除，所以内部只做确定性判断；
    # 参数形状不符合预期时宁可跳过这一个事件，也不要让被测脚本直接崩在钩子里。
    def safe_hook(event: str, args: tuple[object, ...]) -> None:
        try:
            hook(event, args)
        except PermissionError:
            raise
        except (IndexError, TypeError, ValueError):
            return

    sys.addaudithook(safe_hook)


def _main() -> None:
    mode = os.environ.get("PRIVILEGE_MODE", "")
    root = os.environ.get("PRIVILEGE_ROOT", "")
    if mode == "folder" and root:
        _install(root)


_main()
