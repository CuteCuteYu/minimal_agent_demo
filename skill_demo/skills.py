"""把 ``.agents/skills/<技能名>/SKILL.md`` 读成一个 Agent 可以使用的技能库。

这一层只碰文件系统和 YAML，不 import ``agents``，所以可以脱离模型离线单测。

为什么要单独一层：

* **坏技能不能拖垮 agent**：一个目录写错，只让「这一个技能」不可用，
  agent 仍然能启动、仍然能回答别的问题；
* **错误信息要能直接用**：缺哪个字段、YAML 第几行坏了、路径越界了，
  都要能原样打印给用户，也能原样回填给模型；
* **三级加载**（和主流 agent 工具的技能机制一致）：

  1. 启动时只扫描元数据 ``name`` + ``description``，放进 system prompt；
  2. 模型判断任务匹配后，调用 ``load_skill`` 才读到 SKILL.md 正文；
  3. 正文里提到的 ``references/`` 等文件，再用 ``read_skill_resource`` 按需读取。

这样技能再多，也不会一次性把全部正文塞进上下文。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import yaml

# 技能目录相对项目根的位置；.agents/skills 是 Codex 等工具的技能目录约定
SKILLS_RELATIVE = Path(".agents") / "skills"

SKILL_FILE = "SKILL.md"

# 上限存在的意义：技能会被塞进模型上下文，错误的大小写错会悄悄烧钱
MAX_SKILL_BYTES = 128 * 1024  # SKILL.md 本身
MAX_RESOURCE_BYTES = 512 * 1024  # references/ 里的单个文件
MAX_TOOL_CHARS = 60_000  # 单次工具回填给模型的字符上限
MAX_DESCRIPTION_CHARS = 1024  # 放进系统提示的描述上限
MAX_BODY_LINES = 500  # 超过就建议拆到 references/
MAX_RESOURCE_LIST = 100  # load_skill 里最多列多少个附带文件

# frontmatter 必须是文件最开头的 --- 块；非贪婪匹配到第一个单独成行的 ---
_FRONTMATTER_RE = re.compile(
    r"\A---[ \t]*\r?\n(?P<yaml>.*?)(?:\r?\n)?---[ \t]*(?:\r?\n|\Z)",
    re.DOTALL,
)

# 技能名只要求「非空、不含空白和路径分隔符」，中文名也可以
_BAD_NAME_RE = re.compile(r"[\s/\\]")


@dataclass(frozen=True)
class SkillIssue:
    """一次加载问题。warning 不影响技能可用，error 表示这个技能被跳过。"""

    severity: str  # "error" | "warning"
    skill: str  # 出问题的技能名（读不到 name 时用目录名）
    stage: str  # 出问题的阶段：发现 / 读取 / frontmatter / 校验 / 去重
    detail: str  # 给人看的一句话，包含怎么修
    path: Path  # 相关文件或目录

    @property
    def is_error(self) -> bool:
        return self.severity == "error"


@dataclass(frozen=True)
class Skill:
    """一个加载成功的技能。正文常驻内存，但只有模型主动 load 时才会进上下文。"""

    name: str
    description: str
    body: str
    folder: Path
    skill_file: Path
    resources: tuple[str, ...]  # 相对技能目录的路径，例如 references/template.md
    warnings: tuple[str, ...] = ()

    @property
    def line_count(self) -> int:
        return self.body.count("\n") + 1 if self.body else 0


@dataclass(frozen=True)
class SkillLibrary:
    """一次扫描的结果：成功的技能 + 所有错误/警告。"""

    root: Path
    skills: tuple[Skill, ...] = ()
    issues: tuple[SkillIssue, ...] = ()

    @property
    def errors(self) -> tuple[SkillIssue, ...]:
        return tuple(issue for issue in self.issues if issue.is_error)

    @property
    def warnings(self) -> tuple[SkillIssue, ...]:
        return tuple(issue for issue in self.issues if not issue.is_error)

    # ------------------------------------------------------------------
    # 扫描
    # ------------------------------------------------------------------

    @classmethod
    def load(cls, root: Path, *, explicit: bool = False) -> "SkillLibrary":
        """扫描 ``root`` 下的每个子目录。

        ``explicit=True`` 表示目录是用户用 ``--skills-dir`` 指定的：
        目录不存在时算错误（多半是路径打错）；否则只算警告（第一次运行很正常）。
        """
        root = Path(root).expanduser()

        try:
            entries = sorted(root.iterdir(), key=lambda path: path.name.casefold())
        except FileNotFoundError:
            severity = "error" if explicit else "warning"
            detail = (
                f"技能目录不存在：{root}。"
                f"新建 {SKILLS_RELATIVE}\\<技能名>\\{SKILL_FILE} 后重新启动即可"
            )
            return cls(root, (), (SkillIssue(severity, "(根目录)", "发现", detail, root),))
        except OSError as exc:
            detail = f"无法读取技能目录：{exc}"
            return cls(root, (), (SkillIssue("error", "(根目录)", "发现", detail, root),))

        skills: list[Skill] = []
        issues: list[SkillIssue] = []
        seen: dict[str, Skill] = {}

        for entry in entries:
            if not entry.is_dir():
                continue  # 根目录里的杂文件直接忽略，不算错误

            try:
                skill, problems = _load_one(entry)
            except Exception as exc:
                # 最后一道保险：磁盘权限、符号链接、编码之外还有什么怪问题，
                # 也只会让这一个技能不可用，不能让整个 agent 启动失败。
                issues.append(
                    SkillIssue(
                        "error",
                        entry.name,
                        "读取",
                        f"加载时出现意外错误：{type(exc).__name__}: {exc}；这个技能被跳过",
                        entry,
                    )
                )
                continue

            issues.extend(problems)

            if skill is None:
                continue

            # 技能名大小写不敏感地查重：重名时后加载的跳过，先加载的保留
            previous = seen.get(skill.name.casefold())
            if previous is not None:
                issues.append(
                    SkillIssue(
                        "error",
                        skill.name,
                        "去重",
                        f"技能名与 {previous.skill_file} 重复（技能名不区分大小写），"
                        "这一个被跳过；改掉其中一个的 name 即可",
                        skill.skill_file,
                    )
                )
                continue

            seen[skill.name.casefold()] = skill
            skills.append(skill)

        return cls(root, tuple(skills), tuple(issues))

    # ------------------------------------------------------------------
    # 给 Agent 用的查询接口：全部返回文本，不抛异常
    # ------------------------------------------------------------------

    def find(self, name: str) -> Skill | None:
        """按技能名找；找不到再按目录名找（容忍用户把目录名当技能名）。"""
        key = (name or "").strip().casefold()
        if not key:
            return None

        for skill in self.skills:
            if skill.name.casefold() == key:
                return skill
        for skill in self.skills:
            if skill.folder.name.casefold() == key:
                return skill
        return None

    def issues_for(self, name: str) -> list[SkillIssue]:
        key = (name or "").strip().casefold()
        return [issue for issue in self.issues if issue.skill.casefold() == key]

    def catalog_lines(self) -> list[str]:
        """system prompt 里那几行「名字 + 描述」；正文不在这里出现。"""
        lines: list[str] = []
        for skill in sorted(self.skills, key=lambda item: item.name.casefold()):
            description = skill.description
            if len(description) > MAX_DESCRIPTION_CHARS:
                description = description[:MAX_DESCRIPTION_CHARS] + "…"
            lines.append(f"- {skill.name}：{description}")
        return lines

    def failed_lines(self) -> list[str]:
        """加载失败的技能（每个技能只列第一条错误，避免刷屏）。"""
        lines: list[str] = []
        seen: set[str] = set()
        for issue in self.errors:
            if issue.skill in seen:
                continue
            seen.add(issue.skill)
            lines.append(f"- {issue.skill}：{issue.detail}")
        return lines

    def load_skill(self, name: str) -> str:
        """模型调用 load_skill 时返回的完整文本。"""
        skill = self.find(name)
        if skill is not None:
            return _render_skill(skill)

        issues = self.issues_for(name)
        if issues:
            return _render_failure(name, issues)

        available = "、".join(skill.name for skill in self.skills) or "（无）"
        return (
            f"[没有这个技能] {name}\n"
            f"可用技能：{available}\n"
            "不要自己编造技能内容；如果任务和现有技能都不匹配，直接回答即可。"
        )

    def read_resource(self, name: str, relative_path: str) -> str:
        """读取技能目录内的附带文件；路径越界、文件过大、非文本都会返回说明。"""
        skill = self.find(name)
        if skill is None:
            issues = self.issues_for(name)
            if issues:
                return _render_failure(name, issues)
            return self.load_skill(name)  # 兜底文本：列出可用技能

        rel = (relative_path or "").strip().replace("\\", "/")
        if not rel:
            return "[读取失败] relative_path 不能为空，例如 references/template.md"

        pure = PurePosixPath(rel)
        if (
            pure.is_absolute()
            or re.match(r"^[A-Za-z]:", rel)
            or any(part == ".." for part in pure.parts)
        ):
            return (
                f"[读取失败] {relative_path!r} 不是技能目录内的相对路径。"
                "只允许 references/template.md 这种写法，不允许绝对路径或 ..。"
            )

        folder = skill.folder.resolve()
        target = (skill.folder / pure).resolve()
        try:
            target.relative_to(folder)  # 同时防住指向目录外的符号链接
        except ValueError:
            return f"[读取失败] {relative_path!r} 指向了技能目录之外，已拒绝。"

        if not target.is_file():
            return (
                f"[读取失败] 技能 {skill.name} 里没有 {rel}。\n"
                f"现有文件：{_format_resources(skill.resources)}"
            )

        try:
            size = target.stat().st_size
        except OSError as exc:
            return f"[读取失败] 无法读取 {rel}：{exc}"
        if size > MAX_RESOURCE_BYTES:
            return (
                f"[读取失败] {rel} 有 {size} 字节，超过单文件上限 "
                f"{MAX_RESOURCE_BYTES}，已拒绝读取。"
            )

        try:
            text = target.read_bytes().decode("utf-8-sig")
        except UnicodeDecodeError:
            return f"[读取失败] {rel} 不是 UTF-8 文本（可能是图片或二进制文件）。"
        except OSError as exc:
            return f"[读取失败] 无法读取 {rel}：{exc}"

        if len(text) > MAX_TOOL_CHARS:
            text = (
                text[:MAX_TOOL_CHARS]
                + f"\n\n…（已截断：原文 {len(text)} 字符，上限 {MAX_TOOL_CHARS}）"
            )

        return f"[技能资源] {skill.name}/{rel}\n\n{text}"


# ----------------------------------------------------------------------
# 单个技能的读取与校验
# ----------------------------------------------------------------------


class _ParseError(Exception):
    """frontmatter / 字段校验失败；携带阶段名，方便统一转成 SkillIssue。"""

    def __init__(self, stage: str, detail: str) -> None:
        super().__init__(detail)
        self.stage = stage
        self.detail = detail


def _load_one(folder: Path) -> tuple[Skill | None, list[SkillIssue]]:
    issues: list[SkillIssue] = []
    skill_file = folder / SKILL_FILE

    if not skill_file.is_file():
        hint = ""
        if (folder / "skill.md").is_file():
            hint = "；目录里是小写 skill.md，文件名必须是大写 SKILL.md（Linux 上大小写敏感）"
        else:
            try:
                empty = not any(folder.iterdir())
            except OSError:
                empty = False
            if empty:
                hint = "；目录是空的"
        issues.append(
            SkillIssue(
                "error",
                folder.name,
                "发现",
                f"缺少 {SKILL_FILE}{hint}",
                folder,
            )
        )
        return None, issues

    try:
        raw = skill_file.read_bytes()
    except OSError as exc:
        issues.append(
            SkillIssue("error", folder.name, "读取", f"读不了 {SKILL_FILE}：{exc}", skill_file)
        )
        return None, issues

    if len(raw) > MAX_SKILL_BYTES:
        issues.append(
            SkillIssue(
                "error",
                folder.name,
                "读取",
                f"{SKILL_FILE} 有 {len(raw)} 字节，超过上限 {MAX_SKILL_BYTES}；"
                "把细节拆到 references/ 里",
                skill_file,
            )
        )
        return None, issues

    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        issues.append(
            SkillIssue(
                "error",
                folder.name,
                "读取",
                f"{SKILL_FILE} 不是 UTF-8 编码（第 {exc.start} 字节坏了）；"
                "用 UTF-8 保存后重试",
                skill_file,
            )
        )
        return None, issues

    try:
        name, description, body = _parse(text)
    except _ParseError as exc:
        issues.append(SkillIssue("error", folder.name, exc.stage, exc.detail, skill_file))
        return None, issues

    warnings: list[str] = []
    if name.casefold() != folder.name.casefold():
        warnings.append(
            f"frontmatter 的 name={name!r} 与目录名 {folder.name!r} 不一致；"
            "建议改成一致，否则按目录名找不到时容易困惑"
        )

    if len(description) > MAX_DESCRIPTION_CHARS:
        warnings.append(
            f"description 有 {len(description)} 字符，超过 {MAX_DESCRIPTION_CHARS}，"
            "系统提示里会被截断；建议只保留「做什么 + 什么时候用」"
        )

    if not body:
        warnings.append("SKILL.md 只有 frontmatter，没有正文；模型 load 后没有可执行的说明")

    if body.count("\n") + 1 > MAX_BODY_LINES:
        warnings.append(
            f"正文约 {body.count(chr(10)) + 1} 行，超过 {MAX_BODY_LINES} 行；"
            "建议把细节移到 references/，SKILL.md 只留步骤和约束"
        )

    if warnings:
        issues.extend(
            SkillIssue("warning", name, "校验", warning, skill_file) for warning in warnings
        )

    skill = Skill(
        name=name,
        description=description,
        body=body,
        folder=folder,
        skill_file=skill_file,
        resources=_list_resources(folder),
        warnings=tuple(warnings),
    )
    return skill, issues


def _parse(text: str) -> tuple[str, str, str]:
    """拆出 (name, description, body)；任何结构问题都抛 _ParseError。"""
    match = _FRONTMATTER_RE.match(text)
    if match is None:
        if text.startswith("---"):
            raise _ParseError(
                "frontmatter",
                "frontmatter 没有闭合：第一行 --- 之后缺少单独一行的结束 ---",
            )
        if text.lstrip(" \t\r\n").startswith("---"):
            raise _ParseError("frontmatter", "--- 必须是文件第一行，前面不能有空行")
        raise _ParseError(
            "frontmatter",
            "文件开头缺少 YAML frontmatter；第一行写 ---，里面至少要有 name 和 description",
        )

    block = match.group("yaml")
    try:
        meta = yaml.safe_load(block)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f"（第 {mark.line + 2} 行）" if mark is not None else ""
        problem = getattr(exc, "problem", None) or str(exc).splitlines()[0]
        raise _ParseError("frontmatter", f"YAML 解析失败{where}：{problem}") from exc

    if meta is None:
        raise _ParseError("frontmatter", "frontmatter 是空的，至少要有 name 和 description")
    if not isinstance(meta, dict):
        raise _ParseError(
            "frontmatter",
            f"frontmatter 必须是 key: value 映射，当前是 {type(meta).__name__}",
        )

    name = meta.get("name")
    if not isinstance(name, str) or not name.strip():
        raise _ParseError("校验", "缺少必填字段 name；在 frontmatter 里写 `name: 技能名`")
    name = name.strip()
    if len(name) > 64 or _BAD_NAME_RE.search(name) or name in {".", ".."}:
        raise _ParseError(
            "校验",
            f"name={name!r} 不合法：不能含空白或路径分隔符，长度不超过 64",
        )

    description = meta.get("description")
    if not isinstance(description, str) or not description.strip():
        raise _ParseError(
            "校验",
            "缺少必填字段 description；写一句话说明「这个技能做什么、什么时候用」",
        )
    # YAML 折叠后的换行压成空格，系统提示里一行一个技能更整齐
    description = " ".join(description.split())

    body = text[match.end() :].lstrip("\r\n")
    return name, description, body


def _list_resources(folder: Path) -> tuple[str, ...]:
    resources: list[str] = []
    for path in sorted(folder.rglob("*"), key=lambda item: str(item).casefold()):
        try:
            if path.is_file() and path.name.casefold() != SKILL_FILE.casefold():
                resources.append(path.relative_to(folder).as_posix())
        except OSError:
            continue
    return tuple(resources)


def _format_resources(resources: tuple[str, ...]) -> str:
    if not resources:
        return "（没有附带文件）"
    shown = resources[:MAX_RESOURCE_LIST]
    text = "、".join(shown)
    if len(resources) > MAX_RESOURCE_LIST:
        text += f"…（共 {len(resources)} 个）"
    return text


def _render_skill(skill: Skill) -> str:
    lines = [
        f"[技能] {skill.name}",
        f"[位置] {skill.folder}",
    ]
    if skill.resources:
        lines.append(f"[附带文件] {_format_resources(skill.resources)}")
        lines.append("（需要时用 read_skill_resource 读取，不要假设内容）")
    lines.extend(
        [
            "--- SKILL.md 正文开始 ---",
            skill.body or "（没有正文）",
            "--- SKILL.md 正文结束 ---",
            "请按上面的步骤执行；正文没有写的细节不要自己补。",
        ]
    )
    return "\n".join(lines)


def _render_failure(name: str, issues: list[SkillIssue]) -> str:
    lines = [f"[技能加载失败] {name}"]
    for issue in issues:
        if issue.is_error:
            lines.append(f"- {issue.stage}：{issue.detail}")
    if len(lines) == 1:  # 只有警告、没有错误，理论上不会走到这里
        lines.append(f"- 校验：{issues[0].detail}")
    lines.append(f"- 位置：{issues[0].path}")
    lines.append("请把失败原因如实告诉用户；不要假装这个技能可用，也不要自己补一份流程。")
    return "\n".join(lines)


# ----------------------------------------------------------------------
# 目录发现
# ----------------------------------------------------------------------


def find_skills_root(start: Path) -> Path | None:
    """在 ``start`` 和它的上一级目录里找 ``.agents/skills``，先找到的先用。

    只向上看一级，是刻意的：再往上就会走到用户主目录，把全局技能目录
    也误当成项目技能。技能放在更深的地方时，用 ``--skills-dir`` 显式指定即可。
    """
    base = Path(start).expanduser().resolve()
    for parent in (base, base.parent):
        candidate = parent / SKILLS_RELATIVE
        if candidate.is_dir():
            return candidate
    return None
