"""skill_demo：OpenAI Agents SDK + Skills 的最小闭环。

技能不是写死在 Python 里的。只要在下面这个位置放一个 Markdown 文件：

    <项目根>/.agents/skills/<技能名>/SKILL.md

下次启动 agent 就会自动发现它，一行 Python 都不用改。

启动时做三件事：

1. 扫描 ``.agents/skills/*/SKILL.md``，只把 ``name`` + ``description`` 放进 system prompt；
2. 把 ``load_skill`` 和 ``read_skill_resource`` 两个工具交给模型；
3. 模型觉得任务匹配某个技能时，先调用 ``load_skill`` 读正文，再按正文执行；
   正文里提到的 ``references/`` 文件再用 ``read_skill_resource`` 按需读取。

这样技能正文不会在启动时全部塞进上下文，技能写坏了也只影响它自己。

运行：

    uv run python main.py                 # 用默认问题跑一轮（需要 OPENAI_* 三个变量）
    uv run python main.py "你的问题"       # 换一个问题
    uv run python main.py --check         # 只检查技能加载，不联网、不需要密钥
    uv run python main.py --skills-dir PATH --check   # 检查另一个技能目录

退出码：0 = 正常；1 = 参数 / 配置有问题；2 = 调用模型失败；3 = --check 发现技能错误。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from agents import Agent, ItemHelpers, RunContextWrapper, Runner, function_tool
from agents.items import MessageOutputItem, ToolCallItem, ToolCallOutputItem

from config import OpenAIConfig, build_model
from skills import SKILLS_RELATIVE, SkillLibrary, find_skills_root

DEFAULT_QUESTION = (
    "这次 1.4.0 的改动比较杂，帮我整理成给最终用户看的发布说明：\n"
    "- 修复 Safari 下登录页白屏\n"
    "- 新增批量导出 CSV\n"
    "- /v1/users 的 user_name 字段改名为 username，旧字段已删除\n"
    "- 升级依赖，冷启动快了 30%\n"
    "- 内部：重构了日志模块"
)

USAGE = """用法：
  python main.py                              用默认问题跑一轮
  python main.py "你的问题"                    自定义问题
  python main.py --check                      只检查技能加载，不联网
  python main.py --skills-dir PATH [--check]  指定技能根目录
"""


class UsageError(Exception):
    """命令行用错了；在 main 里统一打印用法并返回 1。"""


# ============================================================
# 一、技能 → 模型可见的信息
# ============================================================


def build_instructions(library: SkillLibrary) -> str:
    """system prompt：技能目录（只有名字和描述）+ 使用规则。

    描述是模型判断「要不要用这个技能」的唯一依据，所以从 SKILL.md 的
    description 原样取；正文不在这里，等模型调用 load_skill 时再给。
    """
    sections = [
        "你是一个会使用技能（Skill）的助手。"
        "技能是一份写在 SKILL.md 里的操作说明，通常包含步骤、约束和输出格式。"
    ]

    if library.skills:
        sections.append("## 可用技能\n" + "\n".join(library.catalog_lines()))
    else:
        sections.append("## 可用技能\n（当前没有加载到任何技能）")

    failed = library.failed_lines()
    if failed:
        sections.append(
            "## 加载失败的技能（不可用）\n"
            + "\n".join(failed)
            + "\n这些技能不能使用；用户问起时，把失败原因如实转告。"
        )

    sections.append(
        """## 使用规则
1. 用户的任务和某个技能的描述对得上时，先调用 load_skill 读取完整说明，再按说明执行。
   技能名只是索引，不能替代正文——不要凭名字猜流程。
2. 正文里提到 references/ 等附带文件时，用 read_skill_resource 读取后再用；
   不要假设文件里写了什么。
3. 没有匹配的技能就直接回答，不要为了用技能而用技能。
4. 技能加载失败时，把失败原因如实转告用户；不要假装它可用，也不要自己补一份
   「差不多」的流程。"""
    )

    return "\n\n".join(sections)


# ============================================================
# 二、两个工具：正文和附带文件的按需读取
# ============================================================


def _tool_failure(ctx: RunContextWrapper[SkillLibrary], error: Exception) -> str:
    """SDK 的兜底：工具里没预料到的异常也要变成模型看得懂的一句话。

    预期内的错误（文件不存在、YAML 坏了……）在 SkillLibrary 里已经转成文本返回，
    不会走到这里；这里只接住真正的 bug。默认的 failure_error_function 只会说
    "An error occurred"，模型和用户都拿不到线索，所以显式换成带原因的版本。
    """
    return (
        f"[技能工具异常] {type(error).__name__}: {error}\n"
        "这是意料之外的错误，请把它原样告诉用户，不要编造技能内容。"
    )


@function_tool(failure_error_function=_tool_failure)
def load_skill(ctx: RunContextWrapper[SkillLibrary], skill_name: str) -> str:
    """读取某个技能的完整 SKILL.md 说明（正文 + 附带文件清单）。

    任务和某个技能的描述匹配时，先调用这个工具，再按返回的说明执行。
    技能加载失败时也会返回失败原因，不会中断对话。

    Args:
        skill_name: 技能名，取系统提示「可用技能」列表里的名字。
    """
    return ctx.context.load_skill(skill_name)


@function_tool(failure_error_function=_tool_failure)
def read_skill_resource(
    ctx: RunContextWrapper[SkillLibrary], skill_name: str, relative_path: str
) -> str:
    """读取技能目录里的附带文件，例如 references/template.md。

    只允许技能目录内的相对路径；文件不存在、路径越界或不是 UTF-8 文本时，
    会返回一句说明而不是抛异常。

    Args:
        skill_name: 技能名。
        relative_path: 相对技能目录的路径，例如 references/template.md。
    """
    return ctx.context.read_resource(skill_name, relative_path)


TOOLS = [load_skill, read_skill_resource]


# ============================================================
# 三、启动时的技能体检
# ============================================================


def print_skill_report(library: SkillLibrary, *, verbose: bool = False) -> None:
    print(f"[技能] 根目录：{library.root}")

    if library.skills:
        names = "、".join(skill.name for skill in library.skills)
        print(f"[技能] 已加载 {len(library.skills)} 个：{names}")
    else:
        print("[技能] 已加载 0 个")

    if verbose:
        for skill in library.skills:
            print(f"  - {skill.name}")
            print(f"    描述：{skill.description}")
            print(f"    正文：{skill.line_count} 行，附带文件 {len(skill.resources)} 个")
            for resource in skill.resources:
                print(f"      · {resource}")

    errors = library.errors
    for issue in library.issues:
        label = "错误" if issue.is_error else "警告"
        print(f"[技能{label}] {issue.skill} / {issue.stage}：{issue.detail}")

    if not errors:
        print("[技能] 没有发现加载错误")
    else:
        print(f"[技能] 共 {len(errors)} 条错误：出错的技能本次不可用，未受影响的技能仍可使用")


# ============================================================
# 四、跑一轮，并把「技能到底有没有被加载」打出来
# ============================================================


def _one_line(text: object, limit: int = 240) -> str:
    flat = " ".join(str(text).split())
    if len(flat) <= limit:
        return flat
    return flat[:limit] + f"…（共 {len(flat)} 字符）"


def print_timeline(items: list[object]) -> None:
    """按发生顺序打印：模型请求工具 → 本地工具返回 → 模型下一步。"""
    final_index = (
        len(items) - 1 if items and isinstance(items[-1], MessageOutputItem) else -1
    )
    step = 0

    for index, item in enumerate(items):
        if isinstance(item, ToolCallItem):
            call = item.raw_item
            step += 1
            print(f"  {step}. 模型 → {call.name}({_one_line(call.arguments, 160)})")
        elif isinstance(item, ToolCallOutputItem):
            step += 1
            print(f"  {step}. SDK  → {_one_line(item.output)}")
        elif isinstance(item, MessageOutputItem) and index != final_index:
            step += 1
            print(f"  {step}. 模型 → {_one_line(ItemHelpers.text_message_output(item))}")


async def ask(question: str, config: OpenAIConfig, library: SkillLibrary) -> str:
    agent = Agent(
        name="技能助手",
        instructions=build_instructions(library),
        tools=TOOLS,
        model=build_model(config),
    )

    print(f"[配置] {config.describe()}")
    print(f"[提问] {question}")
    print("[时间线]")

    # context 里放技能库：两个工具都通过 ctx.context 拿到它，
    # 这样工具定义是静态的，不用为每次运行重新造闭包。
    result = await Runner.run(agent, question, context=library, max_turns=8)

    print_timeline(result.new_items)
    return str(result.final_output)


# ============================================================
# 五、入口：参数 → 技能体检 → 模型
# ============================================================


def parse_args(argv: list[str]) -> tuple[bool, str | None, str]:
    check = False
    skills_dir: str | None = None
    words: list[str] = []

    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg in {"--check", "-c"}:
            check = True
        elif arg in {"--skills-dir", "-s"}:
            index += 1
            if index >= len(argv):
                raise UsageError("--skills-dir 后面要跟一个目录路径")
            skills_dir = argv[index]
        elif arg.startswith("--skills-dir="):
            skills_dir = arg.split("=", 1)[1]
        elif arg in {"-h", "--help"}:
            print(USAGE)
            raise SystemExit(0)
        elif arg.startswith("-"):
            raise UsageError(f"未知参数：{arg}")
        else:
            words.append(arg)
        index += 1

    return check, skills_dir, " ".join(words)


def resolve_skills_root(script_dir: Path, explicit: str | None) -> tuple[Path, bool]:
    """返回 (技能根目录, 是否是用户显式指定的)。

    默认在脚本所在目录和它的上一级目录里找 ``.agents/skills``：既支持放在
    demo 目录里，也支持放在仓库根目录（和 demo 同级）——两种放法都能找到。
    """
    if explicit:
        return Path(explicit).expanduser().resolve(), True

    found = find_skills_root(script_dir)
    if found is not None:
        return found, False
    return (script_dir / SKILLS_RELATIVE).resolve(), False


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    try:
        check, explicit_dir, question = parse_args(sys.argv[1:])
    except UsageError as exc:
        print(f"[参数错误] {exc}\n", file=sys.stderr)
        print(USAGE, file=sys.stderr)
        return 1

    script_dir = Path(__file__).resolve().parent
    root, explicit = resolve_skills_root(script_dir, explicit_dir)
    library = SkillLibrary.load(root, explicit=explicit)
    print_skill_report(library, verbose=check)

    if check:
        if library.errors:
            print("\n[技能检查] 有错误：先修上面标 [技能错误] 的条目，再运行 agent。")
            return 3
        print("\n[技能检查] 通过（--check 不联网，也不会调用模型）。")
        return 0

    try:
        config = OpenAIConfig.from_env()
    except SystemExit as exc:  # 缺环境变量是启动配置问题，不是运行失败
        print(f"[启动失败] {exc}", file=sys.stderr)
        return 1

    prompt = question or DEFAULT_QUESTION

    try:
        answer = asyncio.run(ask(prompt, config, library))
    except KeyboardInterrupt:
        print("\n已中断。")
        return 130
    except Exception as exc:  # 网关 / 密钥 / 模型报错：一行摘要，退出码 2
        print(f"\n[失败] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    print(f"\n[结论]\n{answer}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
