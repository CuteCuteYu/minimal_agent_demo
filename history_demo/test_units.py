"""纯函数测试（不调用模型）：第一次判断、memory.md 写入与压缩、记忆注入顺序。

为什么单独测这几块：它们是整套“跨会话记忆”的判定边界——

* 第一次判断错一次，用户就会在已有记忆时被当成新人（或反过来凭空有记忆）；
* 追加/压缩写错一次，memory.md 结构就坏了，下次会话注入的内容跟着坏；
* 注入顺序错一次，memory.md 就跑到用户输入后面，需求 3 的语义就没了。

运行：uv run python test_units.py
"""

from __future__ import annotations

import asyncio  # 用假 run_agent 跑 process_task，验证“完成 → 记忆落盘”
import tempfile  # 造临时记忆文件与目录，不碰正式 memory.md / workspace/
from pathlib import Path  # 临时路径类型

import main as demo  # 被测模块（本文件与 main.py 同目录，直接 import）


def test_first_time_detection() -> None:
    """文件不存在、空文件、纯空白 → 第一次；有任何内容 → 不是第一次。"""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "memory.md"

        missing = demo.load_memory(path)
        assert missing.first_time is True and missing.exists is False
        assert missing.text == ""

        path.write_text("", encoding="utf-8")
        assert demo.load_memory(path).first_time is True

        path.write_text("  \n\t\n", encoding="utf-8")
        assert demo.load_memory(path).first_time is True

        path.write_text("## 2026-12-02 10:00:00\n\n- 用户想要：写周报\n", encoding="utf-8")
        snap = demo.load_memory(path)
        assert snap.first_time is False and snap.exists is True
        assert "写周报" in snap.text
        assert demo.count_memory_entries(snap.text) == 1

        # 记事本写出的文件可能带 UTF-8 BOM：读取时要剥掉，第一条记忆不能丢
        path.write_bytes(b"\xef\xbb\xbf## 2026-12-02 10:05:00\n\n- BOM entry\n")
        bom = demo.load_memory(path)
        assert bom.first_time is False
        assert demo.count_memory_entries(bom.text) == 1


def test_clear_memory_restores_first_time() -> None:
    """清空后文件仍是 0 字节，但内容判断回到“第一次”；重复清空也安全。"""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "memory.md"
        path.write_text("## 2026-12-02 10:00:00\n\n- 用户想要：写周报\n", encoding="utf-8")
        assert demo.load_memory(path).first_time is False

        before = demo.clear_memory(path)
        assert before > 0
        assert path.is_file() and path.read_text(encoding="utf-8") == ""
        assert demo.load_memory(path).first_time is True

        assert demo.clear_memory(path) == 0  # 已经是空的，再清一次也正常
        assert demo.load_memory(path).first_time is True


def test_clear_command_recognition() -> None:
    """只认 /clear（大小写、前后空白不敏感），普通任务里的 clear 不算命令。"""
    assert demo.is_clear("/clear")
    assert demo.is_clear("  /CLEAR  ")
    assert not demo.is_clear("clear")
    assert not demo.is_clear("清理记忆")
    assert not demo.is_clear("")


def test_append_memory_entry() -> None:
    """第一条自动带表头；后续追加保留旧条目；空内容拒绝写入。"""
    first_entry = (
        "- 用户想要：整理会议纪要\n"
        "- 完成：写出了纪要文件\n"
        "- 产出：workspace/steps/01_纪要.md\n"
        "- 后续：无"
    )
    text = demo.append_memory_entry("", first_entry, "2026-12-02 10:00:00")

    assert text.startswith(demo.MEMORY_TITLE)
    assert "## 2026-12-02 10:00:00" in text
    assert first_entry in text
    assert demo.count_memory_entries(text) == 1

    second = demo.append_memory_entry(text, "- 用户想要：补行动项\n- 后续：无", "2026-12-02 10:05:00")
    assert "## 2026-12-02 10:05:00" in second
    assert first_entry in second  # 旧条目没有被覆盖
    assert demo.count_memory_entries(second) == 2

    try:
        demo.append_memory_entry(second, "   ", "2026-12-02 10:06:00")
    except ValueError:
        pass
    else:
        raise AssertionError("空记忆应该被拒绝")


def test_memory_compaction() -> None:
    """超过整份上限时从最旧的条目开始丢，保留最新一条，并标注已省略。"""
    max_chars = 500
    text = ""
    for index in range(1, 21):
        entry = f"- 用户想要：第 {index} 件事；结果：已经完成，产出已保存。"
        text = demo.append_memory_entry(
            text,
            entry,
            f"2026-12-02 10:{index:02d}:00",
            max_chars=max_chars,
        )

    assert len(text) <= max_chars, len(text)
    assert "第 20 件事" in text  # 最新的一条一定在
    assert "第 1 件事" not in text and "第 2 件事" not in text  # 最旧的被丢掉
    assert text.startswith(demo.MEMORY_TITLE)
    assert text.count(demo.MEMORY_TITLE) == 1  # 表头没有重复
    assert demo.MEMORY_TRIM_NOTE_PREFIX in text  # 有“已省略”的说明

    # 单条就超过上限：显式截断，但长度仍受控、带标记
    huge = demo.append_memory_entry("", "字" * 300, "2026-12-02 11:00:00", max_chars=200)
    assert len(huge) <= 200, len(huge)
    assert "已截断" in huge


def test_clean_memory_entry() -> None:
    """记忆 agent 自己加的标题、代码围栏要去掉；过长要截断并标注。"""
    raw = "```markdown\n# 记忆\n\n- 用户想要：写周报\n- 结果：完成\n```"
    assert demo.clean_memory_entry(raw) == "- 用户想要：写周报\n- 结果：完成"
    assert demo.clean_memory_entry("") == ""
    assert demo.clean_memory_entry("   \n") == ""

    long_entry = demo.clean_memory_entry("字" * (demo.MAX_ENTRY_CHARS + 50))
    assert "已截断" in long_entry
    assert len(long_entry) <= demo.MAX_ENTRY_CHARS + 40  # 含截断说明


def test_prompt_injects_memory_before_input() -> None:
    """有记忆时，整份 memory.md 必须排在【本次用户输入】之前。"""
    memory = "## 2026-12-02 10:00:00\n\n- 用户想要：写周报\n- 后续：无"
    prompt = demo.task_prompt("帮我写这周的周报", memory)

    assert memory in prompt
    assert "帮我写这周的周报" in prompt
    assert prompt.index("【长期记忆 memory.md") < prompt.index("【本次用户输入】")

    # 第一次进入：没有记忆块，但要明确告诉模型“没有历史”
    first = demo.task_prompt("你好", "")
    assert "第一次进入" in first
    assert "【长期记忆" not in first
    assert first.index("第一次进入") < first.index("【本次用户输入】")


def test_memory_prompt_contains_inputs() -> None:
    """给记忆 agent 的原料必须包含：用户输入、主 agent 输出、产出文件、旧记忆。"""
    prompt = demo.memory_prompt(
        "把行动项补上",
        "我补好了，写进了 01_纪要.md。",
        ["01_纪要.md"],
        "## 2026-12-02 10:00:00\n\n- 用户想要：整理会议纪要",
        "2026-12-02 10:05:00",
    )

    assert "把行动项补上" in prompt
    assert "我补好了" in prompt
    assert "workspace/steps/01_纪要.md" in prompt
    assert "整理会议纪要" in prompt
    assert "3~6 行" in prompt

    empty = demo.memory_prompt("第一件事", "做完了", [], "", "2026-12-02 10:00:00")
    assert "第一条记忆" in empty
    assert "本次没有产出文件" in empty


class FakeAgent:
    """只带一个 name 的假 agent，供假 ``run_agent`` 区分角色。"""

    def __init__(self, name: str) -> None:
        self.name = name
        self.model = None


class FakeRun:
    """假 Runner 返回值，只用到 ``final_output``。"""

    def __init__(self, text: str) -> None:
        self.final_output = text


def _patch_paths(tmp: Path):
    """把全局路径换到临时目录，返回恢复用的旧值。"""
    saved = (demo.MEMORY_FILE, demo.WORKSPACE, demo.STEPS_DIR)
    demo.MEMORY_FILE = tmp / "memory.md"
    demo.WORKSPACE = tmp / "workspace"
    demo.STEPS_DIR = demo.WORKSPACE / "steps"
    return saved


def test_memory_written_after_completed_task() -> None:
    """一件事做完后：记忆 agent 单独跑一次，总结被追加进 memory.md。

    同时验证两次任务之间的注入变化：第一件事按“第一次”处理；第二件事的
    提示词里，整份 memory.md 出现在用户输入之前。
    """
    seen: list[tuple[str, str]] = []

    async def fake_run_agent(agent, prompt, turns, timeout=None):
        seen.append((agent.name, prompt))
        if agent.name == "记忆agent":
            return FakeRun(
                "- 用户想要：整理会议纪要\n"
                "- 完成：写出了纪要文件\n"
                "- 产出：workspace/steps/01_纪要.md\n"
                "- 后续：无"
            )
        return FakeRun("我整理好了会议纪要，写进了 workspace/steps/01_纪要.md。")

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        saved = _patch_paths(tmp_path)
        real_run_agent, real_log = demo.run_agent, demo.log
        demo.run_agent = fake_run_agent
        demo.log = lambda role, message: None
        try:
            first = asyncio.run(
                demo.process_task(
                    FakeAgent("主agent"),
                    FakeAgent("记忆agent"),
                    "帮我整理会议纪要",
                    "",
                )
            )
            memory_after_first = demo.read_memory(demo.MEMORY_FILE)

            second = asyncio.run(
                demo.process_task(
                    FakeAgent("主agent"),
                    FakeAgent("记忆agent"),
                    "把行动项补上",
                    memory_after_first,
                )
            )
            memory_after_second = demo.read_memory(demo.MEMORY_FILE)
        finally:
            demo.run_agent, demo.log = real_run_agent, real_log
            demo.MEMORY_FILE, demo.WORKSPACE, demo.STEPS_DIR = saved

        # 1) 两件事都触发了记忆写入，文件里有两条
        assert first.memory_written and second.memory_written
        assert demo.count_memory_entries(memory_after_first) == 1
        assert demo.count_memory_entries(memory_after_second) == 2
        assert "整理会议纪要" in memory_after_first
        assert "写出了纪要文件" in memory_after_first

        # 2) 第一件事是第一次会话；第二件事的提示词里记忆排在用户输入之前
        worker_prompts = [prompt for name, prompt in seen if name == "主agent"]
        assert "第一次进入" in worker_prompts[0]
        assert "【长期记忆 memory.md" in worker_prompts[1]
        assert worker_prompts[1].index("【长期记忆 memory.md") < worker_prompts[1].index("【本次用户输入】")
        assert "整理会议纪要" in worker_prompts[1]

        # 3) 记忆 agent 拿到的是原始输入、主 agent 输出和真实文件路径
        memory_prompts = [prompt for name, prompt in seen if name == "记忆agent"]
        assert "帮我整理会议纪要" in memory_prompts[0]
        assert "我整理好了会议纪要" in memory_prompts[0]
        assert "workspace/steps/01_纪要.md" in memory_prompts[0]
        assert "第 2 条" not in memory_prompts[0]  # 旧记忆只作背景，不照抄


def test_worker_failure_skips_memory() -> None:
    """主 agent 失败 = 这件事没完成：不启动记忆 agent，也不往 memory.md 写东西。"""
    calls: list[str] = []

    async def fake_run_agent(agent, prompt, turns, timeout=None):
        calls.append(agent.name)
        if agent.name == "记忆agent":
            raise AssertionError("主 agent 失败时不应启动记忆 agent")
        raise RuntimeError("网关超时")

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        saved = _patch_paths(tmp_path)
        real_run_agent, real_log = demo.run_agent, demo.log
        demo.run_agent = fake_run_agent
        demo.log = lambda role, message: None
        try:
            try:
                asyncio.run(
                    demo.process_task(FakeAgent("主agent"), FakeAgent("记忆agent"), "写点东西", "")
                )
            except RuntimeError as exc:
                assert "网关超时" in str(exc)
            else:
                raise AssertionError("主 agent 失败应该向上抛出")
            memory_text = demo.read_memory(demo.MEMORY_FILE)
        finally:
            demo.run_agent, demo.log = real_run_agent, real_log
            demo.MEMORY_FILE, demo.WORKSPACE, demo.STEPS_DIR = saved

        assert calls == ["主agent"]
        assert memory_text == ""


def test_memory_agent_failure_falls_back() -> None:
    """记忆 agent 挂了不阻断主流程：写一条自动摘录，保证下次还能看到这件事。"""
    async def fake_run_agent(agent, prompt, turns, timeout=None):
        if agent.name == "记忆agent":
            raise RuntimeError("记忆 agent 本地超时")
        return FakeRun("我把周报写好了。")

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        saved = _patch_paths(tmp_path)
        real_run_agent, real_log = demo.run_agent, demo.log
        demo.run_agent = fake_run_agent
        demo.log = lambda role, message: None
        try:
            task = asyncio.run(
                demo.process_task(FakeAgent("主agent"), FakeAgent("记忆agent"), "写周报", "")
            )
            memory_text = demo.read_memory(demo.MEMORY_FILE)
        finally:
            demo.run_agent, demo.log = real_run_agent, real_log
            demo.MEMORY_FILE, demo.WORKSPACE, demo.STEPS_DIR = saved

        assert task.memory_written is True
        assert "自动摘录" in memory_text
        assert "写周报" in memory_text
        assert "我把周报写好了" in memory_text
        assert demo.count_memory_entries(memory_text) == 1


def test_one_shot_clear_skips_model() -> None:
    """python main.py /clear：只清记忆，不加载模型、不启动任何 agent。"""
    class ExplodingConfig:
        @classmethod
        def from_env(cls):
            raise AssertionError("清空记忆不应该加载模型配置")

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        saved = _patch_paths(tmp_path)
        demo.MEMORY_FILE.write_text(
            "## 2026-12-02 10:00:00\n\n- 用户想要：写周报\n", encoding="utf-8"
        )

        real_config = demo.OpenAIConfig
        real_log = demo.log
        had_print = "print" in vars(demo)
        demo.OpenAIConfig = ExplodingConfig
        demo.log = lambda role, message: None
        demo.print = lambda *args, **kwargs: None  # 静音横幅与清空提示
        try:
            code = asyncio.run(demo.run_session("/clear"))
            memory_text = demo.read_memory(demo.MEMORY_FILE)
            first_time = demo.load_memory(demo.MEMORY_FILE).first_time
        finally:
            demo.OpenAIConfig = real_config
            demo.log = real_log
            if not had_print:
                del demo.print
            demo.MEMORY_FILE, demo.WORKSPACE, demo.STEPS_DIR = saved

        assert code == 0
        assert memory_text == ""
        assert first_time is True


def main() -> None:
    # 与 main.py 一致：Windows 控制台默认 GBK，中文输出先统一成 UTF-8
    import sys

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    tests = [
        test_first_time_detection,
        test_clear_memory_restores_first_time,
        test_clear_command_recognition,
        test_append_memory_entry,
        test_memory_compaction,
        test_clean_memory_entry,
        test_prompt_injects_memory_before_input,
        test_memory_prompt_contains_inputs,
        test_memory_written_after_completed_task,
        test_worker_failure_skips_memory,
        test_memory_agent_failure_falls_back,
        test_one_shot_clear_skips_model,
    ]
    for test in tests:
        test()
        print(f"通过：{test.__name__}")
    print(f"\n全部 {len(tests)} 组纯函数测试通过（未调用任何模型）。")


if __name__ == "__main__":
    main()
