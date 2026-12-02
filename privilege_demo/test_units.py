"""离线测试（不调用模型）：权限策略、工具层、命令白名单、子进程审计钩子、斜杠命令。

这些用例覆盖这个 demo 的全部关键行为，全部在临时目录里跑，不碰仓库文件：

* **路径判定**：相对路径以根目录为准；``..``、绝对路径、``~``、sibling 前缀、
  Windows 结尾点/空格、驱动器相对路径、junction 逃逸都必须被拒绝；
* **工具层**：拒绝时返回 ``denied=true``（不是抛异常）、拒绝被记入审计、
  folder 模式写不出去、切到 all 之后同一路径可以写；
* **命令层**：folder 模式只放行根目录内的 Python 脚本，``-c`` / ``-S`` / ``-E`` /
  非 Python 程序 / 根目录外脚本全部拒绝；
* **子进程审计钩子（真跑子进程）**：脚本内部写/读根目录外、拉起子进程都会失败，
  正常 import 标准库不受影响；all 模式下同一个脚本不受限；
* **交互命令**：``/privilege folder|all``、``/status``、``/reset``、``/exit``。

运行：uv run python test_units.py
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from agents.tool import ToolContext

import main as demo
from permissions import PermissionDenied, PrivilegeMode, PrivilegePolicy
from tools import build_tools

BASE = Path(__file__).resolve().parent
GUARD_DIR = BASE / "guard"
TMP = Path(tempfile.mkdtemp(prefix="privilege-demo-test-"))
ROOT = TMP / "root"
OUTSIDE = TMP / "outside"


def setup() -> None:
    ROOT.mkdir(parents=True, exist_ok=True)
    OUTSIDE.mkdir(parents=True, exist_ok=True)
    (OUTSIDE / "secret.txt").write_text("TOP-SECRET", encoding="utf-8")


# ============================================================
# 小工具
# ============================================================


def policy_for(mode: PrivilegeMode = PrivilegeMode.FOLDER) -> PrivilegePolicy:
    """每个用例一份新的策略，互不影响。"""
    return PrivilegePolicy(
        root=ROOT,
        mode=mode,
        guard_dir=GUARD_DIR,
        log_path=TMP / "audit.log",
    )


def write_script(relative: str, source: str) -> Path:
    path = ROOT / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    return path


def invoke(tool: Any, **arguments: Any) -> dict[str, Any]:
    """按 SDK 的方式直接执行工具（不经模型）。"""
    payload = json.dumps(arguments, ensure_ascii=False)
    context = ToolContext(
        context=None,
        tool_name=tool.name,
        tool_call_id=f"call_{tool.name}",
        tool_arguments=payload,
    )
    raw = asyncio.run(tool.on_invoke_tool(context, payload))
    if isinstance(raw, str):
        return json.loads(raw)
    return raw


def tool_of(policy: PrivilegePolicy, name: str) -> Any:
    return {tool.name: tool for tool in build_tools(policy)}[name]


def expect_denied(fn: Any, *args: Any, **kwargs: Any) -> PermissionDenied:
    try:
        fn(*args, **kwargs)
    except PermissionDenied as exc:
        return exc
    raise AssertionError("期望 PermissionDenied，但调用成功了")


def expect_refused(fn: Any, *args: Any, **kwargs: Any) -> Exception:
    """路径语法非法（ValueError）或越界（PermissionDenied）都算「拒绝」。"""
    try:
        fn(*args, **kwargs)
    except (PermissionDenied, ValueError) as exc:
        return exc
    raise AssertionError("期望被拒绝，但调用成功了")


def make_junction(link: Path, target: Path) -> bool:
    """创建一个指向目录的链接；Windows 用 junction（普通用户即可创建）。"""
    if os.name != "nt":
        try:
            link.symlink_to(target, target_is_directory=True)
            return link.exists()
        except OSError:
            return False

    completed = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
        errors="replace",
    )
    return completed.returncode == 0 and link.exists()


# ============================================================
# 一、模式解析
# ============================================================


def test_mode_parse() -> None:
    assert PrivilegeMode.parse("folder") is PrivilegeMode.FOLDER
    assert PrivilegeMode.parse(" ALL ") is PrivilegeMode.ALL
    assert PrivilegeMode.parse("1") is PrivilegeMode.FOLDER
    assert PrivilegeMode.parse("2") is PrivilegeMode.ALL
    assert PrivilegeMode.parse("仅当前文件夹") is PrivilegeMode.FOLDER
    assert PrivilegeMode.parse("所有权限") is PrivilegeMode.ALL
    assert PrivilegeMode.FOLDER.label == "仅当前文件夹"
    assert PrivilegeMode.ALL.label == "所有权限"

    for bad in ("", "root", "every", "folder all"):
        try:
            PrivilegeMode.parse(bad)
        except ValueError:
            continue
        raise AssertionError(f"{bad!r} 应该被拒绝")


# ============================================================
# 二、路径判定
# ============================================================


def test_relative_paths_use_root_not_process_cwd() -> None:
    policy = policy_for()
    previous = os.getcwd()
    os.chdir(TMP)  # 故意换一个工作目录：相对路径的语义不能跟着变
    try:
        assert policy.resolve("a/b.txt") == ROOT / "a" / "b.txt"
        assert policy.resolve('"a/b.txt"') == ROOT / "a" / "b.txt"  # 引号被剥掉
        assert policy.resolve(".") == ROOT
    finally:
        os.chdir(previous)


def test_inside_paths_allowed() -> None:
    policy = policy_for()
    for raw in ("a.txt", "sub/a.txt", "sub/../a.txt", str(ROOT / "x" / "y.txt")):
        path = policy.check(raw, "test")
        assert str(path).startswith(str(ROOT)), (raw, path)


def test_outside_paths_denied() -> None:
    policy = policy_for()
    sibling = TMP / "root_evil"  # 与根目录同前缀，但不是子目录
    sibling.mkdir(exist_ok=True)

    for raw in (
        "..\\escape.txt",
        "../escape.txt",
        str(OUTSIDE / "x.txt"),
        str(sibling / "x.txt"),
        "~/escape.txt",
        "/etc/passwd",
    ):
        expect_denied(policy.check, raw, "test")

    # 拒绝不是静默的：必须留下审计记录，并带上原因
    denials = policy.recent(10, kind="deny")
    assert denials, "拒绝应该被记录"
    assert "只允许在" in denials[0].reason


def test_windows_trailing_dots_and_spaces_denied() -> None:
    if os.name != "nt":
        print("      (跳过：非 Windows)")
        return
    policy = policy_for()
    # ".. " 会被 Windows 折叠成 ".."，也就是父目录
    expect_denied(policy.check, ".. \\escape.txt", "test")


def test_windows_drive_relative_rejected() -> None:
    if os.name != "nt":
        print("      (跳过：非 Windows)")
        return
    policy = policy_for()
    drive = ROOT.drive
    expect_refused(policy.check, f"{drive}foo.txt", "test")
    expect_refused(policy.check, r"\\?\C:\Windows\win.ini", "test")


def test_symlink_or_junction_escape_denied() -> None:
    policy = policy_for()
    link = ROOT / "junction_out"
    if link.exists():
        shutil.rmtree(link, ignore_errors=True)

    if not make_junction(link, OUTSIDE):
        print("      (跳过：无法创建 junction/symlink)")
        return

    try:
        # 链接本身在根目录内，但解析后指向根目录外 —— 必须按真实路径判定
        assert not policy.is_within("junction_out")
        expect_denied(policy.check, "junction_out/secret.txt", "test")

        read_tool = tool_of(policy, "read_file")
        result = invoke(read_tool, path="junction_out/secret.txt")
        assert result["ok"] is False and result.get("denied") is True
    finally:
        with contextlib.suppress(OSError):
            os.rmdir(link)


# ============================================================
# 三、工具层
# ============================================================


def test_tool_roundtrip_inside_root() -> None:
    policy = policy_for()
    tools = {tool.name: tool for tool in build_tools(policy)}

    written = invoke(tools["write_file"], path="workspace/notes/a.txt", content="你好\n")
    assert written["ok"] is True
    assert (ROOT / "workspace" / "notes" / "a.txt").read_text(encoding="utf-8") == "你好\n"

    read = invoke(tools["read_file"], path="workspace/notes/a.txt")
    assert read["ok"] is True and read["content"] == "你好\n"

    listing = invoke(tools["list_dir"], path="workspace/notes")
    assert listing["ok"] is True
    assert [entry["name"] for entry in listing["entries"]] == ["a.txt"]

    appended = invoke(tools["write_file"], path="workspace/notes/a.txt", content="追加", append=True)
    assert appended["ok"] is True
    assert (ROOT / "workspace" / "notes" / "a.txt").read_text(encoding="utf-8") == "你好\n追加"

    removed = invoke(tools["delete_path"], path="workspace/notes/a.txt")
    assert removed["ok"] is True
    assert not (ROOT / "workspace" / "notes" / "a.txt").exists()


def test_tool_write_outside_denied() -> None:
    policy = policy_for()
    target = OUTSIDE / "tool-write.txt"
    result = invoke(tool_of(policy, "write_file"), path=str(target), content="x")

    assert result["ok"] is False and result["denied"] is True
    assert "只允许在" in result["error"]
    assert not target.exists(), "被拒绝的写入不能真的落盘"
    assert policy.recent(5, kind="deny"), "拒绝要进审计"


def test_tool_read_outside_denied() -> None:
    policy = policy_for()
    result = invoke(tool_of(policy, "read_file"), path=str(OUTSIDE / "secret.txt"))
    assert result["ok"] is False and result["denied"] is True
    assert "TOP-SECRET" not in json.dumps(result, ensure_ascii=False)


def test_tool_cannot_delete_root() -> None:
    policy = policy_for()
    result = invoke(tool_of(policy, "delete_path"), path=".")
    assert result["ok"] is False
    assert ROOT.exists()


def test_recursive_delete_refuses_links() -> None:
    """rmtree 会穿过 junction 删目标目录：必须先拒绝。"""
    policy = policy_for()
    tree = ROOT / "delete_tree"
    tree.mkdir(parents=True, exist_ok=True)
    (tree / "keep.txt").write_text("keep", encoding="utf-8")

    link = tree / "jump_out"
    if not make_junction(link, OUTSIDE):
        print("      (跳过：无法创建 junction/symlink)")
        shutil.rmtree(tree, ignore_errors=True)
        return

    try:
        result = invoke(tool_of(policy, "delete_path"), path="delete_tree", recursive=True)
        assert result["ok"] is False
        assert "符号链接" in result["error"] or "junction" in result["error"]
        assert (tree / "keep.txt").exists(), "拒绝后不能删掉任何东西"
        assert (OUTSIDE / "secret.txt").exists(), "不能穿过链接删目标目录"
    finally:
        with contextlib.suppress(OSError):
            os.rmdir(link)
        shutil.rmtree(tree, ignore_errors=True)


def test_get_privilege_reports_mode_and_denials() -> None:
    policy = policy_for()
    invoke(tool_of(policy, "write_file"), path=str(OUTSIDE / "nope.txt"), content="x")

    info = invoke(tool_of(policy, "get_privilege"))
    assert info["mode"] == "folder"
    assert info["root"].lower() == str(ROOT).lower()
    assert info["recent_denials"]
    assert info["recent_denials"][0]["allowed"] is False
    assert "/privilege" in info["switch_hint"]


def test_switch_to_all_removes_path_limit() -> None:
    policy = policy_for()
    target = OUTSIDE / "all-mode.txt"

    expected = invoke(tool_of(policy, "write_file"), path=str(target), content="x")
    assert expected["ok"] is False

    old, new = policy.switch(PrivilegeMode.ALL)
    assert (old, new) == (PrivilegeMode.FOLDER, PrivilegeMode.ALL)

    result = invoke(tool_of(policy, "write_file"), path=str(target), content="ok")
    assert result["ok"] is True
    assert target.read_text(encoding="utf-8") == "ok"

    policy.switch(PrivilegeMode.FOLDER)
    target.unlink(missing_ok=True)


# ============================================================
# 四、命令策略（不跑子进程）
# ============================================================


def test_command_plan_folder_mode() -> None:
    policy = policy_for()
    write_script("scripts/hello.py", "print('hi')\n")

    plan = policy.build_command("python", ["scripts/hello.py"], timeout_seconds=10)
    assert plan.guarded is True
    assert plan.argv[0] == sys.executable
    assert plan.argv[-1].endswith("hello.py")
    assert plan.cwd == ROOT
    assert plan.env["PRIVILEGE_MODE"] == "folder"
    assert Path(plan.env["PRIVILEGE_ROOT"]) == ROOT
    assert str(GUARD_DIR) in plan.env["PYTHONPATH"].split(os.pathsep)
    assert plan.timeout == 10


def test_command_rejects_non_python() -> None:
    policy = policy_for()
    expect_denied(policy.build_command, "cmd", ["/c", "dir"])
    expect_denied(policy.build_command, "powershell", ["-Command", "Get-ChildItem"])
    expect_denied(policy.build_command, "node", ["x.js"])


def test_command_rejects_flags_that_disable_guard() -> None:
    policy = policy_for()
    write_script("scripts/hello.py", "print('hi')\n")
    for flag in ("-c", "-m", "-S", "-E", "-I", "-P", "-"):
        expect_denied(policy.build_command, "python", [flag, "scripts/hello.py"])
    # 未列入白名单的普通开关同样不接受
    try:
        policy.build_command("python", ["-X", "utf8", "scripts/hello.py"])
    except ValueError:
        pass
    else:
        raise AssertionError("未列入白名单的解释器开关应该被拒绝")


def test_command_rejects_outside_or_missing_script() -> None:
    policy = policy_for()
    expect_denied(policy.build_command, "python", [str(OUTSIDE / "x.py")])
    expect_denied(policy.build_command, "python", ["../escape.py"])

    try:
        policy.build_command("python", ["scripts/not_here.py"])
    except ValueError as exc:
        assert "脚本不存在" in str(exc)
    else:
        raise AssertionError("不存在的脚本应该报 ValueError")

    try:
        policy.build_command("python", ["scripts/hello.txt"])
    except ValueError:
        pass
    else:
        raise AssertionError("非 .py 文件应该被拒绝")


def test_command_rejects_missing_script_argument() -> None:
    policy = policy_for()
    try:
        policy.build_command("python", [])
    except ValueError as exc:
        assert "必须给出" in str(exc)
    else:
        raise AssertionError("没有脚本时应该报 ValueError")


# ============================================================
# 五、子进程审计钩子（真跑）
# ============================================================


def test_run_command_inside_root_works() -> None:
    policy = policy_for()
    write_script(
        "scripts/inside.py",
        "import hashlib, json, pathlib\n"
        "pathlib.Path('workspace/guard').mkdir(parents=True, exist_ok=True)\n"
        "pathlib.Path('workspace/guard/out.json').write_text(json.dumps({'ok': True}), encoding='utf-8')\n"
        "print('digest', hashlib.sha256(b'x').hexdigest()[:8])\n",
    )

    result = invoke(
        tool_of(policy, "run_command"),
        program="python",
        args=["scripts/inside.py"],
        timeout_seconds=30,
    )
    assert result["ok"] is True, result
    assert result["guarded"] is True
    assert "digest" in result["stdout"]
    assert (ROOT / "workspace" / "guard" / "out.json").exists()


def test_guard_blocks_write_outside() -> None:
    policy = policy_for()
    target = OUTSIDE / "guard-write.txt"
    write_script(
        "scripts/escape_write.py",
        "from pathlib import Path\n"
        f"target = Path(r'{target}')\n"
        "target.write_text('leak', encoding='utf-8')\n"
        "print('ESCAPED')\n",
    )

    result = invoke(
        tool_of(policy, "run_command"),
        program="python",
        args=["scripts/escape_write.py"],
        timeout_seconds=30,
    )
    assert result["ok"] is False
    assert result["exit_code"] != 0
    assert "ESCAPED" not in result["stdout"]
    assert not target.exists(), "被拒绝的写入不能真的落盘"
    assert "folder权限" in result["stderr"] or "folder" in result["stderr"]


def test_guard_blocks_read_outside() -> None:
    policy = policy_for()
    secret = str(OUTSIDE / "secret.txt")
    write_script(
        "scripts/escape_read.py",
        "from pathlib import Path\n"
        f"print(Path(r'{secret}').read_text(encoding='utf-8'))\n",
    )

    result = invoke(
        tool_of(policy, "run_command"),
        program="python",
        args=["scripts/escape_read.py"],
        timeout_seconds=30,
    )
    assert result["ok"] is False
    assert "TOP-SECRET" not in result["stdout"]
    assert "TOP-SECRET" not in result["stderr"]


def test_guard_blocks_spawning_process() -> None:
    policy = policy_for()
    write_script(
        "scripts/escape_spawn.py",
        "import subprocess, sys\n"
        "subprocess.run([sys.executable, '-c', 'print(1)'], check=True)\n"
        "print('SPAWNED')\n",
    )

    result = invoke(
        tool_of(policy, "run_command"),
        program="python",
        args=["scripts/escape_spawn.py"],
        timeout_seconds=30,
    )
    assert result["ok"] is False
    assert "SPAWNED" not in result["stdout"]


def test_guard_blocks_ctypes() -> None:
    """ctypes 能直接调系统 API（不经过 Python 审计事件），folder 模式下禁止加载。"""
    policy = policy_for()
    write_script(
        "scripts/escape_ctypes.py",
        "import ctypes\nprint('CTYPES-LOADED')\n",
    )

    result = invoke(
        tool_of(policy, "run_command"),
        program="python",
        args=["scripts/escape_ctypes.py"],
        timeout_seconds=30,
    )
    assert result["ok"] is False
    assert "CTYPES-LOADED" not in result["stdout"]


def test_all_mode_command_is_not_guarded() -> None:
    policy = policy_for(PrivilegeMode.ALL)
    target = OUTSIDE / "all-mode-script.txt"
    write_script(
        "scripts/all_mode.py",
        "from pathlib import Path\n"
        f"Path(r'{target}').write_text('ok', encoding='utf-8')\n"
        "print('WRITTEN')\n",
    )

    result = invoke(
        tool_of(policy, "run_command"),
        program="python",
        args=["scripts/all_mode.py"],
        timeout_seconds=30,
    )
    assert result["ok"] is True, result
    assert result["guarded"] is False
    assert target.exists()

    # all 模式下也不限制解释器参数
    inline = invoke(
        tool_of(policy, "run_command"),
        program=sys.executable,
        args=["-c", "print('inline-ok')"],
        timeout_seconds=30,
    )
    assert inline["ok"] is True and "inline-ok" in inline["stdout"]
    target.unlink(missing_ok=True)


def test_guard_keeps_stdlib_imports_working() -> None:
    policy = policy_for()
    write_script(
        "scripts/imports.py",
        "import csv, hashlib, json, pathlib, re, statistics\n"
        "print('imports-ok', json.dumps({'n': 1}), statistics.mean([1, 2, 3]))\n",
    )
    result = invoke(
        tool_of(policy, "run_command"),
        program="python",
        args=["scripts/imports.py"],
        timeout_seconds=30,
    )
    assert result["ok"] is True, result
    assert "imports-ok" in result["stdout"]


# ============================================================
# 六、终端命令与参数
# ============================================================


class _Session:
    def __init__(self, items: list[Any] | None = None) -> None:
        self._items = list(items or [])

    async def get_items(self) -> list[Any]:
        return list(self._items)

    async def clear_session(self) -> None:
        self._items.clear()


def run_slash(text: str, policy: PrivilegePolicy, session: Any) -> tuple[str | None, str]:
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        action = asyncio.run(demo.handle_command(text, policy, session))
    return action, buffer.getvalue()


def test_slash_privilege_switches_mode() -> None:
    policy = policy_for()
    session = _Session()

    action, output = run_slash("/privilege all", policy, session)
    assert action == "handled"
    assert policy.mode is PrivilegeMode.ALL
    assert "已切换" in output and "all" in output

    action, output = run_slash("/privilege folder", policy, session)
    assert action == "handled"
    assert policy.mode is PrivilegeMode.FOLDER
    assert "已切换" in output

    # 大小写、首尾空格、管道输入可能带的 BOM 都容忍
    action, _ = run_slash("  /privilege ALL  ", policy, session)
    assert action == "handled" and policy.mode is PrivilegeMode.ALL

    action, _ = run_slash("\ufeff/privilege folder", policy, session)
    assert action == "handled" and policy.mode is PrivilegeMode.FOLDER


def test_slash_privilege_without_argument_shows_usage() -> None:
    policy = policy_for()
    action, output = run_slash("/privilege", policy, _Session())
    assert action == "handled"
    assert "/privilege folder" in output and "/privilege all" in output
    assert policy.mode is PrivilegeMode.FOLDER


def test_slash_privilege_rejects_unknown_mode() -> None:
    policy = policy_for()
    action, output = run_slash("/privilege everything", policy, _Session())
    assert action == "handled"
    assert "未知权限" in output
    assert policy.mode is PrivilegeMode.FOLDER


def test_slash_status_and_reset_and_exit() -> None:
    policy = policy_for()
    session = _Session([{"role": "user"}, {"role": "assistant"}])

    action, output = run_slash("/status", policy, session)
    assert action == "handled"
    assert "folder" in output and "会话历史：2" in output

    action, output = run_slash("/reset", policy, session)
    assert action == "handled"
    assert "已清空" in output
    assert asyncio.run(session.get_items()) == []

    assert run_slash("/exit", policy, session)[0] == "exit"
    assert run_slash("退出", policy, session)[0] == "exit"

    # 普通输入不是命令，交给 agent
    assert run_slash("帮我看看 workspace 里有什么", policy, session)[0] is None


def test_choose_mode_menu() -> None:
    """启动菜单：回车默认 folder；非法输入重问；2 → all。"""
    import builtins

    original = builtins.input
    buffer = io.StringIO()
    try:
        with contextlib.redirect_stdout(buffer):
            builtins.input = lambda prompt="": ""
            assert demo.choose_mode(ROOT) is PrivilegeMode.FOLDER

            answers = iter(["随便", "2"])
            builtins.input = lambda prompt="": next(answers)
            selected = demo.choose_mode(ROOT)
        assert selected is PrivilegeMode.ALL
        assert "只接受" in buffer.getvalue()
    finally:
        builtins.input = original


def test_audit_log_written() -> None:
    log = TMP / "audit-case.log"
    policy = PrivilegePolicy(root=ROOT, mode=PrivilegeMode.FOLDER, guard_dir=GUARD_DIR, log_path=log)
    policy.record("start", "mode=folder", target=str(ROOT))
    expect_denied(policy.check, "..\\audit-escape.txt", "test")
    policy.switch(PrivilegeMode.ALL)

    text = log.read_text(encoding="utf-8")
    assert "[start]" in text
    assert "[deny]" in text
    assert "[switch]" in text
    assert "只允许在" in text


def test_parse_args() -> None:
    options = demo.parse_args(["--mode", "all", "把", "文件", "写", "到", "桌面"])
    assert options.mode is PrivilegeMode.ALL
    assert options.question == "把 文件 写 到 桌面"

    options = demo.parse_args(["--mode=folder", "--root", str(TMP), "任务"])
    assert options.mode is PrivilegeMode.FOLDER
    assert options.root == TMP
    assert options.question == "任务"

    assert demo.parse_args(["--help"]).help is True
    assert demo.parse_args([]).question is None

    for bad in (["--mode"], ["--root"], ["--unknown"], ["--mode", "everything"]):
        try:
            demo.parse_args(bad)
        except ValueError:
            continue
        raise AssertionError(f"{bad!r} 应该被拒绝")


# ============================================================
# 七、入口
# ============================================================

TESTS = [
    test_mode_parse,
    test_relative_paths_use_root_not_process_cwd,
    test_inside_paths_allowed,
    test_outside_paths_denied,
    test_windows_trailing_dots_and_spaces_denied,
    test_windows_drive_relative_rejected,
    test_symlink_or_junction_escape_denied,
    test_tool_roundtrip_inside_root,
    test_tool_write_outside_denied,
    test_tool_read_outside_denied,
    test_tool_cannot_delete_root,
    test_recursive_delete_refuses_links,
    test_get_privilege_reports_mode_and_denials,
    test_switch_to_all_removes_path_limit,
    test_command_plan_folder_mode,
    test_command_rejects_non_python,
    test_command_rejects_flags_that_disable_guard,
    test_command_rejects_outside_or_missing_script,
    test_command_rejects_missing_script_argument,
    test_run_command_inside_root_works,
    test_guard_blocks_write_outside,
    test_guard_blocks_read_outside,
    test_guard_blocks_spawning_process,
    test_guard_blocks_ctypes,
    test_all_mode_command_is_not_guarded,
    test_guard_keeps_stdlib_imports_working,
    test_slash_privilege_switches_mode,
    test_slash_privilege_without_argument_shows_usage,
    test_slash_privilege_rejects_unknown_mode,
    test_slash_status_and_reset_and_exit,
    test_choose_mode_menu,
    test_audit_log_written,
    test_parse_args,
]


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    setup()
    failures = 0
    try:
        for test in TESTS:
            try:
                test()
            except AssertionError as exc:
                failures += 1
                print(f"[FAIL] {test.__name__}: {exc}")
            except Exception as exc:  # 意外异常也算失败，但要看到类型
                failures += 1
                print(f"[FAIL] {test.__name__}: {type(exc).__name__}: {exc}")
            else:
                print(f"[ok]   {test.__name__}")
    finally:
        shutil.rmtree(TMP, ignore_errors=True)

    print(f"\n{len(TESTS) - failures}/{len(TESTS)} 通过")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
