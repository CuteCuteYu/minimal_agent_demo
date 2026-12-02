"""离线测试：不调用模型、不联网，只验证打断逻辑里最容易写错的几块。

覆盖：

* ``interrupt.md`` 的结构：用户输入、agent 输出、被打断标记、被停止的进程；
* 下一次请求的顺序：历史一定在【本次用户输入】之前；
* 旧文件内容（legacy）不会丢；
* 前台命令的超时 / 取消：进程真的被结束，不留孤儿；
* 后台任务的启动 / 停止 / 日志读取。

运行：uv run python test_units.py
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

import main as demo  # 被测模块；本文件与 main.py 同目录
from processes import (
    BackgroundTasks,
    CommandRunner,
    format_argv,
    read_log_tail,
    resolve_argv,
)
from transcript import (
    SessionHistory,
    ToolTrace,
    Turn,
    clear_interrupt_file,
    load_history,
    read_interrupt_file,
    write_interrupt_file,
)


# ============================================================
# 一、interrupt.md 的结构与读取
# ============================================================


def test_markdown_contains_all_turns() -> None:
    """正常轮 + 打断轮都要在文件里，且带停止的进程和工具调用。"""
    history = SessionHistory()
    history.add(
        Turn(
            user_input="先跑一个长任务",
            assistant_output="好的，我开始跑。",
        )
    )
    history.add(
        Turn(
            user_input="现在打断我",
            assistant_output="正在执行，已经输出一部分",
            interrupted=True,
            stopped=["前台命令 python slow_task.py 120（pid 123）"],
            tools=[ToolTrace("run_command", "program=python args=['slow_task.py']")],
        )
    )

    text = history.render_document()
    assert text.startswith("# 会话历史（interrupt.md）")
    assert "## 第 1 轮" in text
    assert "好的，我开始跑。" in text
    assert "## 第 2 轮（已中断）" in text
    assert "正在执行，已经输出一部分" in text
    assert "本轮被停止的命令 / 任务" in text
    assert "python slow_task.py 120" in text
    assert "run_command" in text
    assert "被打断 1" in text


def test_interrupted_turn_without_text_is_explicit() -> None:
    """还没产生任何文本就被打断时，文件要写清楚，而不是留白让人猜。"""
    turn = Turn(user_input="跑吧", interrupted=True)
    text = turn.render(1)
    assert "还没有产生任何回答文本" in text
    assert "（空输入）" not in text


def test_legacy_is_preserved_before_new_turns() -> None:
    """启动时读到的旧文件原文要原样保留，并排在本次新轮次之前。"""
    history = SessionHistory(legacy="# 旧历史\n\n## 第 1 轮\n\n**用户：**\n\n上次的问题")
    history.add(Turn(user_input="新的", assistant_output="新的回答"))

    text = history.render_document()
    assert "更早的对话（原样来自上一次的 interrupt.md）" in text
    assert text.index("上次的问题") < text.index("新的回答")


def test_prompt_puts_history_before_input() -> None:
    """需求 3 的落点：历史必须在【本次用户输入】之前。"""
    history = SessionHistory(legacy="## 旧文件\n\n用户：上次说到一半")
    history.add(Turn(user_input="第一轮新问题", assistant_output="第一轮回答"))

    prompt = history.build_prompt("继续")
    assert "【对话历史" in prompt
    assert "【本次用户输入】" in prompt
    assert prompt.index("上次说到一半") < prompt.index("【本次用户输入】")
    assert prompt.index("第一轮回答") < prompt.index("【本次用户输入】")
    assert prompt.rstrip().endswith("继续")


def test_empty_history_prompt_is_plain_input() -> None:
    """没有历史时不要加任何前缀，避免模型以为有隐藏上下文。"""
    assert SessionHistory().build_prompt("你好") == "你好"


def test_write_and_read_interrupt_file() -> None:
    """原子写入后能原样读回；BOM 不会让内容变形。"""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "interrupt.md"
        history = SessionHistory()
        history.add(Turn(user_input="保存我", assistant_output="保存好了"))

        text = write_interrupt_file(path, history)
        assert path.is_file()
        assert read_interrupt_file(path) == text.strip()
        assert not (Path(tmp) / "interrupt.md.tmp").exists()

        loaded = load_history(path)
        assert loaded.legacy == text.strip()
        assert loaded.turns == []

        # 记事本可能留下 BOM：读取时剥掉，但不能丢内容
        path.write_bytes(b"\xef\xbb\xbf" + text.encode("utf-8"))
        assert read_interrupt_file(path).startswith("# 会话历史")


def test_missing_and_empty_file() -> None:
    """文件不存在 / 空文件 / 纯空白都当作“没有历史”。"""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "interrupt.md"
        assert read_interrupt_file(path) == ""
        assert not load_history(path).has_history

        path.write_text("   \n\t\n", encoding="utf-8")
        assert read_interrupt_file(path) == ""
        assert not load_history(path).has_history


def test_clear_interrupt_file() -> None:
    """删除文件；重复删除不报错。"""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "interrupt.md"
        path.write_text("内容", encoding="utf-8")
        assert clear_interrupt_file(path) is True
        assert clear_interrupt_file(path) is False
        assert not path.exists()


# ============================================================
# 二、进程管理：超时、取消、后台任务
# ============================================================


def test_resolve_python_alias() -> None:
    """python / python3 / py 都指向当前解释器，保证用同一个虚拟环境。"""
    assert resolve_argv("python", ["-c", "print(1)"])[0] == sys.executable
    assert resolve_argv("python3", [])[0] == sys.executable
    assert resolve_argv("py", [])[0] == sys.executable
    assert resolve_argv(sys.executable, ["-V"])[0] == sys.executable
    assert "python" in format_argv([sys.executable, "-c", "print(1)"]).lower()


def test_command_success_and_failure() -> None:
    """退出码 0 / 非 0 都如实反映，stdout/stderr 分开返回。"""
    with tempfile.TemporaryDirectory() as tmp:
        runner = CommandRunner(Path(tmp))

        ok = asyncio.run(
            runner.run(sys.executable, ["-c", "import sys; print('out'); print('err', file=sys.stderr)"])
        )
        assert ok.ok is True and ok.exit_code == 0
        assert "out" in ok.stdout and "err" in ok.stderr

        bad = asyncio.run(runner.run(sys.executable, ["-c", "raise SystemExit(3)"]))
        assert bad.ok is False and bad.exit_code == 3


def test_command_timeout_kills_process() -> None:
    """超时不是只返回错误：子进程必须被结束。"""
    with tempfile.TemporaryDirectory() as tmp:
        captured: dict[str, object] = {}
        runner = CommandRunner(Path(tmp), on_start=lambda proc: captured.setdefault("proc", proc))

        result = asyncio.run(
            runner.run(
                sys.executable,
                ["-c", "import time; time.sleep(30)"],
                timeout_seconds=0.3,
            )
        )
        assert result.timed_out is True
        assert result.ok is False
        assert result.duration_seconds < 5
        assert captured["proc"].poll() is not None  # type: ignore[union-attr]
        assert runner.live_commands() == []


def test_command_cancel_kills_process() -> None:
    """模拟 Ctrl+C：取消工具任务后，前台命令不能继续跑。"""
    with tempfile.TemporaryDirectory() as tmp:
        captured: dict[str, object] = {}
        runner = CommandRunner(Path(tmp), on_start=lambda proc: captured.setdefault("proc", proc))

        async def scenario() -> None:
            task = asyncio.create_task(
                runner.run(
                    sys.executable,
                    ["-c", "import time; time.sleep(30)"],
                    timeout_seconds=60,
                )
            )
            for _ in range(100):
                if "proc" in captured:
                    break
                await asyncio.sleep(0.02)
            assert "proc" in captured, "命令没有启动"
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            assert runner.live_commands() == []

        asyncio.run(scenario())
        assert captured["proc"].poll() is not None  # type: ignore[union-attr]


def test_cancel_watcher_calls_sdk_cancel() -> None:
    """SIGINT → watcher 必须调用 SDK 的 cancel("immediate")，而不是自己抛异常。"""

    class FakeResult:
        mode: str | None = None

        def cancel(self, mode: str = "immediate") -> None:
            self.mode = mode

    async def scenario() -> str | None:
        event = asyncio.Event()
        fake = FakeResult()
        watcher = asyncio.create_task(demo._cancel_when_interrupted(event, fake))
        event.set()
        await watcher
        return fake.mode

    assert asyncio.run(scenario()) == "immediate"


def test_background_task_start_and_stop() -> None:
    """后台任务立即返回；stop() 之后进程结束，日志文件保留。"""
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        tasks = BackgroundTasks(workdir, workdir / "tasks")
        task = tasks.start(
            "测试常驻",
            sys.executable,
            ["-c", "import time; print('hello', flush=True); time.sleep(30)"],
        )
        try:
            assert task.is_running()
            assert task.log_path.is_file()
            assert tasks.get(task.id) is task
            assert tasks.stop(task.id) is True
            assert task.popen.poll() is not None
            assert not task.is_running()
        finally:
            task.stop()


def test_background_stop_all() -> None:
    """stop_all 一次结束多个任务，并返回可读的描述。"""
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        tasks = BackgroundTasks(workdir, workdir / "tasks")
        first = tasks.start("A", sys.executable, ["-c", "import time; time.sleep(30)"])
        second = tasks.start("B", sys.executable, ["-c", "import time; time.sleep(30)"])
        try:
            assert len(tasks.running()) == 2
            stopped = tasks.stop_all()
            assert len(stopped) == 2
            assert first.popen.poll() is not None
            assert second.popen.poll() is not None
            assert tasks.running() == []
            assert tasks.stop_all() == []
        finally:
            first.stop()
            second.stop()


def test_read_log_tail() -> None:
    """日志只读末尾，且中文不会因为截断变成乱码（按字符截断）。"""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "task.log"
        path.write_text("\n".join(f"第 {i} 行" for i in range(500)), encoding="utf-8")
        tail = read_log_tail(path, 100)
        assert "第 499 行" in tail
        assert len(tail) <= 130


# ============================================================
# 三、入口
# ============================================================


def main() -> None:
    # 与 main.py 一致：Windows 控制台默认 GBK，中文输出先统一成 UTF-8
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    tests = [
        test_markdown_contains_all_turns,
        test_interrupted_turn_without_text_is_explicit,
        test_legacy_is_preserved_before_new_turns,
        test_prompt_puts_history_before_input,
        test_empty_history_prompt_is_plain_input,
        test_write_and_read_interrupt_file,
        test_missing_and_empty_file,
        test_clear_interrupt_file,
        test_resolve_python_alias,
        test_command_success_and_failure,
        test_command_timeout_kills_process,
        test_command_cancel_kills_process,
        test_cancel_watcher_calls_sdk_cancel,
        test_background_task_start_and_stop,
        test_background_stop_all,
        test_read_log_tail,
    ]
    for test in tests:
        test()
        print(f"通过：{test.__name__}")
    print(f"\n全部 {len(tests)} 组离线测试通过（未调用任何模型）。")


if __name__ == "__main__":
    main()
