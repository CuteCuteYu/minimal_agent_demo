"""纯函数 + 编排测试（不调用模型）：阈值、切分、估算、压缩与兜底。

为什么单独测这几块：它们是“上下文满了自动压缩”这套东西的判定边界——

* 触发线算错一次，要么该压不压（下一轮直接 400），要么每轮都压（白花钱）；
* 切分切错一次，保留下来的历史会以 ``function_call_output`` 开头，下一次请求直接报错；
* 替换历史写错一次，模型要么丢记忆、要么上下文没变小；
* 兜底路径没测过，压缩 agent 一挂整个 loop 就卡在“永远超线”的状态。

运行：uv run python test_units.py
"""

from __future__ import annotations

import asyncio  # 用假 run_agent / 假 session 跑 check_context
import os  # 验证环境变量覆盖阈值
import tempfile  # 造临时目录，不碰正式的 workspace/
from pathlib import Path  # 临时路径类型

import main as demo  # 被测模块（本文件与 main.py 同目录，直接 import）


# ------------------------------------------------------------
# 构造 session item 的小工具：形状与 SDK / chat_completions 落盘的一致
# ------------------------------------------------------------


def user(text: str) -> dict:
    return {"role": "user", "content": text}


def assistant(text: str) -> dict:
    return {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}


def tool_call(arguments: str, name: str = "write_file") -> dict:
    return {"type": "function_call", "call_id": "call_1", "name": name, "arguments": arguments}


def tool_output(text: str) -> dict:
    return {"type": "function_call_output", "call_id": "call_1", "output": text}


def reasoning(text: str) -> dict:
    return {"type": "reasoning", "summary": [{"type": "summary_text", "text": text}]}


SUMMARY_BODY = (
    "- 用户的目标与约束：整理会议纪要，只要结论和行动项\n"
    "- 已完成的事：写了 01_纪要.md，补了负责人\n"
    "- 关键事实：负责人是张三，截止周四\n"
    "- 用户的偏好：不要写客套话\n"
    "- 未完成：等用户确认时间\n"
    "- 产出文件：workspace/files/01_纪要.md"
)


class FakeAgent:
    """只带一个 name 的假 agent，供假 ``run_agent`` 区分角色。"""

    def __init__(self, name: str) -> None:
        self.name = name
        self.model = None


class FakeRun:
    """假 Runner 返回值，只用到 ``final_output``。"""

    def __init__(self, text: str) -> None:
        self.final_output = text


class FakeSession:
    """最小的 Session 实现：内存里一个 list，够 ``check_context`` 用。"""

    def __init__(self, items: list | None = None) -> None:
        self.items = list(items or [])
        self.cleared = 0
        self.session_id = "fake"
        self.session_settings = None

    async def get_items(self, limit: int | None = None):
        return list(self.items) if limit is None else self.items[-limit:]

    async def add_items(self, items):
        self.items.extend(items)

    async def pop_item(self):
        return self.items.pop() if self.items else None

    async def clear_session(self) -> None:
        self.cleared += 1
        self.items.clear()


def _patch_paths(tmp: Path):
    """把全局路径换到临时目录，返回恢复用的旧值。"""
    saved = (demo.WORKSPACE, demo.FILES_DIR, demo.CONTEXT_DIR)
    demo.WORKSPACE = tmp / "workspace"
    demo.FILES_DIR = demo.WORKSPACE / "files"
    demo.CONTEXT_DIR = demo.WORKSPACE / "context"
    return saved


def _restore_paths(saved) -> None:
    demo.WORKSPACE, demo.FILES_DIR, demo.CONTEXT_DIR = saved


_POLICY_ENV = (
    "CONTEXT_WINDOW_TOKENS",
    "CONTEXT_TRIGGER_RATIO",
    "CONTEXT_TRIGGER_TOKENS",
    "CONTEXT_KEEP_RECENT_ITEMS",
    "CONTEXT_KEEP_RECENT_TOKENS",
)


def _policy_with_env(**env):
    """在“只有这些 CONTEXT_* 变量”的环境下构造 policy，结束后恢复原环境。"""
    saved = {key: os.environ.pop(key, None) for key in _POLICY_ENV}
    try:
        os.environ.update({key: str(value) for key, value in env.items()})
        return demo.CompactionPolicy.from_env()
    finally:
        for key in _POLICY_ENV:
            os.environ.pop(key, None)
        for key, value in saved.items():
            if value is not None:
                os.environ[key] = value


# ------------------------------------------------------------
# 一、阈值与估算
# ------------------------------------------------------------


def test_policy_defaults_and_override() -> None:
    """默认 144k × 90% = 129,600；环境变量可以调小窗口，方便演示。"""
    policy = _policy_with_env()
    assert policy.window_tokens == 144_000
    assert policy.trigger_tokens == 129_600
    assert policy.compact_input_tokens == int(144_000 * demo.COMPACT_INPUT_RATIO)

    small = _policy_with_env(CONTEXT_WINDOW_TOKENS=6000)
    assert small.window_tokens == 6000 and small.trigger_tokens == 5400

    absolute = _policy_with_env(CONTEXT_TRIGGER_TOKENS=500)
    assert absolute.trigger_tokens == 500

    # 写错的配置回落到默认值，而不是让启动失败
    broken = _policy_with_env(CONTEXT_WINDOW_TOKENS="abc", CONTEXT_TRIGGER_RATIO="2")
    assert broken.window_tokens == demo.DEFAULT_WINDOW_TOKENS
    assert broken.trigger_ratio == demo.DEFAULT_TRIGGER_RATIO


def test_estimate_tokens_cjk_vs_ascii() -> None:
    """中文按 1 字符 1 token，英文/代码按 4 字符 1 token。"""
    assert demo.estimate_tokens("") == 0
    assert demo.estimate_tokens("你好世界") == 4
    assert demo.estimate_tokens("a" * 100) == 25
    assert demo.estimate_tokens("中" * 100) == 100
    # 中英混排：中文 4 + 英文 11 字符 → 4 + 3
    assert demo.estimate_tokens("你好世界hello world") == 7

    items = [user("你好世界"), assistant("hello world")]
    assert demo.estimate_history_tokens(items) == (
        demo.PROMPT_OVERHEAD_TOKENS
        + demo.estimate_item_tokens(items[0])
        + demo.estimate_item_tokens(items[1])
    )


def test_gauge_takes_max_of_measured_and_estimate() -> None:
    """实测优先；两者取大，估算兜底网关不报 usage 的情况。"""
    policy = _policy_with_env()
    items = [user("第一件事"), assistant("做完了")]

    measured = demo.gauge_context(items, 130_000, policy)
    assert measured.measured == 130_000
    assert measured.tokens == 130_000  # 实测远大于估算，听实测的

    no_usage = demo.gauge_context(items, 0, policy)
    assert no_usage.measured == 0
    assert no_usage.estimated > 0
    assert no_usage.tokens == no_usage.estimated

    # 估算比实测大时取估算（中文按 1 字符 1 token，偏保守）
    conservative = demo.gauge_context([user("字" * 5_000)], 100, policy)
    assert conservative.tokens == conservative.estimated > 100

    text = measured.describe(policy)
    assert "触发线" in text and "129,600" in text and "实测" in text
    assert "网关未返回用量" in no_usage.describe(policy)


def test_turn_result_projects_next_input() -> None:
    """下一轮的上下文 ≈ 最后一次请求的输入 + 这次新产出的输出。"""
    turn = demo.TurnResult(
        output="好的",
        requests=3,
        max_input_tokens=1_000,
        last_input_tokens=800,
        last_output_tokens=150,
    )
    assert turn.measured_tokens == 1_000

    single = demo.TurnResult("好的", 1, 800, 800, 150)
    assert single.measured_tokens == 950  # 没有中间步时，就是 input + output


def test_watcher_tracks_usage_and_crossing() -> None:
    """on_llm_end 每次记用量：取最大输入、留最后一次输出、到线打标记。"""

    class FakeUsage:
        def __init__(self, input_tokens: int, output_tokens: int) -> None:
            self.input_tokens = input_tokens
            self.output_tokens = output_tokens

    class FakeResponse:
        def __init__(self, input_tokens: int, output_tokens: int) -> None:
            self.usage = FakeUsage(input_tokens, output_tokens)

    policy = demo.CompactionPolicy(window_tokens=1_000)  # 触发线 900
    watcher = demo.ContextWatcher(policy)

    asyncio.run(watcher.on_llm_end(None, None, FakeResponse(500, 100)))
    assert watcher.crossed is False
    asyncio.run(watcher.on_llm_end(None, None, FakeResponse(850, 120)))
    assert watcher.requests == 2
    assert watcher.max_input_tokens == 850
    assert (watcher.last_input_tokens, watcher.last_output_tokens) == (850, 120)
    assert watcher.crossed is True  # 850 + 120 >= 900

    # 网关不报 usage：什么都不记，但也不会崩
    empty = demo.ContextWatcher(policy)
    asyncio.run(empty.on_llm_end(None, None, type("NoUsage", (), {"usage": None})()))
    assert empty.requests == 0 and empty.max_input_tokens == 0


# ------------------------------------------------------------
# 二、会话历史的渲染与切分
# ------------------------------------------------------------


def test_render_transcript_skips_reasoning() -> None:
    """思考过程不喂给压缩 agent；用户话、工具调用、工具结果都要在。"""
    items = [
        user("第一件事：整理会议纪要"),
        reasoning("我需要先读文件，再写纪要……"),
        assistant("好的，我来整理。"),
        tool_call('{"filename":"01_纪要.md"}'),
        tool_output("已写入 workspace/files/01_纪要.md（120 字符）"),
    ]
    transcript = demo.render_transcript(items)

    assert demo.render_item(items[1]) is None
    assert "第一件事" in transcript
    assert "[工具调用] write_file" in transcript
    assert "[工具结果] 已写入 workspace/files/01_纪要.md" in transcript
    assert "我需要先读文件" not in transcript
    assert transcript.count("### 消息") == 4  # reasoning 那条不占编号

    long_text = demo.render_item(user("字" * 100), 20)
    assert "已截断" in long_text and len(long_text) < 100


def test_split_history_starts_at_user_message() -> None:
    """切点必须落在用户消息上：工具调用和它的输出不能被拆开。"""
    items = [
        user("第一件事"),
        assistant("开始"),
        tool_call('{"a":1}'),
        tool_output("结果"),
        assistant("第一件事完成"),
        user("第二件事"),
        assistant("第二件事完成"),
    ]

    older, recent = demo.split_history(items, keep_recent_items=2)
    assert len(items) == 7
    assert older + recent == items
    assert recent[0]["role"] == "user"  # 落在第 6 条上
    assert recent[0]["content"] == "第二件事"
    assert len(recent) == 2 and len(older) == 5

    # 切点候选正好是 function_call_output：要一路往回挪到用户消息
    tricky = [
        user("第一件事"),
        assistant("开始"),
        tool_call('{"a":1}'),
        tool_output("结果"),
        assistant("完成"),
        user("第二件事"),
        assistant("开始"),
        tool_call('{"b":2}'),
        tool_output("结果2"),
        assistant("完成2"),
    ]
    older, recent = demo.split_history(tricky, keep_recent_items=2)
    assert older + recent == tricky
    assert recent[0]["role"] == "user"
    assert recent[0]["content"] == "第二件事"
    assert not recent[0].get("type")


def test_split_history_noop_when_short() -> None:
    """历史本来就比保留条数少：不压缩。"""
    items = [user("一件事"), assistant("做完了")]
    assert demo.split_history(items, keep_recent_items=6) == ([], items)
    assert demo.split_history(items, keep_recent_items=0) == (items, [])


def test_split_leading_summary() -> None:
    """上一版摘要单独拿出来：它必须无条件带进下一版，不能被裁掉。"""
    summary_item = demo.build_compression_item(
        version=1,
        covered=10,
        kept=2,
        summary=SUMMARY_BODY,
        transcript_name="transcript-01.md",
    )
    items = [summary_item, user("新的一轮"), assistant("做完了")]

    previous, body = demo.split_leading_summary(items)
    assert demo._is_summary_item(summary_item)
    assert SUMMARY_BODY in previous
    assert body == items[1:]

    assert demo.split_leading_summary(items[1:]) == ("", items[1:])


def test_shorten_item_keeps_tool_arguments() -> None:
    """只截纯文本：工具调用参数是 JSON，截断会让下一次请求直接报错。"""
    call = tool_call('{"filename":"01.md","content":"' + "x" * 5_000 + '"}')
    output = tool_output("字" * 5_000)
    text = user("字" * 5_000)

    shrunk_call = demo.shorten_item(call, 100)
    assert shrunk_call is call or shrunk_call == call  # 原样返回

    shrunk_output = demo.shorten_item(output, 100)
    assert len(shrunk_output["output"]) < 5_000
    assert "已截断" in shrunk_output["output"]

    shrunk_text = demo.shorten_item(text, 100)
    assert len(shrunk_text["content"]) < 5_000 and "已截断" in shrunk_text["content"]

    shrunk_parts = demo.shorten_item(assistant("字" * 5_000), 100)
    assert "已截断" in shrunk_parts["content"][0]["text"]


def test_fit_items_truncates_long_text_only() -> None:
    """预算不够时先截最长的那条，工具调用参数和 reasoning 不动。"""
    arguments = '{"filename":"01_周报.md"}'
    items = [
        user("请把这份数据整理成周报"),
        tool_call(arguments),
        reasoning("先算一下总数……"),
        tool_output("字" * 20_000),
    ]
    fitted = demo.fit_items(items, budget_tokens=600)

    assert fitted, "至少要留下摘要之外的一些消息"
    assert demo.estimate_history_tokens(fitted, overhead=0) <= 600
    calls = [item for item in fitted if item.get("type") == "function_call"]
    assert calls and calls[0]["arguments"] == arguments
    outputs = [item for item in fitted if item.get("type") == "function_call_output"]
    assert not outputs or len(outputs[0]["output"]) < 20_000


def test_fit_items_drops_whole_groups() -> None:
    """实在装不下就整组丢，丢完开头仍是用户消息（不会留下孤立的工具结果）。"""
    items = [
        user("第一件事"),
        tool_output("字" * 3_000),
        user("第二件事"),
        tool_output("字" * 3_000),
        user("第三件事"),
        tool_output("字" * 3_000),
    ]
    fitted = demo.fit_items(items, budget_tokens=50, keep_min_items=0)

    assert demo.estimate_history_tokens(fitted, overhead=0) <= 50 or fitted == []
    if fitted:
        assert fitted[0]["role"] == "user"


# ------------------------------------------------------------
# 三、提示词、输出清理与兜底
# ------------------------------------------------------------


def test_compaction_prompt_has_material_and_rules() -> None:
    """压缩 agent 必须拿到：旧对话、上一版摘要、六节输出要求。"""
    prompt = demo.compaction_prompt(
        transcript="### 消息 1\n[user] 帮我整理会议纪要",
        previous_summary="- 用户的目标与约束：整理纪要",
        covered=12,
        tokens=45_000,
        omitted=0,
        version=2,
    )
    assert "帮我整理会议纪要" in prompt
    assert "上一版摘要（第 1 次压缩" in prompt
    assert "整理纪要" in prompt
    assert "1. 用户的目标与约束" in prompt
    assert "4. 用户的偏好与纠正" in prompt
    assert str(demo.MAX_SUMMARY_CHARS) in prompt
    assert "不要代码围栏" in prompt
    assert "第一次压缩" not in prompt

    first = demo.compaction_prompt(
        transcript="### 消息 1\n[user] 你好",
        previous_summary="",
        covered=1,
        tokens=10,
        omitted=3,
        version=1,
    )
    assert "（空：这是第一次压缩）" in first
    assert "最旧的 3 条已经先省略" in first


def test_clean_summary_strips_and_rejects() -> None:
    """模型自己加的围栏、标题要去掉；太短（“好的”）按失败处理。"""
    body = "- 用户的目标：写周报\n" * 8
    raw = "```markdown\n# 摘要\n\n" + body + "```"
    cleaned = demo.clean_compaction_summary(raw)
    assert cleaned.startswith("- 用户的目标")
    assert "```" not in cleaned and "# 摘要" not in cleaned

    assert demo.clean_compaction_summary("") == ""
    assert demo.clean_compaction_summary("好的，我来帮你总结一下。") == ""

    long_text = demo.clean_compaction_summary("- 事实\n" * 2_000)
    assert "已截断" in long_text
    assert len(long_text) <= demo.MAX_SUMMARY_CHARS + 40


def test_fallback_summary_is_useful() -> None:
    """压缩 agent 失败时，兜底摘要至少要说清：谁提过什么、原文在哪。"""
    items = [
        user("帮我写周报，重点写数据看板"),
        assistant("已经写好 workspace/files/01_周报.md。"),
        tool_call('{"filename":"01_周报.md"}'),
        tool_output("已写入 workspace/files/01_周报.md"),
    ]
    fallback = demo.fallback_compaction_summary(items, "RuntimeError: 压缩 agent 本地超时", "transcript-01.md")

    assert "写周报" in fallback
    assert "自动摘录" in fallback
    assert "RuntimeError" in fallback
    assert "transcript-01.md" in fallback
    assert demo.estimate_tokens(fallback) < 1_000


def test_build_compression_item() -> None:
    """替换历史的那条消息：role=user、能被识别成摘要、写明版本和归档位置。"""
    item = demo.build_compression_item(
        version=2,
        covered=30,
        kept=4,
        summary=SUMMARY_BODY,
        transcript_name="transcript-02.md",
    )
    assert item["role"] == "user"
    assert item["content"].startswith(demo.SUMMARY_PREFIX)
    assert "第 2 次" in item["content"]
    assert "覆盖 30 条" in item["content"]
    assert "transcript-02.md" in item["content"]
    assert SUMMARY_BODY in item["content"]
    assert demo._is_summary_item(item)


# ------------------------------------------------------------
# 四、编排：什么时候压、压完历史长什么样
# ------------------------------------------------------------


def test_apply_compaction_replaces_history() -> None:
    """压缩真正的落点是：清空 session，再写回“摘要 + 最近几条”。"""
    session = FakeSession([user(f"第 {index} 件事") for index in range(10)])
    summary_item = demo.build_compression_item(
        version=1, covered=8, kept=2, summary=SUMMARY_BODY, transcript_name="transcript-01.md"
    )
    recent = [user("最近一件"), assistant("做完了")]

    asyncio.run(demo.apply_compaction(session, summary_item, recent))

    assert session.cleared == 1
    assert session.items == [summary_item, *recent]


def test_check_context_skips_below_trigger() -> None:
    """没到线就什么都不做：不调压缩 agent、不动历史。"""

    async def exploding_run_agent(*args, **kwargs):
        raise AssertionError("没到触发线不应该启动压缩 agent")

    policy = demo.CompactionPolicy(window_tokens=4_000)
    session = FakeSession([user("第一件事"), assistant("做完了")])
    real_run_agent, real_log = demo.run_agent, demo.log
    demo.run_agent = exploding_run_agent
    demo.log = lambda role, message: None
    try:
        outcome = asyncio.run(
            demo.check_context(session, policy, FakeAgent("压缩agent"), measured_tokens=100)
        )
    finally:
        demo.run_agent, demo.log = real_run_agent, real_log

    assert outcome is None
    assert session.cleared == 0
    assert len(session.items) == 2


def test_check_context_compresses_near_limit() -> None:
    """到线就压缩：旧历史交给压缩 agent，历史被换成“摘要 + 最近几条”。"""
    prompts: list[str] = []

    async def fake_run_agent(agent, prompt, turns, *, hooks=None, session=None, timeout=None):
        prompts.append(prompt)
        return FakeRun(SUMMARY_BODY)

    items = [
        user("第一件事：整理会议纪要"),
        assistant("好的，我来整理。"),
        user("第二件事：补行动项"),
        tool_call('{"filename":"01_纪要.md"}'),
        tool_output("已写入 workspace/files/01_纪要.md（120 字符）"),
        assistant("补好了。"),
        user("第三件事：把行动项发给张三"),
        assistant("已经整理成邮件草稿。"),
    ]
    policy = demo.CompactionPolicy(window_tokens=4_000)  # 触发线 3600
    session = FakeSession(items)

    with tempfile.TemporaryDirectory() as tmp:
        saved = _patch_paths(Path(tmp))
        real_run_agent, real_log = demo.run_agent, demo.log
        demo.run_agent = fake_run_agent
        demo.log = lambda role, message: None
        try:
            result = asyncio.run(
                demo.check_context(session, policy, FakeAgent("压缩agent"), measured_tokens=9_000)
            )
            audit = (demo.CONTEXT_DIR / "compact-01.md").read_text(encoding="utf-8")
            transcript = (demo.CONTEXT_DIR / "transcript-01.md").read_text(encoding="utf-8")
        finally:
            demo.run_agent, demo.log = real_run_agent, real_log
            _restore_paths(saved)

        assert result is not None
        assert result.version == 1
        assert result.used_fallback is False
        assert result.before_items == len(items) and result.after_items < len(items)
        assert result.after_tokens < result.before_tokens
        assert result.kept <= policy.keep_recent_items

        # 会话历史真的被换掉了：第一条是摘要，长度可控
        assert session.cleared == 1
        assert demo._is_summary_item(session.items[0])
        assert demo.estimate_history_tokens(session.items) < policy.trigger_tokens

        # 压缩 agent 拿到的是被换掉的那部分（含用户原话），不是全部历史
        assert len(prompts) == 1
        assert "第一件事：整理会议纪要" in prompts[0]
        assert "第三件事：把行动项发给张三" not in prompts[0]  # 最近几条原样保留，不进摘要
        assert "1. 用户的目标与约束" in prompts[0]
        assert "这是第一次压缩" in prompts[0]

        # 审计 + 原文归档都落了盘
        assert "上下文压缩 #1" in audit and SUMMARY_BODY in audit
        assert "第一件事：整理会议纪要" in transcript
        assert "transcript-01.md" in demo.build_compression_item(
            version=1, covered=1, kept=1, summary=SUMMARY_BODY, transcript_name="transcript-01.md"
        )["content"]


def test_second_compaction_merges_previous_summary() -> None:
    """第二次压缩要把上一版摘要带上，版本号递增，归档不覆盖。"""
    prompts: list[str] = []

    async def fake_run_agent(agent, prompt, turns, *, hooks=None, session=None, timeout=None):
        prompts.append(prompt)
        return FakeRun(SUMMARY_BODY)

    policy = demo.CompactionPolicy(window_tokens=4_000)
    items = []
    for index in range(4):
        items += [user(f"第 {index + 1} 件事：写点东西"), assistant(f"第 {index + 1} 件事做完了")]
    session = FakeSession(items)

    with tempfile.TemporaryDirectory() as tmp:
        saved = _patch_paths(Path(tmp))
        real_run_agent, real_log = demo.run_agent, demo.log
        demo.run_agent = fake_run_agent
        demo.log = lambda role, message: None
        try:
            first = asyncio.run(
                demo.check_context(session, policy, FakeAgent("压缩agent"), measured_tokens=9_000)
            )
            # 压缩完继续对话：再来一轮，历史很快又会到线
            session.items.extend([user("第五件事：接着上次的做"), assistant("好的，接着做")])
            second = asyncio.run(
                demo.check_context(session, policy, FakeAgent("压缩agent"), measured_tokens=9_000)
            )
            files = sorted(path.name for path in demo.CONTEXT_DIR.glob("*.md"))
        finally:
            demo.run_agent, demo.log = real_run_agent, real_log
            _restore_paths(saved)

        assert first is not None and first.version == 1
        assert second is not None and second.version == 2
        assert "上一版摘要（第 1 次压缩" in prompts[1]
        assert SUMMARY_BODY in prompts[1]  # 第一版摘要原样带进第二版
        assert "第 2 件事" in prompts[1]  # 这次新压掉的旧对话
        assert "第五件事" not in prompts[1]  # 最近几条原样保留，不进摘要
        assert files == ["compact-01.md", "compact-02.md", "transcript-01.md", "transcript-02.md"]
        assert demo._is_summary_item(session.items[0])
        assert "第 2 次" in session.items[0]["content"]


def test_compaction_covers_current_turn_when_only_it_is_oversized() -> None:
    """旧历史只剩上一版摘要、撑爆窗口的是这一轮自己：连这一轮一起压，别空转。"""
    prompts: list[str] = []

    async def fake_run_agent(agent, prompt, turns, *, hooks=None, session=None, timeout=None):
        prompts.append(prompt)
        return FakeRun(SUMMARY_BODY)

    policy = demo.CompactionPolicy(window_tokens=4_000, keep_recent_items=2)
    previous = demo.build_compression_item(
        version=1,
        covered=3,
        kept=0,
        summary="- 用户的目标与约束：整理会议纪要",
        transcript_name="transcript-01.md",
    )
    items = [
        previous,
        user("这一轮的问题：把行动项发给张三"),
        reasoning("先看看有没有归档……"),
        assistant("这一轮的回答：已经整理成邮件草稿。"),
    ]
    session = FakeSession(items)

    with tempfile.TemporaryDirectory() as tmp:
        saved = _patch_paths(Path(tmp))
        real_run_agent, real_log = demo.run_agent, demo.log
        demo.run_agent = fake_run_agent
        demo.log = lambda role, message: None
        try:
            result = asyncio.run(
                demo.check_context(session, policy, FakeAgent("压缩agent"), measured_tokens=9_000)
            )
        finally:
            demo.run_agent, demo.log = real_run_agent, real_log
            _restore_paths(saved)

    assert result is not None
    assert result.covered == 3  # 这一轮的 3 条也被压进摘要，而不是空转一次
    assert "这一轮的问题" in prompts[0]
    assert "这一轮的回答" in prompts[0]
    assert "先看看有没有归档" not in prompts[0]  # reasoning 不进摘要
    assert "整理会议纪要" in prompts[0]  # 上一版摘要仍然带上了
    assert demo._is_summary_item(session.items[0])
    assert len(session.items) == 1  # 没有可原样保留的（recent 全被压掉）


def test_compression_agent_failure_falls_back() -> None:
    """压缩 agent 挂了不阻断 loop：写兜底摘要，历史照样变短。"""

    async def failing_run_agent(*args, **kwargs):
        raise RuntimeError("压缩 agent 本地超时")

    policy = demo.CompactionPolicy(window_tokens=4_000)
    items = []
    for index in range(4):
        items += [user(f"第 {index} 件事：写点东西"), assistant("做完了")]
    session = FakeSession(items)

    with tempfile.TemporaryDirectory() as tmp:
        saved = _patch_paths(Path(tmp))
        real_run_agent, real_log = demo.run_agent, demo.log
        demo.run_agent = failing_run_agent
        demo.log = lambda role, message: None
        try:
            result = asyncio.run(
                demo.check_context(session, policy, FakeAgent("压缩agent"), measured_tokens=9_000)
            )
            audit = (demo.CONTEXT_DIR / "compact-01.md").read_text(encoding="utf-8")
        finally:
            demo.run_agent, demo.log = real_run_agent, real_log
            _restore_paths(saved)

        assert result is not None and result.used_fallback is True
        assert "自动摘录" in session.items[0]["content"]
        assert "压缩 agent 本地超时" in session.items[0]["content"]
        assert "确定性兜底" in audit
        assert demo.estimate_history_tokens(session.items) < policy.trigger_tokens


# ------------------------------------------------------------
# 五、SDK 会话存储：跨进程还能读到历史（压缩依赖它）
# ------------------------------------------------------------


def test_sqlite_session_roundtrip() -> None:
    """SQLiteSession 落盘 / 读回 / 清空，和我们要用的方式一致。"""

    async def scenario(db_path: Path):
        session = demo.SQLiteSession("context-demo", db_path=db_path)
        await session.add_items([user("第一件事"), assistant("做完了")])
        first = await session.get_items()
        session.close()

        again = demo.SQLiteSession("context-demo", db_path=db_path)
        second = await again.get_items()
        await again.clear_session()
        empty = await again.get_items()
        again.close()
        return first, second, empty

    with tempfile.TemporaryDirectory() as tmp:
        first, second, empty = asyncio.run(scenario(Path(tmp) / "session.db"))

    assert first == second
    assert [demo.render_item(item) for item in second] == [
        "[user] 第一件事",
        "[assistant] 做完了",
    ]
    assert empty == []


def test_search_archive_text() -> None:
    """压缩是有损的，但原文归档能按关键词查回来。"""
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        (directory / "transcript-01.md").write_text(
            "# 已压缩对话全文\n\n[user] 把负责人改成张三\n[assistant] 改好了\n",
            encoding="utf-8",
        )
        (directory / "transcript-02.md").write_text(
            "[user] 截止时间改到周四\n", encoding="utf-8"
        )

        found = demo.search_archive_text("张三", directory=directory)
        assert "transcript-01.md:3" in found
        assert "把负责人改成张三" in found

        # 大小写不敏感，多个归档一起搜
        assert "assistant" in demo.search_archive_text("ASSISTANT", directory=directory)

        assert "没有找到" in demo.search_archive_text("不存在的词", directory=directory)
        assert "关键词为空" in demo.search_archive_text("   ", directory=directory)
        assert "还没有任何压缩归档" in demo.search_archive_text(
            "张三", directory=directory / "nope"
        )


def test_reset_command_recognition() -> None:
    """只认 /reset：普通任务里的 reset 不能被当成命令。"""
    assert demo.is_reset("/reset")
    assert demo.is_reset("  /RESET  ")
    assert not demo.is_reset("reset")
    assert not demo.is_reset("reset the form")
    assert not demo.is_reset("")
    assert demo.is_exit("/exit") and demo.is_exit("退出")


def main() -> None:
    # 与 main.py 一致：Windows 控制台默认 GBK，中文输出先统一成 UTF-8
    import sys

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    tests = [
        test_policy_defaults_and_override,
        test_estimate_tokens_cjk_vs_ascii,
        test_gauge_takes_max_of_measured_and_estimate,
        test_turn_result_projects_next_input,
        test_watcher_tracks_usage_and_crossing,
        test_render_transcript_skips_reasoning,
        test_split_history_starts_at_user_message,
        test_split_history_noop_when_short,
        test_split_leading_summary,
        test_shorten_item_keeps_tool_arguments,
        test_fit_items_truncates_long_text_only,
        test_fit_items_drops_whole_groups,
        test_compaction_prompt_has_material_and_rules,
        test_clean_summary_strips_and_rejects,
        test_fallback_summary_is_useful,
        test_build_compression_item,
        test_apply_compaction_replaces_history,
        test_check_context_skips_below_trigger,
        test_check_context_compresses_near_limit,
        test_second_compaction_merges_previous_summary,
        test_compaction_covers_current_turn_when_only_it_is_oversized,
        test_compression_agent_failure_falls_back,
        test_sqlite_session_roundtrip,
        test_search_archive_text,
        test_reset_command_recognition,
    ]
    for test in tests:
        test()
        print(f"通过：{test.__name__}")
    print(f"\n全部 {len(tests)} 组测试通过（未调用任何模型）。")


if __name__ == "__main__":
    main()
