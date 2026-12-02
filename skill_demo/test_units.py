"""离线单测：技能发现、frontmatter 校验、错误分级、路径安全、工具接线。

为什么这些测试值得写：

* 技能加载失败是**静默**的——用户只会看到模型「没按技能做」，不会看到异常。
  所以每个错误分支都要有明确的文本，并且在这里锁住；
* 路径越界必须真的被拒绝。技能目录是用户可写的，``read_skill_resource``
  不能变成任意文件读取；
* 技能正文不能泄漏进 system prompt，否则「按需加载」就退化成「全部预加载」。

这些测试都不调用模型，跑一次不到 1 秒：``uv run python test_units.py``。
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from agents.tool import ToolContext

import main as demo
from skills import MAX_SKILL_BYTES, SkillLibrary, find_skills_root

GOOD = """---
name: demo
description: 演示用技能，当用户要求演示时使用。
---
# 正文

先做第一步，再做第二步。

正文里有一句只应出现在 load_skill 之后的话：BODY_TOKEN_42。
"""


# ============================================================
# 辅助函数
# ============================================================


def make_skill(
    root: Path,
    folder: str,
    content: str | bytes | None,
    files: dict[str, str] | None = None,
) -> Path:
    """在临时技能根目录下造一个技能目录；content=None 表示不写 SKILL.md。"""
    skill_dir = root / folder
    skill_dir.mkdir(parents=True)
    if content is not None:
        if isinstance(content, bytes):
            (skill_dir / "SKILL.md").write_bytes(content)
        else:
            (skill_dir / "SKILL.md").write_text(content, encoding="utf-8")
    for relative, body in (files or {}).items():
        target = skill_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
    return skill_dir


def invoke(tool: Any, library: SkillLibrary, arguments: dict[str, Any]) -> str:
    """不经模型，直接按 SDK 的方式执行一次工具，验证 context 注入。"""
    payload = json.dumps(arguments, ensure_ascii=False)
    ctx = ToolContext(
        context=library,
        tool_name=tool.name,
        tool_call_id="call_test",
        tool_arguments=payload,
    )
    return str(asyncio.run(tool.on_invoke_tool(ctx, payload)))


# ============================================================
# 一、正常加载
# ============================================================


def test_loads_skill_and_resource() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        make_skill(
            root,
            "demo",
            GOOD,
            files={"references/template.md": "# 模板\n照这个写。", "notes.txt": "备注"},
        )

        library = SkillLibrary.load(root)
        assert not library.issues, library.issues
        assert [skill.name for skill in library.skills] == ["demo"]

        skill = library.skills[0]
        assert skill.description.startswith("演示用技能")
        assert "BODY_TOKEN_42" in skill.body
        assert skill.resources == ("notes.txt", "references/template.md")
        assert skill.line_count >= 5

        text = library.load_skill("demo")
        assert "[技能] demo" in text and "BODY_TOKEN_42" in text
        assert "references/template.md" in text  # 附带文件清单

        resource = library.read_resource("demo", "references/template.md")
        assert resource.startswith("[技能资源] demo/references/template.md")
        assert "照这个写" in resource


def test_bom_and_crlf() -> None:
    """Windows 记事本存出来的 BOM + CRLF 也要能读。"""
    content = (
        "\ufeff---\r\nname: demo\r\ndescription: 带 BOM 和 CRLF 的技能\r\n---\r\n\r\n正文第一行\r\n"
    ).encode("utf-8")

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        make_skill(root, "demo", content)
        library = SkillLibrary.load(root)

        assert not library.errors
        assert library.skills[0].body.startswith("正文第一行")


def test_find_skills_root_checks_two_levels() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        project = Path(tmp) / "project"
        skills = project / ".agents" / "skills"
        skills.mkdir(parents=True)
        tools = project / "tools"
        tools.mkdir()

        # 放在脚本目录里：直接命中
        assert find_skills_root(project) == skills.resolve()
        # 放在仓库根目录（和 demo 同级）：看上一级也能命中
        assert find_skills_root(tools) == skills.resolve()
        # 故意只向上看一级，避免把用户主目录的全局技能误当项目技能
        deeper = project / "a" / "b"
        deeper.mkdir(parents=True)
        assert find_skills_root(deeper) is None


# ============================================================
# 二、错误处理：每个坏技能只影响它自己
# ============================================================


def test_missing_root_is_warning_unless_explicit() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        missing = Path(tmp) / "nope" / ".agents" / "skills"

        implicit = SkillLibrary.load(missing)
        assert not implicit.errors
        assert len(implicit.warnings) == 1
        assert "技能目录不存在" in implicit.warnings[0].detail

        explicit = SkillLibrary.load(missing, explicit=True)
        assert explicit.errors
        assert "技能目录不存在" in explicit.errors[0].detail


def test_broken_skill_does_not_break_others() -> None:
    """一个技能坏了，另一个仍可用——这是整个错误处理的核心承诺。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        make_skill(root, "good", GOOD)
        make_skill(root, "bad", "---\nname: bad\n---\n没有 description\n")

        library = SkillLibrary.load(root)
        assert [skill.name for skill in library.skills] == ["demo"]
        assert len(library.errors) == 1
        assert library.errors[0].skill == "bad"
        assert "description" in library.errors[0].detail


def test_missing_skill_file() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        make_skill(root, "empty", None)

        library = SkillLibrary.load(root)
        assert not library.skills
        assert "缺少 SKILL.md" in library.errors[0].detail
        assert library.load_skill("empty").startswith("[技能加载失败]")
        assert "缺少 SKILL.md" in library.load_skill("empty")


def test_frontmatter_errors() -> None:
    cases = {
        "no-frontmatter": ("# 只有正文\n", "缺少 YAML frontmatter"),
        "unclosed": ("---\nname: demo\ndescription: d\n", "没有闭合"),
        "bad-yaml": ("---\nname: [oops\ndescription: d\n---\n正文\n", "YAML 解析失败"),
        "empty-meta": ("---\n---\n正文\n", "frontmatter 是空的"),
    }

    for folder, (content, expected) in cases.items():
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_skill(root, folder, content)
            library = SkillLibrary.load(root)
            assert library.errors, folder
            assert expected in library.errors[0].detail, (folder, library.errors[0].detail)


def test_required_fields() -> None:
    cases = {
        "no-name": ("---\ndescription: d\n---\n正文\n", "name"),
        "blank-name": ("---\nname: '  '\ndescription: d\n---\n正文\n", "name"),
        "no-description": ("---\nname: demo\n---\n正文\n", "description"),
        "non-string-description": (
            "---\nname: demo\ndescription:\n  - 列表不是描述\n---\n正文\n",
            "description",
        ),
        "bad-name": ("---\nname: has space\ndescription: d\n---\n正文\n", "不合法"),
    }

    for folder, (content, expected) in cases.items():
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_skill(root, folder, content)
            issues = SkillLibrary.load(root).errors
            assert issues, folder
            assert expected in issues[0].detail, (folder, issues[0].detail)


def test_invalid_utf8_and_oversize() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        make_skill(root, "bad-utf8", b"---\nname: demo\ndescription: \xff\xfe\n---\n")

        library = SkillLibrary.load(root)
        assert "UTF-8" in library.errors[0].detail

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        huge = "---\nname: demo\ndescription: d\n---\n" + "x" * (MAX_SKILL_BYTES + 1)
        make_skill(root, "huge", huge)

        library = SkillLibrary.load(root)
        assert "超过上限" in library.errors[0].detail


def test_duplicate_and_mismatched_names() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        make_skill(root, "first", "---\nname: dup\ndescription: 第一个\n---\nA\n")
        make_skill(root, "second", "---\nname: DUP\ndescription: 第二个\n---\nB\n")

        library = SkillLibrary.load(root)
        # 名字不区分大小写查重：先加载的保留，后加载的跳过并记录错误
        assert [skill.name for skill in library.skills] == ["dup"]
        assert any(issue.stage == "去重" for issue in library.errors)

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        make_skill(root, "folder-name", "---\nname: other-name\ndescription: d\n---\n正文\n")

        library = SkillLibrary.load(root)
        assert library.skills  # 名字不一致只是警告，仍然加载
        assert any("不一致" in issue.detail for issue in library.warnings)
        # 按目录名也能找到，避免用户困惑
        assert library.load_skill("folder-name").startswith("[技能] other-name")


# ============================================================
# 三、资源读取：路径越界与坏文件
# ============================================================


def test_resource_path_guard() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        make_skill(root, "demo", GOOD, files={"references/ok.md": "ok"})
        (root / "secret.txt").write_text("不该被读到", encoding="utf-8")
        library = SkillLibrary.load(root)

        for bad in ("../secret.txt", "..\\secret.txt", str(root / "secret.txt"), ""):
            text = library.read_resource("demo", bad)
            assert "读取失败" in text, (bad, text)

        assert "没有" in library.read_resource("demo", "references/nope.md")
        assert "ok" in library.read_resource("demo", "references/./ok.md")


def test_resource_binary_is_refused() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        make_skill(root, "demo", GOOD, files={"references/ok.md": "ok"})
        (root / "demo" / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe\x00")
        library = SkillLibrary.load(root)

        assert "UTF-8" in library.read_resource("demo", "logo.png")


# ============================================================
# 四、工具接线：模型看到的 schema、context 注入、失败兜底
# ============================================================


def test_tool_wiring() -> None:
    assert demo.load_skill.name == "load_skill"
    assert "SKILL.md" in demo.load_skill.description
    assert demo.read_skill_resource.name == "read_skill_resource"

    schema = demo.load_skill.params_json_schema
    assert schema["required"] == ["skill_name"]
    assert schema["properties"]["skill_name"]["type"] == "string"

    resource_schema = demo.read_skill_resource.params_json_schema
    assert resource_schema["required"] == ["skill_name", "relative_path"]

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        make_skill(root, "demo", GOOD)
        make_skill(root, "broken", "---\nname: broken\n---\n正文\n")
        library = SkillLibrary.load(root)

        # context 注入：工具从 RunContextWrapper 里拿到技能库
        text = invoke(demo.load_skill, library, {"skill_name": "demo"})
        assert "BODY_TOKEN_42" in text

        # 坏技能通过工具访问时返回原因，而不是把异常抛给 SDK
        broken = invoke(demo.load_skill, library, {"skill_name": "broken"})
        assert broken.startswith("[技能加载失败]")
        assert "description" in broken

        # 未知技能：给可用列表，让模型自己纠正
        unknown = invoke(demo.load_skill, library, {"skill_name": "nope"})
        assert unknown.startswith("[没有这个技能]")
        assert "demo" in unknown


def test_resource_tool_via_context() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        make_skill(root, "demo", GOOD, files={"references/template.md": "模板内容"})
        library = SkillLibrary.load(root)

        text = invoke(
            demo.read_skill_resource,
            library,
            {"skill_name": "demo", "relative_path": "references/template.md"},
        )
        assert "模板内容" in text

        denied = invoke(
            demo.read_skill_resource,
            library,
            {"skill_name": "demo", "relative_path": "../outside.md"},
        )
        assert "读取失败" in denied


def test_unexpected_tool_error_is_explained() -> None:
    """SDK 兜底函数要保留异常类型和原因，不能只说 “an error occurred”。"""
    text = demo._tool_failure(None, RuntimeError("磁盘炸了"))  # type: ignore[arg-type]
    assert "RuntimeError" in text
    assert "磁盘炸了" in text


# ============================================================
# 五、system prompt：只放元数据，不放正文
#    （正文泄漏会让「按需加载」失效，还会白烧 token）
# ============================================================


def test_instructions_contain_metadata_only() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        make_skill(root, "demo", GOOD)
        make_skill(root, "broken", "---\nname: broken\n---\n正文\n")
        library = SkillLibrary.load(root)

        instructions = demo.build_instructions(library)

        assert "demo：演示用技能" in instructions  # 名字 + 描述在
        assert "BODY_TOKEN_42" not in instructions  # 正文不在
        assert "加载失败的技能" in instructions
        assert "broken" in instructions
        assert "description" in instructions
        # 工具提示词把「先 load 再执行」说清楚，否则模型容易凭名字猜
        assert "load_skill" in instructions


TESTS = [
    test_loads_skill_and_resource,
    test_bom_and_crlf,
    test_find_skills_root_checks_two_levels,
    test_missing_root_is_warning_unless_explicit,
    test_broken_skill_does_not_break_others,
    test_missing_skill_file,
    test_frontmatter_errors,
    test_required_fields,
    test_invalid_utf8_and_oversize,
    test_duplicate_and_mismatched_names,
    test_resource_path_guard,
    test_resource_binary_is_refused,
    test_tool_wiring,
    test_resource_tool_via_context,
    test_unexpected_tool_error_is_explained,
    test_instructions_contain_metadata_only,
]


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    failures = 0
    for test in TESTS:
        try:
            test()
        except AssertionError as exc:
            failures += 1
            print(f"[FAIL] {test.__name__}: {exc}")
        else:
            print(f"[ok]   {test.__name__}")

    print(f"\n{len(TESTS) - failures}/{len(TESTS)} 通过")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
