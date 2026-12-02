"""离线测试：不调用任何模型，只验证跨平台启动、日志、判定、排队与提示词。

覆盖的边界（也是这个 demo 最容易写错的地方）：

* ``process_launcher`` 真的能起进程、stdout/stderr 真的落到日志、退出码读得对；
* 日志增量读取不会把 UTF-8 多字节字符切一半，也不会漏掉最后没有换行的半行；
* 后台任务agent 的输出解析失败时，退出码仍然拥有“最终否决权”；
* 主循环忙时结果必须排队、主循环一结束必须立刻投递；空闲时直接唤醒；
* 后台完成通知必须带着任务 ID、摘要、日志/报告路径，且明确“不是用户的新消息”；
* 启动握手失败（agent 没调用 start_process）时，任务会被清理，不会卡住主循环。

运行：uv run python test_units.py（Windows / Linux / macOS；约 3~5 秒）
"""

from __future__ import annotations

import asyncio  # 编排测试
import json  # 元数据
import os  # 当前 PID
import shlex  # POSIX 命令行转义
import subprocess  # Windows 命令行转义
import sys  # 当前解释器
import tempfile  # 临时目录/日志
import time  # 等进程
from pathlib import Path  # 路径
from types import SimpleNamespace  # 假 Runner 返回值
from typing import Any  # 假任务/假 agent

import background as bg  # 被测模块
import main as demo  # 被测模块
import process_launcher as launcher  # 跨平台启动器

# ============================================================
# 小工具
# ============================================================


def _python_command(code: str) -> str:
    """把一段 Python 代码变成跨平台启动器能用的命令行。"""
    if os.name == "nt":
        return subprocess.list2cmdline([sys.executable, "-c", code])
    return shlex.join([sys.executable, "-c", code])


def _spawn(tmp: Path, code: str, name: str = "test.log") -> launcher.LaunchedProcess:
    return launcher.launch_process(
        _python_command(code),
        cwd=tmp,
        log_path=tmp / name,
    )


def _wait(proc: launcher.LaunchedProcess, timeout: float = 10.0) -> launcher.ProcessStatus:
    status = proc.wait(timeout)
    if status.alive:  # 测试失败时也别留下进程
        proc.terminate()
        raise AssertionError(f"子进程 {proc.pid} 在 {timeout}s 内没有退出")
    return status


def _result(task_id: str = "bg-01", status: str = "success") -> bg.BackgroundResult:
    """构造一个只用于投递/提示词测试的结果对象。"""
    return bg.BackgroundResult(
        task_id=task_id,
        name="测试任务",
        command="python slow_task.py --seconds 3",
        status=status,
        exit_code=0 if status == "success" else 2,
        started_at="2026-12-02 18:00:00",
        finished_at="2026-12-02 18:00:03",
        duration=3.0,
        summary="模拟任务处理完成。",
        highlights=["处理了 3 段"],
        errors=[] if status == "success" else ["第三段失败"],
        output_tail="[TASK_DONE] ok",
        log_path=Path("workspace/background/bg-01.log"),
        report_path=Path("workspace/background/bg-01-report.md"),
        source="background_agent",
    )


class StubTask:
    """只给纯函数（fallback_verdict / make_result）用的最小任务桩。"""

    task_id = "bg-99"
    name = "桩任务"
    command = "python x.py"
    pid = 4321
    exit_code = 0
    output_chars = 42
    done_marker = None
    log_path = Path("workspace/background/bg-99.log")
    started_at = time.time() - 2.5
    finished_at = time.time()

    def duration(self) -> float:
        return 2.5

    def output_tail(self, max_chars: int = 6000) -> str:
        return "最后一行输出"


# ============================================================
# 一、纯函数：命令、工作目录、JSON、判定
# ============================================================


def test_normalize_command() -> None:
    """模型写的 `python xxx.py` 要换成当前解释器；普通命令原样保留。"""
    command = bg.normalize_command("python slow_task.py --seconds 4")
    assert sys.executable in command
    assert command.endswith("--seconds 4")

    direct = bg.normalize_command("slow_task.py --seconds 4")
    assert sys.executable in direct and "slow_task.py" in direct

    raw = bg.normalize_command("notepad.exe")
    assert raw == "notepad.exe"

    try:
        bg.normalize_command("   ")
    except ValueError:
        pass
    else:
        raise AssertionError("空命令应该报错")


def test_safe_workdir() -> None:
    """工作目录只能是 demo 根目录或其子目录，且必须存在。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        (root / "workspace").mkdir()
        assert bg.safe_workdir(root, None) == root
        assert bg.safe_workdir(root, "workspace") == root / "workspace"

        try:
            bg.safe_workdir(root, "..")
        except ValueError:
            pass
        else:
            raise AssertionError("父目录应该被拒绝")

        try:
            bg.safe_workdir(root, "not-exists")
        except ValueError:
            pass
        else:
            raise AssertionError("不存在的工作目录应该被拒绝")


def test_extract_json_object() -> None:
    """模型输出常带解释或 ``` 围栏，仍要能抠出第一个 JSON 对象。"""
    assert bg.extract_json_object('{"status":"success"}') == {"status": "success"}
    assert bg.extract_json_object('```json\n{"a":1}\n```') == {"a": 1}
    assert bg.extract_json_object('结论如下：{"status":"failed","summary":"x"} 完') == {
        "status": "failed",
        "summary": "x",
    }
    assert bg.extract_json_object("没有 JSON") is None
    assert bg.extract_json_object("") is None


def test_parse_verdict() -> None:
    """退出码拥有最终否决权；中文状态词要能归一化。"""
    success = bg.parse_verdict(
        '{"status":"success","summary":"完成了","highlights":["a"],"errors":[]}',
        exit_code=0,
    )
    assert success.status == "success" and success.summary == "完成了"
    assert success.highlights == ["a"]

    # 模型说成功，但进程退出码是 2 → 必须判失败
    overridden = bg.parse_verdict(
        '{"status":"success","summary":"看起来成功"}',
        exit_code=2,
    )
    assert overridden.status == "failed"
    assert any("退出码 2" in item for item in overridden.errors)

    chinese = bg.parse_verdict('{"status":"成功","summary":"中文状态"}', exit_code=0)
    assert chinese.status == "success"

    no_json = bg.parse_verdict("进程正常结束，没有 JSON。", exit_code=None)
    assert no_json.status == "unknown"
    assert "没有 JSON" in no_json.summary

    timeout = bg.parse_verdict('{"status":"timeout","summary":"还在跑"}', exit_code=None)
    assert timeout.status == "timeout"

    # 任务自己打印了 [TASK_FAILED]，模型说成功、退出码是 0，也要判失败
    marked = bg.parse_verdict(
        '{"status":"success","summary":"模型说成功"}',
        exit_code=0,
        done_marker="TASK_FAILED",
    )
    assert marked.status == "failed"
    assert any("TASK_FAILED" in item for item in marked.errors)


def test_fallback_verdict_and_result() -> None:
    """监控失败时的确定性报告：成功/失败/超时三种状态都要合理。"""
    ok = StubTask()
    verdict = bg.fallback_verdict(ok, "")
    assert verdict.status == "success"

    failed = StubTask()
    failed.exit_code = 3
    verdict = bg.fallback_verdict(failed, "后台任务agent 异常")
    assert verdict.status == "failed"
    assert any("退出码 3" in item for item in verdict.errors)
    assert "后台任务agent 异常" in verdict.errors

    timeout = StubTask()
    timeout.exit_code = None
    verdict = bg.fallback_verdict(timeout, "超过上限仍未结束")
    assert verdict.status == "timeout"

    # 任务自己打印了 [TASK_FAILED]，即使退出码是 0，也不能报成功
    marked_failed = StubTask()
    marked_failed.exit_code = 0
    marked_failed.done_marker = "TASK_FAILED"
    verdict = bg.fallback_verdict(marked_failed, "")
    assert verdict.status == "failed"
    assert any("TASK_FAILED" in item for item in verdict.errors)

    result = bg.make_result(ok, bg.fallback_verdict(ok, ""), source="fallback")
    assert result.task_id == "bg-99" and result.exit_code == 0
    assert result.report_path is None  # 由 manager._finalize 落盘时再填


def test_done_marker_survives_split_chunks() -> None:
    """日志分块读到 [TASK_ / DONE] 时，完成标记仍然要识别出来。"""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)
        task = bg.BackgroundTask(
            task_id="bg-01",
            name="分块标记",
            command="python x.py",
            cwd=path,
            log_path=path / "bg-01.log",
        )
        task._append_output("[TASK_")
        assert task.done_marker is None
        task._append_output("DONE] 完成")
        assert task.done_marker == "TASK_DONE"


def test_render_report_and_notification() -> None:
    """报告与通知必须包含状态、摘要、日志、报告位置和“不是新消息”的说明。"""
    result = _result()
    report = bg.render_report(result)
    assert "后台任务报告：bg-01" in report
    assert "模拟任务处理完成" in report
    assert str(result.log_path) in report

    block = bg.render_result_for_agent(result)
    assert "bg-01" in block
    assert "模拟任务处理完成" in block
    assert "不是用户的新消息" in block
    assert str(result.report_path) in block

    prompt = demo.background_notification_prompt(result)
    assert "【后台任务完成通知】" in prompt
    assert "会话历史" in prompt
    assert "不要把它当成用户新提的需求" in prompt


def test_save_task_script() -> None:
    """复杂逻辑脚本：只允许 .py、不能越界、空内容/超长要拒绝。"""
    with tempfile.TemporaryDirectory() as tmp:
        scripts = Path(tmp) / "scripts"
        path = demo.save_task_script(
            "clean_data.py",
            "print('hello')\n",
            scripts_dir=scripts,
        )
        assert path == (scripts / "clean_data.py").resolve()
        assert "print('hello')" in path.read_text(encoding="utf-8")

        for bad_name in ("../evil.py", "evil.txt", "", ".hidden.py"):
            try:
                demo.save_task_script(bad_name, "print(1)", scripts_dir=scripts)
            except ValueError:
                pass
            else:
                raise AssertionError(f"非法脚本名应被拒绝：{bad_name!r}")

        try:
            demo.save_task_script("empty.py", "   ", scripts_dir=scripts)
        except ValueError:
            pass
        else:
            raise AssertionError("空脚本内容应被拒绝")

        try:
            demo.save_task_script("big.py", "print(1)", scripts_dir=scripts, max_chars=5)
        except ValueError:
            pass
        else:
            raise AssertionError("超长脚本应被拒绝")


def test_long_task_hint() -> None:
    """关键词只做提醒；短任务不能命中。"""
    hint = demo.long_task_hint("帮我批量处理 500 个文件，预计要十几分钟")
    assert "start_background_task" in hint
    assert "批量" in hint

    assert demo.long_task_hint("帮我写一份 300 字的周报") == ""
    assert demo.long_task_hint("解释一下什么是 agent loop") == ""


# ============================================================
# 二、跨平台启动器与日志
# ============================================================


def test_launch_process_and_log() -> None:
    """stdout/stderr 落同一份日志，退出码能读对，结束后 PID 不存在。"""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)
        proc = _spawn(
            path,
            "import sys; print('hello-out'); print('hello-err', file=sys.stderr); sys.exit(3)",
        )
        try:
            assert proc.pid > 0
            assert launcher.pid_alive(proc.pid)
            status = _wait(proc)
            assert status.exit_code == 3
            assert not launcher.pid_alive(proc.pid)

            text = (path / "test.log").read_text(encoding="utf-8")
            assert "hello-out" in text and "hello-err" in text
        finally:
            proc.terminate()


def test_venv_python_pid_matches_child() -> None:
    """报告 PID 必须等于脚本里的 os.getpid()；同时仍能 import venv 依赖。

    Windows venv 的 python.exe 是 launcher，会再启动 base 解释器；这里验证
    process_launcher 已经改成直接启动 base 解释器（并设置 __PYVENV_LAUNCHER__），
    所以只有一个进程，PID 一致，sys.prefix 仍然是 venv。
    """
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)
        proc = _spawn(
            path,
            "import os, sys; print('PID=' + str(os.getpid()), flush=True); "
            "print('PREFIX=' + sys.prefix, flush=True); "
            "import agents; print('AGENTS_OK', flush=True)",
            name="pid.log",
        )
        try:
            assert _wait(proc).exit_code == 0
            text = (path / "pid.log").read_text(encoding="utf-8")
            assert f"PID={proc.pid}" in text
            assert text.count("PID=") == 1  # 没有 launcher 再拉一个子进程
            assert str(Path(sys.prefix)) in text
            assert "AGENTS_OK" in text
        finally:
            proc.terminate()


def test_pid_alive_bad_and_current_pid() -> None:
    """当前进程活着；不存在的 PID 返回 False。"""
    assert launcher.pid_alive(os.getpid()) is True
    assert launcher.pid_alive(99_999_999) is False
    assert launcher.pid_alive(0) is False


def test_log_tailer_keeps_partial_line() -> None:
    """没有换行符的半行先不交，等换行到了再一起交，避免切断 UTF-8。"""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "tail.log"
        path.write_bytes("第一行\n第二".encode("utf-8"))

        tailer = launcher.LogTailer(path)
        assert tailer.read_new() == "第一行\n"

        with path.open("ab") as handle:
            handle.write("行\n".encode("utf-8"))
        assert tailer.read_new() == "第二行\n"

        with path.open("ab") as handle:
            handle.write("最后没有换行".encode("utf-8"))
        assert tailer.read_new() == ""
        assert tailer.drain() == "最后没有换行"


def test_read_log_tail_supports_gbk() -> None:
    """老工具可能输出 GBK；读日志末尾时要能解出来。"""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "gbk.log"
        path.write_bytes("中文错误信息\n".encode("gbk"))
        assert "中文错误信息" in launcher.read_log_tail(path, 100)


# ============================================================
# 三、后台任务对象
# ============================================================


def test_background_task_start_and_poll() -> None:
    """进程由 task.start() 启动；增量日志、完成标记、退出码、元数据要正确。"""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)
        task = bg.BackgroundTask(
            task_id="bg-01",
            name="日志测试",
            command=_python_command(
                "import time; print('[START]', flush=True); time.sleep(0.3); "
                "print('[TASK_DONE] ok', flush=True)"
            ),
            cwd=path,
            log_path=path / "bg-01.log",
        )
        assert task.started is False and task.pid == 0
        task.start()
        assert task.started is True and task.pid > 0

        deadline = time.monotonic() + 10
        while not task.finished and time.monotonic() < deadline:
            task.poll()
            time.sleep(0.05)

        assert task.finished is True
        assert task.exit_code == 0
        assert task.status == "success"
        assert task.done_marker == "TASK_DONE"

        output = task.take_output()
        assert "[START]" in output
        assert "[TASK_DONE] ok" in output
        assert task.output_chars >= len(output)

        meta = task.meta()
        assert meta["id"] == "bg-01"
        assert meta["pid"] == task.pid
        assert meta["started"] is True
        assert meta["exit_code"] == 0
        assert meta["status"] == "success"


def test_manager_finalize_writes_report() -> None:
    """无 agent 的确定性模式：启动、监控、报告、元数据、清理都要正确。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        manager = bg.BackgroundTaskManager(
            root,
            model=None,
            agent_factory=None,
            router=None,
        )

        async def scenario() -> bg.BackgroundTask:
            task = await manager.launch(
                "收尾测试",
                _python_command("print('done', flush=True)"),
            )
            deadline = time.monotonic() + 10
            while task.report is None and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            return task

        task = asyncio.run(scenario())
        assert task.report is not None
        assert task.report.source == "fallback"
        assert manager.active_tasks() == []
        report = manager.dir / "bg-01-report.md"
        assert report.is_file()
        assert "后台任务报告：bg-01" in report.read_text(encoding="utf-8")

        meta = json.loads((manager.dir / "bg-01.json").read_text(encoding="utf-8"))
        assert meta["finished"] is True
        assert meta["report"].endswith("bg-01-report.md")

        # 新进程/新 manager 不应该再从 bg-01 开始，否则会覆盖上一轮日志与报告
        manager2 = bg.BackgroundTaskManager(
            root,
            model=None,
            agent_factory=None,
            router=None,
        )
        assert manager2._counter == 1


def test_background_agent_starts_and_delivers() -> None:
    """单个后台任务agent：先 start_process，再监控；编排层复核进程真的结束。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        inbox: asyncio.Queue[bg.InboxEvent] = asyncio.Queue()
        router = bg.DeliveryRouter()
        router.bind_inbox(inbox)
        manager = bg.BackgroundTaskManager(
            root,
            model=object(),
            agent_factory=lambda model, task: SimpleNamespace(name="假后台任务agent"),
            router=router,
            start_timeout=5,
        )

        real_run = bg.Runner.run

        async def fake_run(agent: Any, prompt: str, **kwargs: Any) -> Any:
            # 模拟 agent 的第一步 start_process：真正启动进程，然后“提前”返回成功
            manager.tasks["bg-01"].start()
            return SimpleNamespace(
                final_output='{"status":"success","summary":"假 agent 说完成了",'
                '"highlights":["x"],"errors":[]}'
            )

        bg.Runner.run = fake_run  # type: ignore[assignment]
        try:

            async def scenario() -> bg.BackgroundResult:
                await manager.launch(
                    "监控测试",
                    _python_command("import time; print('run', flush=True); time.sleep(0.4)"),
                )
                event = await asyncio.wait_for(inbox.get(), timeout=15)
                assert event.kind == "background"
                assert event.result is not None
                return event.result

            result = asyncio.run(scenario())
        finally:
            bg.Runner.run = real_run  # type: ignore[assignment]

        assert result.status == "success"
        assert result.source == "background_agent"
        assert result.summary == "假 agent 说完成了"
        assert manager.active_tasks() == []
        assert (manager.dir / "bg-01-report.md").is_file()


def test_agent_without_start_is_cleaned_up() -> None:
    """agent 没调用 start_process → launch 报错，任务被清理，不卡住主循环。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        manager = bg.BackgroundTaskManager(
            root,
            model=object(),
            agent_factory=lambda model, task: SimpleNamespace(name="不启动的假agent"),
            router=None,
            start_timeout=0.2,
        )

        real_run = bg.Runner.run

        async def fake_run(agent: Any, prompt: str, **kwargs: Any) -> Any:
            return SimpleNamespace(final_output="")

        bg.Runner.run = fake_run  # type: ignore[assignment]
        try:

            async def scenario() -> None:
                try:
                    await manager.launch("不会启动", _python_command("print('x')"))
                except RuntimeError:
                    return
                raise AssertionError("agent 没有启动进程时，launch 应该报错")

            asyncio.run(scenario())
        finally:
            bg.Runner.run = real_run  # type: ignore[assignment]

        assert manager.active_tasks() == []
        assert manager.get("bg-01") is None


# ============================================================
# 四、投递路由：忙排队 / 空闲唤醒
# ============================================================


def test_delivery_router_busy_then_idle() -> None:
    """主循环忙：排队且不打断；一轮结束：立刻按顺序投递；空闲：立即入队。"""
    inbox: asyncio.Queue[bg.InboxEvent] = asyncio.Queue()
    router = bg.DeliveryRouter()
    router.bind_inbox(inbox)

    first = _result("bg-01")
    second = _result("bg-02")

    router.begin_turn()
    router.submit(first)
    router.submit(second)
    assert inbox.empty(), "主循环忙的时候不应打断当前轮"
    assert len(router.pending) == 2

    drained = router.end_turn()
    assert [item.task_id for item in drained] == ["bg-01", "bg-02"]
    assert inbox.qsize() == 2

    event1 = inbox.get_nowait()
    event2 = inbox.get_nowait()
    assert event1.kind == "background" and event1.result is not None
    assert event1.result.task_id == "bg-01"
    assert event2.result is not None and event2.result.task_id == "bg-02"

    # 空闲状态下的完成：直接入队，主循环下一次 await 就会被唤醒
    router.submit(_result("bg-03"))
    assert inbox.qsize() == 1
    idle_event = inbox.get_nowait()
    assert idle_event.result is not None and idle_event.result.task_id == "bg-03"


def test_router_requires_inbox() -> None:
    """没有绑定 inbox 就投递，必须立刻报错，而不是悄悄丢结果。"""
    router = bg.DeliveryRouter()
    try:
        router.submit(_result())
    except RuntimeError:
        pass
    else:
        raise AssertionError("未绑定 inbox 时应报错")


# ============================================================
# 五、入口命令（不加载模型）
# ============================================================


def test_run_session_reset_skips_model() -> None:
    """/reset 只清会话历史，不能读模型配置。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        saved = (
            demo.WORKSPACE,
            demo.BACKGROUND_DIR,
            demo.SCRIPTS_DIR,
            demo.SESSION_DB,
        )
        demo.WORKSPACE = root / "workspace"
        demo.BACKGROUND_DIR = demo.WORKSPACE / "background"
        demo.SCRIPTS_DIR = demo.WORKSPACE / "scripts"
        demo.SESSION_DB = demo.WORKSPACE / "session.db"

        real_config = demo.OpenAIConfig
        real_build_session = demo.build_session
        created_sessions: list[Any] = []
        had_print = "print" in vars(demo)
        real_print = vars(demo).get("print")

        class ExplodingConfig:
            @classmethod
            def from_env(cls):
                raise AssertionError("清空历史不应该加载模型配置")

        def tracking_build_session():
            session = real_build_session()
            created_sessions.append(session)
            return session

        demo.OpenAIConfig = ExplodingConfig  # type: ignore[assignment]
        demo.build_session = tracking_build_session  # type: ignore[assignment]
        demo.print = lambda *args, **kwargs: None  # type: ignore[assignment]
        try:
            code = asyncio.run(demo.run_session("/reset"))
        finally:
            for session in created_sessions:
                session.close()  # SQLite 连接不关，Windows 上临时目录删不掉
            demo.OpenAIConfig = real_config
            demo.build_session = real_build_session
            if had_print:
                demo.print = real_print  # type: ignore[assignment]
            else:
                del demo.print
            demo.WORKSPACE, demo.BACKGROUND_DIR, demo.SCRIPTS_DIR, demo.SESSION_DB = saved

        assert code == 0


# ============================================================
# 六、运行入口
# ============================================================


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    tests = [
        test_normalize_command,
        test_safe_workdir,
        test_extract_json_object,
        test_parse_verdict,
        test_fallback_verdict_and_result,
        test_done_marker_survives_split_chunks,
        test_render_report_and_notification,
        test_save_task_script,
        test_long_task_hint,
        test_launch_process_and_log,
        test_venv_python_pid_matches_child,
        test_pid_alive_bad_and_current_pid,
        test_log_tailer_keeps_partial_line,
        test_read_log_tail_supports_gbk,
        test_background_task_start_and_poll,
        test_manager_finalize_writes_report,
        test_background_agent_starts_and_delivers,
        test_agent_without_start_is_cleaned_up,
        test_delivery_router_busy_then_idle,
        test_router_requires_inbox,
        test_run_session_reset_skips_model,
    ]
    for test in tests:
        test()
        print(f"通过：{test.__name__}")
    print(f"\n全部 {len(tests)} 组离线测试通过（未调用任何模型）。")


if __name__ == "__main__":
    main()
