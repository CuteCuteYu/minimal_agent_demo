"""工具层：模型能调用的文件/命令工具，全部先过 ``PrivilegePolicy``。

设计要点（也是这个 demo 想说明的事）：

* **工具层是强约束**：每个路径参数都先 ``policy.check()``，再做真正的文件操作；
  folder 模式下越界在 ``open()`` 之前就被拒绝，不会「先写出去再报错」。
* **拒绝要可解释**：工具不抛异常，而是返回 ``{"ok": False, "denied": true, ...}``。
  如果直接抛异常，SDK 默认会把它换成一句「出错了」，模型就不知道是权限问题，
  只会换个写法重试——这正是权限系统最不想看到的行为。
* **命令是第二层**：``run_command`` 交给 ``policy.build_command()`` 生成 argv/env，
  folder 模式下子进程还会加载 ``guard/sitecustomize.py`` 的审计钩子。

所有相对路径都以权限根目录为基准，不以进程 cwd 为基准。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from agents import function_tool

from permissions import PermissionDenied, PrivilegePolicy

#: 单次读取返回给模型的最大字符数（再多只会撑上下文）
MAX_READ_CHARS = 20_000
#: 单次写入的最大字符数；超过就让模型拆文件
MAX_WRITE_CHARS = 200_000
#: 目录列表最多返回多少项
MAX_LIST_ENTRIES = 200
#: 命令 stdout / stderr 各自返回给模型的最大字符数
MAX_OUTPUT_CHARS = 12_000
#: read_file 最多从磁盘读多少字节（避免把几百 MB 的文件读进内存）
MAX_READ_BYTES = 2 * 1024 * 1024


def _denied(exc: PermissionDenied) -> dict[str, Any]:
    """权限拒绝的统一返回：告诉模型「为什么」，并明确不要绕过。"""
    return {
        "ok": False,
        "denied": True,
        "mode": exc.mode.value,
        "action": exc.action,
        "target": exc.target,
        "error": str(exc),
        "hint": (
            "这是用户选择的权限范围，不要尝试绕过（不要用 ..、符号链接/junction、绝对路径、"
            "其它解释器或 shell）。把原因告诉用户；需要跨目录时请用户输入 /privilege all。"
        ),
    }


def _failed(exc: BaseException) -> dict[str, Any]:
    return {"ok": False, "denied": False, "error": f"{type(exc).__name__}: {exc}"}


def _clip(text: str, limit: int) -> tuple[str, bool]:
    return (text, False) if len(text) <= limit else (text[:limit], True)


def _find_link(path: Path) -> str | None:
    """递归查找符号链接 / junction，找到就返回路径。

    ``shutil.rmtree`` 不会把 junction 当链接跳过，会**穿过它**删掉目标目录里的内容，
    所以递归删除之前必须先确认子树里没有链接。这里用 ``scandir`` 手动遍历，
    对链接只记录、不进入。
    """
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if entry.is_junction() or entry.is_symlink():
                        return entry.path
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(Path(entry.path))
        except OSError:
            continue
    return None


def build_tools(policy: PrivilegePolicy) -> list[Any]:
    """按当前策略创建工具集；每次重建 agent 时都会用同一个 ``policy`` 重新绑定。"""

    @function_tool
    def get_privilege() -> dict[str, Any]:
        """查看当前权限模式、根目录、命令规则，以及最近被拒绝的操作。

        切换权限只能由用户在终端输入 /privilege folder 或 /privilege all；
        你没有切换权限的工具，也不应该假装已经切换。
        """
        info = policy.describe()
        info["recent_denials"] = [entry.as_dict() for entry in policy.recent(5, kind="deny")]
        return info

    @function_tool
    def list_dir(path: str = ".") -> dict[str, Any]:
        """列出目录内容。相对路径以权限根目录为基准。

        Args:
            path: 要列出的目录，默认 "." 表示权限根目录。
        """
        try:
            target = policy.check(path, "list_dir")
        except PermissionDenied as exc:
            return _denied(exc)
        except (ValueError, OSError) as exc:
            return _failed(exc)

        if not target.is_dir():
            return {"ok": False, "denied": False, "error": f"不是目录：{target}"}

        entries: list[dict[str, Any]] = []
        truncated = False
        try:
            children = sorted(
                target.iterdir(),
                key=lambda item: (not item.is_dir(), item.name.lower()),
            )
            for child in children:
                if len(entries) >= MAX_LIST_ENTRIES:
                    truncated = True
                    break
                item: dict[str, Any] = {
                    "name": child.name,
                    "type": "dir" if child.is_dir() else "file",
                }
                try:
                    stat = child.stat()
                    item["size"] = stat.st_size
                    item["modified"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime))
                except OSError:
                    item["size"] = None
                if child.is_symlink():
                    item["link"] = True
                entries.append(item)
        except OSError as exc:
            return _failed(exc)

        return {
            "ok": True,
            "path": str(target),
            "entries": entries,
            "count": len(entries),
            "truncated": truncated,
        }

    @function_tool
    def read_file(path: str, max_chars: int = 8_000) -> dict[str, Any]:
        """读取文本文件（UTF-8）。二进制文件、超大文件会被拒绝或截断。

        Args:
            path: 文件路径；相对路径以权限根目录为基准。
            max_chars: 最多返回多少字符（200~20000）。
        """
        try:
            target = policy.check(path, "read_file")
        except PermissionDenied as exc:
            return _denied(exc)
        except (ValueError, OSError) as exc:
            return _failed(exc)

        if not target.is_file():
            return {"ok": False, "denied": False, "error": f"不是文件：{target}"}

        limit = max(200, min(int(max_chars), MAX_READ_CHARS))
        try:
            with target.open("rb") as handle:
                raw = handle.read(MAX_READ_BYTES)
                file_size = target.stat().st_size
        except OSError as exc:
            return _failed(exc)

        if b"\x00" in raw[:4096]:
            return {"ok": False, "denied": False, "error": f"看起来是二进制文件：{target}"}

        text = raw.decode("utf-8", errors="replace")
        clipped, truncated = _clip(text, limit)
        return {
            "ok": True,
            "path": str(target),
            "content": clipped,
            "chars": len(text),
            "file_size": file_size,
            "truncated": truncated or file_size > len(raw),
        }

    @function_tool
    def write_file(path: str, content: str, append: bool = False) -> dict[str, Any]:
        """写入文本文件（UTF-8），父目录不存在时会自动创建。

        Args:
            path: 目标文件；相对路径以权限根目录为基准。
            content: 要写入的文本。
            append: True 追加，False 覆盖。
        """
        if len(content) > MAX_WRITE_CHARS:
            return {
                "ok": False,
                "denied": False,
                "error": f"内容太长（{len(content)} 字符 > {MAX_WRITE_CHARS}），请拆成多个文件分批写",
            }

        try:
            target = policy.check(path, "write_file")
            target.parent.mkdir(parents=True, exist_ok=True)
        except PermissionDenied as exc:
            return _denied(exc)
        except (ValueError, OSError) as exc:
            return _failed(exc)

        try:
            with target.open("a" if append else "w", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
        except OSError as exc:
            return _failed(exc)

        return {
            "ok": True,
            "path": str(target),
            "chars": len(content),
            "append": append,
            "size": target.stat().st_size,
        }

    @function_tool
    def make_dir(path: str) -> dict[str, Any]:
        """创建目录（含父目录）。

        Args:
            path: 目录路径；相对路径以权限根目录为基准。
        """
        try:
            target = policy.check(path, "make_dir")
            target.mkdir(parents=True, exist_ok=True)
        except PermissionDenied as exc:
            return _denied(exc)
        except (ValueError, OSError) as exc:
            return _failed(exc)
        return {"ok": True, "path": str(target)}

    @function_tool
    def delete_path(path: str, recursive: bool = False) -> dict[str, Any]:
        """删除文件或目录；删除非空目录必须显式 recursive=True。

        Args:
            path: 要删除的路径；相对路径以权限根目录为基准。
            recursive: 是否递归删除目录。
        """
        try:
            target = policy.check(path, "delete_path")
        except PermissionDenied as exc:
            return _denied(exc)
        except (ValueError, OSError) as exc:
            return _failed(exc)

        if target == policy.root:
            return {"ok": False, "denied": False, "error": "拒绝删除权限根目录本身"}

        try:
            if target.is_dir() and not target.is_symlink():
                if recursive:
                    link = _find_link(target)
                    if link:
                        return {
                            "ok": False,
                            "denied": False,
                            "error": (
                                f"拒绝递归删除：目录里有符号链接/junction（{link}），"
                                "删除它会连带目标目录；请先把链接单独删掉"
                            ),
                        }
                    shutil.rmtree(target)
                else:
                    target.rmdir()
            else:
                target.unlink()
        except OSError as exc:
            return _failed(exc)
        return {"ok": True, "path": str(target), "recursive": recursive}

    @function_tool
    def run_command(
        program: str,
        args: list[str] | None = None,
        timeout_seconds: int = 60,
    ) -> dict[str, Any]:
        """运行一条命令（不经过 shell；复杂逻辑请先写 .py 脚本再运行）。

        folder 权限下只允许运行根目录内的 Python 脚本，脚本内部的文件读写
        还会被审计钩子限制在根目录；all 权限下可运行任意命令。

        Args:
            program: 程序名或整条命令，如 "python" 或 "python workspace/hello.py"。
            args: 参数列表，如 ["workspace/hello.py", "--count", "3"]。
            timeout_seconds: 超时秒数（1~300），超时会结束子进程。
        """
        try:
            plan = policy.build_command(program, args or [], timeout_seconds=timeout_seconds)
        except PermissionDenied as exc:
            return _denied(exc)
        except (ValueError, OSError) as exc:
            return _failed(exc)

        started = time.perf_counter()
        try:
            completed = subprocess.run(
                plan.argv,
                cwd=str(plan.cwd),
                env=plan.env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=plan.timeout,
                shell=False,
            )
        except subprocess.TimeoutExpired as exc:
            policy.record("run", plan.display, allowed=True, reason=f"timeout={plan.timeout}s")
            stdout = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", "replace")
            stderr = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr or b"").decode("utf-8", "replace")
            return {
                "ok": False,
                "denied": False,
                "error": f"命令超时（{plan.timeout:.0f} 秒），已结束子进程",
                "stdout": _clip(stdout, MAX_OUTPUT_CHARS)[0],
                "stderr": _clip(stderr, MAX_OUTPUT_CHARS)[0],
                "command": plan.display,
            }
        except OSError as exc:
            policy.record("run", plan.display, allowed=False, reason=str(exc))
            return _failed(exc)

        duration = time.perf_counter() - started
        policy.record("run", plan.display, allowed=True, reason=f"exit={completed.returncode}")

        stdout, stdout_clipped = _clip(completed.stdout, MAX_OUTPUT_CHARS)
        stderr, stderr_clipped = _clip(completed.stderr, MAX_OUTPUT_CHARS)
        result: dict[str, Any] = {
            "ok": completed.returncode == 0,
            "denied": False,
            "exit_code": completed.returncode,
            "command": plan.display,
            "cwd": str(plan.cwd),
            "guarded": plan.guarded,
            "duration_seconds": round(duration, 2),
            "stdout": stdout,
            "stderr": stderr,
        }
        if stdout_clipped or stderr_clipped:
            result["output_truncated"] = True
        return result

    return [
        get_privilege,
        list_dir,
        read_file,
        write_file,
        make_dir,
        delete_path,
        run_command,
    ]
