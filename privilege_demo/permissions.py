"""权限核心：两种模式 + 路径判定 + 命令策略 + 审计记录。

这个模块不依赖 OpenAI Agents SDK，除了可选的审计日志之外没有副作用，
所以 ``test_units.py`` 里的路径、命令用例都直接打它——权限逻辑不需要模型参与。

两种模式：

* ``folder``：所有路径都相对 ``root`` 解析，越界（``..``、绝对路径、符号链接/junction、
  驱动器相对路径……）一律拒绝；命令只允许运行 ``root`` 内的 Python 脚本，
  脚本内部再由 ``guard/sitecustomize.py`` 的审计钩子兜底。
* ``all``：不限制目录，路径按本机普通用户权限正常访问，命令也不做白名单。

判定分两层：本模块负责「调用前」的静态检查，guard 负责「子进程内部」的运行时检查。
两层都过不了，才算真正拒绝。
"""

from __future__ import annotations

import os
import shlex
import shutil
import sys
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Callable, Sequence


class PrivilegeMode(str, Enum):
    """两种权限模式；字符串值同时也是 ``/privilege <值>`` 的参数。"""

    FOLDER = "folder"
    ALL = "all"

    @classmethod
    def parse(cls, raw: str | "PrivilegeMode") -> "PrivilegeMode":
        """把用户输入（含常见别名、大小写、中文）解析成模式。"""
        if isinstance(raw, PrivilegeMode):
            return raw

        text = (raw or "").strip().lower()
        aliases = {
            "folder": cls.FOLDER,
            "dir": cls.FOLDER,
            "1": cls.FOLDER,
            "当前文件夹": cls.FOLDER,
            "仅当前文件夹": cls.FOLDER,
            "all": cls.ALL,
            "2": cls.ALL,
            "所有权限": cls.ALL,
            "全部": cls.ALL,
        }
        if text not in aliases:
            raise ValueError(f"未知权限：{raw!r}（可选 folder / all）")
        return aliases[text]

    @property
    def label(self) -> str:
        return "仅当前文件夹" if self is PrivilegeMode.FOLDER else "所有权限"


class PermissionDenied(Exception):
    """权限判定失败：带上动作、目标、原因，工具层据此回填结构化结果。"""

    def __init__(
        self,
        action: str,
        target: object,
        reason: str,
        *,
        mode: PrivilegeMode,
        root: Path,
    ) -> None:
        self.action = action
        self.target = str(target)
        self.reason = reason
        self.mode = mode
        self.root = root
        super().__init__(f"{mode.value} 权限拒绝 {action}：{self.target}；{reason}")


@dataclass(frozen=True)
class AuditEntry:
    """一条审计记录：切换、拒绝、执行。"""

    at: datetime
    kind: str  # switch / deny / run
    action: str
    target: str
    allowed: bool
    reason: str = ""

    def line(self) -> str:
        tag = self.kind if (self.allowed or self.kind == "deny") else f"{self.kind}/deny"
        target = f" {self.target}" if self.target else ""
        return (
            f"{self.at:%Y-%m-%d %H:%M:%S} [{tag}] "
            f"{self.action}{target}"
            + (f" | {self.reason}" if self.reason else "")
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "at": f"{self.at:%Y-%m-%d %H:%M:%S}",
            "kind": self.kind,
            "action": self.action,
            "target": self.target,
            "allowed": self.allowed,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class CommandPlan:
    """一条已通过策略检查、可以直接交给 ``subprocess`` 的命令。"""

    argv: tuple[str, ...]
    cwd: Path
    env: dict[str, str]
    guarded: bool  # True = 子进程会加载 guard 的审计钩子
    timeout: float
    script: Path | None = None

    @property
    def display(self) -> str:
        return _display(self.argv)


# ============================================================
# 路径归一化的小工具
# ============================================================


def _strip_quotes(text: str) -> str:
    """模型经常把路径包在引号里；只去掉成对的整段引号。"""
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1].strip()
    return text


def _windows_precheck(text: str) -> None:
    """拒绝那些「Windows 会解释、Python 却看不出来」的路径写法。

    * ``\\\\?\\`` / ``\\\\.\\`` 设备路径：绕过 MAX_PATH 与常规解析，直接不许用；
    * ``C:foo``：驱动器相对路径，依赖每个盘各自的当前目录，无法静态判定；
    * UNC（``\\\\server\\share``）：不是本地根目录下的路径，交给后面的包含判定拒绝。
    """
    if text.startswith("\\\\?\\") or text.startswith("\\\\.\\"):
        raise ValueError(r"不支持 \\?\ 或 \\.\ 设备路径")
    if text.startswith("\\\\"):
        return
    drive, rest = os.path.splitdrive(text)
    if not drive:
        return
    if not rest:
        raise ValueError(f"只给了驱动器 {drive!r}，无法判定目录")
    if not rest.startswith(("\\", "/")):
        raise ValueError(f"驱动器相对路径 {text!r} 无法静态判定，请写完整路径")


def _strip_windows_tail(text: str) -> str:
    """折叠 Windows 会忽略的结尾点和空格：``a.`` 与 ``a`` 指向同一个文件。"""
    drive, rest = os.path.splitdrive(text.replace("/", "\\"))
    parts = rest.split("\\")
    cleaned = [
        part if part in ("", ".", "..") else part.rstrip(" .")
        for part in parts
    ]
    return drive + "\\".join(cleaned)


def _real_key(path: str | Path) -> str:
    """比较用的键：绝对 → 解析符号链接/junction → Windows 大小写不敏感。"""
    return os.path.normcase(os.path.realpath(os.path.abspath(str(path))))


def _under(path_key: str, prefix_key: str) -> bool:
    """``path_key`` 是否等于或位于 ``prefix_key`` 之内（按路径分隔符切，不是字符串前缀）。"""
    if path_key == prefix_key:
        return True
    prefix = prefix_key if prefix_key.endswith(os.sep) else prefix_key + os.sep
    return path_key.startswith(prefix)


def _display(argv: Sequence[str]) -> str:
    """给日志/工具结果看的命令展示形式（Windows 的引号规则不同，只求可读）。"""
    parts = []
    for token in argv:
        parts.append(f'"{token}"' if (" " in token or "\t" in token) else token)
    return " ".join(parts)


# ============================================================
# 策略本体
# ============================================================


class PrivilegePolicy:
    """一次 agent loop 的权限状态；``mode`` 可以在两轮之间被用户切换。"""

    #: folder 模式下唯一允许运行的程序（会替换成当前解释器）
    PYTHON_NAMES = frozenset({"python", "python.exe", "python3", "python3.exe", "py", "py.exe"})

    #: folder 模式下允许出现在脚本前的解释器开关（无副作用）
    SAFE_PYTHON_FLAGS = frozenset({"-u", "-B"})

    #: 会关掉 sitecustomize / PYTHONPATH 的开关——放行等于关掉权限钩子
    UNSAFE_PYTHON_FLAGS = {
        "-c": "内联代码没有可审计的脚本文件",
        "-m": "模块入口不属于根目录内的脚本",
        "-S": "会跳过 sitecustomize，权限钩子失效",
        "-E": "会忽略 PYTHONPATH，权限钩子失效",
        "-I": "会忽略 PYTHONPATH，权限钩子失效",
        "-P": "会改变 sys.path 注入，权限钩子失效",
        "-": "从标准输入读脚本，无法审计",
    }

    SHELL_CHARS = frozenset("|&;<>()`$")

    def __init__(
        self,
        root: str | os.PathLike[str],
        mode: PrivilegeMode | str = PrivilegeMode.FOLDER,
        *,
        guard_dir: str | os.PathLike[str] | None = None,
        log_path: str | os.PathLike[str] | None = None,
        deny_sink: Callable[[AuditEntry], None] | None = None,
        max_events: int = 200,
    ) -> None:
        self.root = Path(os.path.abspath(os.path.expanduser(str(root))))
        self._mode = PrivilegeMode.parse(mode)
        self.guard_dir = Path(guard_dir).resolve() if guard_dir else None
        self.log_path = Path(log_path) if log_path else None
        self.deny_sink = deny_sink
        self._events: deque[AuditEntry] = deque(maxlen=max_events)
        self._root_key = _real_key(self.root)

    # --------------------------------------------------------
    # 状态
    # --------------------------------------------------------

    @property
    def mode(self) -> PrivilegeMode:
        return self._mode

    @property
    def is_folder_mode(self) -> bool:
        return self._mode is PrivilegeMode.FOLDER

    def switch(self, mode: PrivilegeMode | str) -> tuple[PrivilegeMode, PrivilegeMode]:
        """切换模式，返回（旧模式，新模式）；同一模式重复设置是幂等的。"""
        new_mode = PrivilegeMode.parse(mode)
        old_mode = self._mode
        if new_mode is old_mode:
            self.record("switch", new_mode.value, allowed=True, reason="已是该权限，无变化")
            return old_mode, new_mode

        self._mode = new_mode
        self.record("switch", f"{old_mode.value} -> {new_mode.value}", allowed=True, reason="用户切换")
        return old_mode, new_mode

    def describe(self) -> dict[str, object]:
        """给工具/终端看的当前策略快照。"""
        if self.is_folder_mode:
            command_rule = "只允许运行根目录内的 Python 脚本；脚本内部由审计钩子限制读写"
        else:
            command_rule = "不限制目录，可运行任意命令（普通用户权限）"

        return {
            "mode": self._mode.value,
            "label": self._mode.label,
            "root": str(self.root),
            "command_rule": command_rule,
            "guard_active": self._guard_available(),
            "switch_hint": "用户在终端输入 /privilege folder 或 /privilege all 切换",
        }

    @property
    def guard_available(self) -> bool:
        """folder 模式需要的审计钩子是否存在（缺失时应拒绝运行命令）。"""
        return self._guard_available()

    def summary(self) -> str:
        return f"{self._mode.value}（{self._mode.label}） | 根目录 {self.root}"

    # --------------------------------------------------------
    # 审计
    # --------------------------------------------------------

    def record(
        self,
        kind: str,
        action: str,
        target: object = "",
        *,
        allowed: bool = True,
        reason: str = "",
    ) -> AuditEntry:
        entry = AuditEntry(
            at=datetime.now(),
            kind=kind,
            action=action,
            target=str(target),
            allowed=allowed,
            reason=reason,
        )
        self._events.append(entry)
        self._write_log(entry)
        return entry

    def _write_log(self, entry: AuditEntry) -> None:
        if self.log_path is None:
            return
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as handle:
                handle.write(entry.line() + "\n")
        except OSError:
            # 审计日志失败不能影响主流程：拒绝/切换本身已经生效
            return

    def recent(self, limit: int = 5, *, kind: str | None = None) -> list[AuditEntry]:
        """最近的审计记录，新的在前。"""
        entries = [entry for entry in self._events if kind is None or entry.kind == kind]
        return entries[::-1][: max(0, limit)]

    # --------------------------------------------------------
    # 路径判定
    # --------------------------------------------------------

    def resolve(self, raw: str | os.PathLike[str]) -> Path:
        """把模型/用户给的路径规范成绝对路径；相对路径一律以根目录为基准。

        注意：相对路径**不**以进程 cwd 为基准——否则 agent 换个工作目录就能改变语义。
        """
        if isinstance(raw, os.PathLike):
            raw = os.fspath(raw)
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("路径不能为空")

        text = _strip_quotes(raw)
        if "\x00" in text:
            raise ValueError("路径包含非法字符 NUL")
        if os.name == "nt":
            _windows_precheck(text)
            text = _strip_windows_tail(text)

        expanded = Path(os.path.expanduser(text))
        if not expanded.is_absolute():
            expanded = self.root / expanded
        return Path(os.path.abspath(os.path.normpath(str(expanded))))

    def is_within(self, raw: str | os.PathLike[str]) -> bool:
        """路径（解析符号链接后）是否在根目录内。"""
        return _under(_real_key(self.resolve(raw)), self._root_key)

    def check(self, raw: str | os.PathLike[str], action: str = "access") -> Path:
        """检查并返回绝对路径；folder 模式下越界直接抛 ``PermissionDenied``。"""
        path = self.resolve(raw)

        if self.is_folder_mode and not _under(_real_key(path), self._root_key):
            reason = f"只允许在 {self.root} 内操作"
            entry = self.record("deny", action, path, allowed=False, reason=reason)
            if self.deny_sink is not None:
                self.deny_sink(entry)
            raise PermissionDenied(
                action,
                path,
                reason,
                mode=self._mode,
                root=self.root,
            )
        return path

    # --------------------------------------------------------
    # 命令策略
    # --------------------------------------------------------

    def build_command(
        self,
        program: str,
        args: Sequence[str] | None = None,
        *,
        timeout_seconds: float = 60.0,
    ) -> CommandPlan:
        """把「程序 + 参数」变成可直接执行的计划；不合法就直接抛异常。

        ``program`` 允许把整条命令塞进来（``"python workspace/a.py --n 3"``），
        会按空白拆成 argv——但不经过 shell，``|``、``>`` 只是普通字符，因此直接拒绝。
        """
        tokens = self._split_command(program)
        tokens.extend(str(item) for item in (args or []))
        if not tokens:
            raise ValueError("命令不能为空")

        timeout = max(1.0, min(float(timeout_seconds or 60), 300.0))
        if self.is_folder_mode:
            return self._build_folder_command(tokens, timeout)
        return self._build_all_command(tokens, timeout)

    @staticmethod
    def _split_command(program: str) -> list[str]:
        text = str(program or "").strip()
        if not text:
            return []
        if not any(ch.isspace() for ch in text):
            return [text]
        # posix=False 保留引号，再手动剥掉，保证带空格的路径仍是一个参数
        parts = shlex.split(text, posix=os.name != "nt")
        return [part[1:-1] if len(part) >= 2 and part[0] == part[-1] and part[0] in "\"'" else part for part in parts]

    def _build_folder_command(self, tokens: list[str], timeout: float) -> CommandPlan:
        program, rest = tokens[0], tokens[1:]
        program_name = Path(program.strip().strip("\"'")).name.lower()

        if program_name not in self.PYTHON_NAMES:
            raise PermissionDenied(
                "run",
                " ".join(tokens),
                "folder 权限下只允许运行根目录内的 Python 脚本；"
                "需要其它程序请让用户输入 /privilege all",
                mode=self._mode,
                root=self.root,
            )

        index = 0
        while index < len(rest) and rest[index].startswith("-"):
            flag = rest[index]
            if flag in self.UNSAFE_PYTHON_FLAGS:
                raise PermissionDenied(
                    "run",
                    " ".join(tokens),
                    f"folder 权限不接受解释器参数 {flag}（{self.UNSAFE_PYTHON_FLAGS[flag]}）",
                    mode=self._mode,
                    root=self.root,
                )
            if flag not in self.SAFE_PYTHON_FLAGS:
                raise ValueError(
                    f"folder 权限下的 Python 只接受 {sorted(self.SAFE_PYTHON_FLAGS)} 这类开关；"
                    f"收到 {flag!r}"
                )
            index += 1

        if index >= len(rest):
            raise ValueError(
                "folder 权限下必须给出根目录内的 .py 脚本，"
                "例如 program='python'、args=['workspace/hello.py']"
            )

        script_token = rest[index]
        if script_token == "-":
            raise PermissionDenied(
                "run", " ".join(tokens), "不接受从标准输入读脚本", mode=self._mode, root=self.root
            )
        script = self.check(script_token, "run")
        if script.suffix.lower() != ".py":
            raise ValueError(f"folder 权限只允许运行 .py 脚本：{script}")
        if not script.is_file():
            raise ValueError(f"脚本不存在：{script}")

        # 只检查「程序 + 解释器开关」：脚本参数可能合法地包含 | & $ 等字符（正则、文件名），
        # argv 本来就是逐个元素传给 CreateProcess/execve 的，没有 shell 参与。
        for token in [program, *rest[:index]]:
            if any(ch in self.SHELL_CHARS for ch in token):
                raise ValueError(
                    "命令不经过 shell，不接受管道/重定向/命令拼接；需要复杂逻辑请写 Python 脚本"
                )

        if not self._guard_available():
            raise PermissionDenied(
                "run",
                " ".join(tokens),
                "folder 权限缺少 guard/sitecustomize.py，无法保证脚本不越界，拒绝执行",
                mode=self._mode,
                root=self.root,
            )

        env = self._clean_env()
        env["PYTHONPATH"] = os.pathsep.join(
            [str(self.guard_dir), *self._extra_pythonpath(env.get("PYTHONPATH", ""))]
        )
        env["PRIVILEGE_MODE"] = "folder"
        env["PRIVILEGE_ROOT"] = str(self.root)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"

        argv = (sys.executable, *rest[:index], str(script), *rest[index + 1 :])
        return CommandPlan(
            argv=argv,
            cwd=self.root,
            env=env,
            guarded=True,
            timeout=timeout,
            script=script,
        )

    def _build_all_command(self, tokens: list[str], timeout: float) -> CommandPlan:
        program, rest = tokens[0], tokens[1:]
        looks_like_path = os.sep in program or (os.altsep is not None and os.altsep in program)

        if looks_like_path:
            candidate = Path(os.path.expanduser(program))
            if not candidate.is_absolute():
                candidate = self.root / candidate
            candidate = Path(os.path.abspath(str(candidate)))
            if not candidate.is_file():
                raise ValueError(f"找不到可执行文件：{candidate}")
            executable = str(candidate)
        else:
            found = shutil.which(program)
            if not found:
                raise ValueError(f"找不到命令：{program}")
            executable = found

        env = self._clean_env()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"

        return CommandPlan(
            argv=(executable, *rest),
            cwd=self.root,
            env=env,
            guarded=False,
            timeout=timeout,
        )

    # --------------------------------------------------------
    # 内部工具
    # --------------------------------------------------------

    def _guard_available(self) -> bool:
        return self.guard_dir is not None and (self.guard_dir / "sitecustomize.py").is_file()

    def _extra_pythonpath(self, existing: str) -> list[str]:
        """保留用户自己的 PYTHONPATH，但去掉 guard 目录与空项（避免重复）。"""
        guard = str(self.guard_dir) if self.guard_dir else None
        items = [item for item in existing.split(os.pathsep) if item]
        return [item for item in items if guard is None or _real_key(item) != _real_key(guard)]

    @staticmethod
    def _clean_env() -> dict[str, str]:
        """子进程环境：去掉上一层的权限注入，避免 all 模式被残留的钩子误伤。"""
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.upper().startswith("PRIVILEGE_")
        }
        env.setdefault("PYTHONIOENCODING", "utf-8")
        return env
