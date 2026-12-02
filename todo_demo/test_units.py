"""纯函数测试（不调用模型）：检查者 JSON 解析、路径防护、清单渲染、上报内容。

为什么单独测这几块：它们是整条流水线的“判定边界”——
解析错一次，就会把未完成的事项当完成、或者把完成的当未完成；
路径防护漏一次，执行者就能把文件写到 ``workspace/`` 之外；
上报内容拼错一次，规划者拿到的信息就不足以说明“为什么没完成”。

运行：uv run python test_units.py
"""

from __future__ import annotations

import asyncio  # 用假 run_agent 跑一次 execute_item，验证 5 次重试 + 上报
import json  # 检查落盘的验收 JSON 内容
import tempfile  # 造一个临时目录测路径防护与整轮编排，不碰正式 workspace/
from pathlib import Path  # 临时目录路径类型

import main as demo  # 被测模块（本文件与 main.py 同目录，直接 import）


def test_parse_check_ok() -> None:
    """标准回复、带围栏、前后有客套话，都要能解析出 0/1 和细节字段。"""
    ok = demo.parse_check('{"result": 0, "reason": "已产出文件", "problems": [], "remaining": []}')
    assert ok.result == 0 and ok.parsed is True
    assert ok.problems == [] and ok.remaining == []

    bad = demo.parse_check(
        '{"result": 1, "reason": "只写了计划", '
        '"problems": ["02_方案.md 里只有标题，没有对比表"], '
        '"remaining": ["补一张 3 个方案 × 5 个维度的对比表"]}'
    )
    assert bad.result == 1
    assert bad.problems == ["02_方案.md 里只有标题，没有对比表"]
    assert bad.remaining == ["补一张 3 个方案 × 5 个维度的对比表"]

    # 字符串形式的 0/1 也认（模型有时会把数字写成字符串）
    assert demo.parse_check('{"result": "0", "reason": "ok"}').result == 0
    assert demo.parse_check('{"result": "1", "reason": "ng"}').result == 1

    # Markdown 围栏 + 前后夹话
    fenced = '好的，我的判定如下：\n```json\n{"result": 0, "reason": "验收通过"}\n```\n以上。'
    parsed = demo.parse_check(fenced)
    assert parsed.result == 0 and parsed.parsed is True, parsed
    assert parsed.reason == "验收通过"


def test_parse_check_fallback() -> None:
    """解析不出来时一律判未完成（1），并给出至少一条具体问题，绝不静默放行。"""
    for raw in ("", "我认为完成", '{"result": 2}', '{"reason": "没有 result"}', "null", "[]"):
        parsed = demo.parse_check(raw)
        assert parsed.result == 1, raw
        assert parsed.parsed is False, raw
        assert parsed.problems, raw  # 不能一句问题都没有，否则执行者下一轮无从下手

    # 判了 1 却没给 problems/remaining：把 reason 兜底成问题
    only_reason = demo.parse_check('{"result": 1, "reason": "产出不足"}')
    assert only_reason.result == 1
    assert only_reason.problems == ["产出不足"]


def test_feedback_block() -> None:
    """返工说明要同时列出“哪里不对”和“还差什么”，没有细节时退回结论。"""
    check = demo.CheckResult(
        result=1,
        reason="未达标",
        problems=["缺少对比表"],
        remaining=["补 3 个方案的对比", "给出结论"],
    )
    block = check.feedback_block()
    assert "具体问题" in block and "缺少对比表" in block
    assert "还差这些" in block and "补 3 个方案的对比" in block

    bare = demo.CheckResult(result=1, reason="空泛描述")
    assert "空泛描述" in bare.feedback_block()


def test_safe_child() -> None:
    """文件只能落在给定目录内：../ 被抹平，空名/隐藏文件被拒绝。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)

        assert demo.safe_child(root, "01_说明.md") == (root / "01_说明.md").resolve()
        # 路径穿越：只取最后一段，落在 root 里
        assert demo.safe_child(root, "../../evil.md") == (root / "evil.md").resolve()

        for bad in ("", "   ", ".", "..", ".hidden"):
            try:
                demo.safe_child(root, bad)
            except ValueError:
                continue
            raise AssertionError(f"{bad!r} 应该被拒绝")


def test_todolist_render() -> None:
    """清单渲染：标题、序号、验收标准都要出现，且一项一行复选框。"""
    store = demo.TodoListStore("给博客加上评论功能")
    store.items = [
        demo.TodoItem(index=1, title="确定评论方案", detail="列出 2 种方案并给出取舍"),
        demo.TodoItem(index=2, title="接入评论组件", detail="组件可用且无报错"),
    ]
    text = store.render()

    assert text.startswith("# 待办清单：给博客加上评论功能")
    assert "共 2 项" in text
    assert "- [ ] 1. 确定评论方案" in text
    assert "  验收标准：组件可用且无报错" in text


def test_truncate() -> None:
    """超长文本截断并标注原文长度，短文本原样返回。"""
    assert demo.truncate("短的", 10) == "短的"

    long_text = "字" * 50
    cut = demo.truncate(long_text, 20)
    assert cut.startswith("字" * 20)
    assert "已截断" in cut and "50" in cut


def test_attempt_limit() -> None:
    """重试上限按需求定为 5 次。"""
    assert demo.MAX_ATTEMPTS == 5


def _blocked_outcome() -> demo.ItemOutcome:
    """造一个“5 次都没过”的结果，供上报/汇总相关的测试复用。"""
    item = demo.TodoItem(index=1, title="写需求文档", detail="覆盖 3 个功能点")
    outcome = demo.ItemOutcome(item=item, status="blocked", attempts=5)
    for round_no in range(1, 6):
        outcome.summaries.append(f"第 {round_no} 轮：我只写了标题。")
        outcome.checks.append(
            demo.CheckResult(
                result=1,
                reason="没覆盖功能点",
                problems=[f"缺少第 {round_no} 个功能点的描述"],
                remaining=[f"补第 {round_no} 个功能点的验收例子"],
            )
        )
    return outcome


def test_escalation_prompt() -> None:
    """上报给规划者的消息必须带：每轮检查意见、执行者最后的总结、验收标准。"""
    outcome = _blocked_outcome()
    prompt = demo.escalation_prompt("做一个博客", outcome)

    assert "执行 5 次" in prompt
    assert "验收标准：覆盖 3 个功能点" in prompt
    assert "缺少第 5 个功能点的描述" in prompt
    assert "第 5 轮：我只写了标题。" in prompt


def test_summary_prompt_shows_failures() -> None:
    """汇总提示里必须如实带上“未完成”、逐轮问题和上报交代，不能凭印象总结。"""
    outcome = _blocked_outcome()
    outcome.escalation = "这一项当初拆得太宽，需要先确认功能边界。"

    prompt = demo.summary_prompt("做一个博客", [outcome])
    assert "共 1 项，完成 0 项" in prompt
    assert "第 5 轮未通过" in prompt
    assert "缺少第 5 个功能点的描述" in prompt
    assert "这一项当初拆得太宽" in prompt


def test_retry_then_escalate() -> None:
    """5 次都不过：不再重试、上报规划者、交代进入汇总，且每轮都拿到具体问题。

    用假的 ``run_agent`` 替掉真实模型调用：这里要验的是编排逻辑（重试次数、
    结构化返工、上报、落盘），不是模型说了什么，所以不需要花一次 API 调用。
    """

    class FakeAgent:
        def __init__(self, name: str) -> None:
            self.name = name

    class FakeRun:
        def __init__(self, text: str) -> None:
            self.final_output = text

    seen: list[tuple[str, str]] = []

    async def fake_run_agent(agent, prompt, turns, timeout=None):
        seen.append((agent.name, prompt))
        if agent.name == "规划者":  # 只有上报那一次，会走到这里
            return FakeRun("这一项当初拆得太宽，建议先确认数据口径。")
        if agent.name == "检查者":
            return FakeRun(
                json.dumps(
                    {"result": 1, "reason": "没覆盖验收标准", "problems": ["缺少对比表"], "remaining": ["补对比表"]},
                    ensure_ascii=False,
                )
            )
        return FakeRun("我只写了标题，没有产出。")  # 执行者

    with tempfile.TemporaryDirectory() as tmp:
        ws = Path(tmp) / "ws"
        saved = (demo.WORKSPACE, demo.STEPS_DIR, demo.CHECKS_DIR, demo.TODOLIST_FILE)
        demo.WORKSPACE, demo.STEPS_DIR, demo.CHECKS_DIR, demo.TODOLIST_FILE = (
            ws,
            ws / "steps",
            ws / "checks",
            ws / "todolist.md",
        )
        demo.reset_workspace()

        real_run_agent, real_log = demo.run_agent, demo.log
        demo.run_agent = fake_run_agent
        demo.log = lambda role, message: None  # 测试里不打时间线，保持输出干净
        try:
            item = demo.TodoItem(index=1, title="写需求文档", detail="覆盖 3 个功能点")
            outcome = asyncio.run(
                demo.execute_item(
                    None,
                    FakeAgent("执行者"),
                    FakeAgent("检查者"),
                    FakeAgent("规划者"),
                    "做一个博客",
                    item,
                    1,
                )
            )
        finally:
            demo.run_agent, demo.log = real_run_agent, real_log
            demo.WORKSPACE, demo.STEPS_DIR, demo.CHECKS_DIR, demo.TODOLIST_FILE = saved

        # 1) 用满 5 次才停，状态是 blocked（不是 done，也不是静默丢弃）
        assert demo.MAX_ATTEMPTS == 5
        assert outcome.status == "blocked" and outcome.attempts == 5
        assert len(outcome.checks) == 5

        # 2) 每次验收都落了一份 JSON，最后一份带着 problems
        records = sorted((ws / "checks").iterdir())
        assert len(records) == 5, records
        last = json.loads(records[-1].read_text(encoding="utf-8"))
        assert last["result"] == 1 and last["problems"] == ["缺少对比表"]

        # 3) 执行者第 2 轮起拿到的是结构化返工数据，而不是一句“再改改”
        worker_prompts = [prompt for name, prompt in seen if name == "执行者"]
        assert len(worker_prompts) == 5
        assert "缺少对比表" in worker_prompts[1] and "补对比表" in worker_prompts[1]

        # 4) 上报规划者的消息带上了次数与逐轮问题；它写的交代留在 outcome 上
        planner_prompts = [prompt for name, prompt in seen if name == "规划者"]
        assert len(planner_prompts) == 1
        assert "执行 5 次" in planner_prompts[0]
        assert "缺少对比表" in planner_prompts[0]
        assert outcome.escalation.startswith("这一项当初拆得太宽")


def test_worker_error_counts_as_attempt() -> None:
    """执行者超时只算“这一次尝试失败”：记一条 JSON、下一轮重跑，不中断整轮。"""

    class FakeAgent:
        def __init__(self, name: str) -> None:
            self.name = name

    class FakeRun:
        def __init__(self, text: str) -> None:
            self.final_output = text

    worker_calls = {"n": 0}

    async def flaky_run_agent(agent, prompt, turns, timeout=None):
        if agent.name == "执行者":
            worker_calls["n"] += 1
            if worker_calls["n"] == 1:
                raise RuntimeError("agent「执行者」超时（>240s）")
            return FakeRun("这次我写完了。")
        return FakeRun('{"result": 0, "reason": "已覆盖验收标准"}')

    with tempfile.TemporaryDirectory() as tmp:
        ws = Path(tmp) / "ws"
        saved = (demo.WORKSPACE, demo.STEPS_DIR, demo.CHECKS_DIR, demo.TODOLIST_FILE)
        demo.WORKSPACE, demo.STEPS_DIR, demo.CHECKS_DIR, demo.TODOLIST_FILE = (
            ws,
            ws / "steps",
            ws / "checks",
            ws / "todolist.md",
        )
        demo.reset_workspace()

        real_run_agent, real_log = demo.run_agent, demo.log
        demo.run_agent = flaky_run_agent
        demo.log = lambda role, message: None
        try:
            item = demo.TodoItem(index=1, title="写演示大纲", detail="覆盖 5 个章节")
            outcome = asyncio.run(
                demo.execute_item(None, FakeAgent("执行者"), FakeAgent("检查者"), FakeAgent("规划者"), "做一个演示", item, 1)
            )
        finally:
            demo.run_agent, demo.log = real_run_agent, real_log
            demo.WORKSPACE, demo.STEPS_DIR, demo.CHECKS_DIR, demo.TODOLIST_FILE = saved

        # 第 1 次超时 → 记一条失败（parsed=False，理由带“超时”），第 2 次通过
        assert outcome.done and outcome.attempts == 2
        assert outcome.checks[0].result == 1 and outcome.checks[0].parsed is False
        assert "超时" in outcome.checks[0].reason
        assert outcome.checks[1].result == 0

        first = json.loads((ws / "checks" / "01_attempt1.json").read_text(encoding="utf-8"))
        assert first["result"] == 1 and first["files"] == []


def main() -> None:
    # 与 main.py 一致：Windows 控制台默认 GBK，中文输出先统一成 UTF-8
    import sys

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    tests = [
        test_parse_check_ok,
        test_parse_check_fallback,
        test_feedback_block,
        test_safe_child,
        test_todolist_render,
        test_truncate,
        test_attempt_limit,
        test_escalation_prompt,
        test_summary_prompt_shows_failures,
        test_retry_then_escalate,
        test_worker_error_counts_as_attempt,
    ]
    for test in tests:
        test()
        print(f"通过：{test.__name__}")
    print(f"\n全部 {len(tests)} 组纯函数测试通过（未调用任何模型）。")


if __name__ == "__main__":
    main()
