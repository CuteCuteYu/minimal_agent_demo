"""会话历史与 ``interrupt.md``：写盘、读回、拼成下一次请求的提示词。

这个模块只做三件事，全部是纯函数（除了两个写文件的函数）：

1. 把一轮对话记成 ``Turn``（用户输入 + agent 输出 + 被打断时停掉的进程）；
2. 把全部 ``Turn`` 渲染成一份人类可读的 Markdown（就是 ``interrupt.md``）；
3. 下一次输入时，把这份 Markdown 放在用户输入**之前**，作为对话历史发给模型。

为什么不让模型自己总结、而是原样保存：需求要的是“所有对话历史”，
压缩会丢细节；这里宁可变长，也不改写用户和 agent 说过的话。
"""

from __future__ import annotations

import datetime as dt  # 文件头与每轮的时间戳
import os  # os.replace：同盘原子替换，避免写到一半的文件被读到
from dataclasses import dataclass, field  # 历史数据结构
from pathlib import Path  # 文件路径

# 文件标题与说明：每次写 interrupt.md 都带，读回来时也原样作为历史的一部分
TITLE = "# 会话历史（interrupt.md）"

INTRO = (
    "> 本文件由 interrupted_demo 在用户按下 Ctrl+C 打断 agent 时自动生成。\n"
    "> 它保存了打断之前的全部对话历史（用户的每一次输入 + agent 的每一次输出）。\n"
    "> 用户继续对话时，这份内容会作为对话历史，与新的用户输入一起发送给模型。"
)

# 历史为空时给模型看的一句话：避免它把“没有历史”误当成“历史被省略了”
EMPTY_HISTORY_NOTE = "（这是新会话的第一轮，没有任何更早的对话历史。）"


def now_text() -> str:
    """本地时间，精确到秒；同一秒内连续两轮也能靠轮次编号区分。"""
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


@dataclass
class ToolTrace:
    """一次工具调用的可见记录。

    只保留“模型要调什么、工具返回了什么摘要”，不保存完整输出：
    ``interrupt.md`` 是对话历史，不是工具日志；完整输出已经打印在终端里。
    """

    name: str
    detail: str = ""

    def render(self) -> str:
        """一行 Markdown 列表项；名字为空时退化成“未知工具”。"""
        name = self.name.strip() or "未知工具"
        detail = " ".join(self.detail.split())
        if len(detail) > 300:
            detail = detail[:300] + "…"
        return f"- `{name}` {detail}".rstrip()


@dataclass
class Turn:
    """一轮对话：用户说了什么，agent 回了什么。

    ``interrupted=True`` 表示这一轮没有正常结束：``assistant_output`` 是
    已经流式打印出来的部分文本（可能为空），``stopped`` 是打断时被结束的
    前台命令 / 后台任务。
    """

    user_input: str
    assistant_output: str = ""
    interrupted: bool = False
    stopped: list[str] = field(default_factory=list)
    tools: list[ToolTrace] = field(default_factory=list)
    error: str = ""
    created_at: str = field(default_factory=now_text)

    def render(self, index: int) -> str:
        """把一轮渲染成 Markdown 小节；``index`` 从 1 开始。"""
        heading = f"## 第 {index} 轮" + ("（已中断）" if self.interrupted else "")
        blocks: list[str] = [heading]

        blocks.append("**用户：**\n\n" + (self.user_input.strip() or "（空输入）"))

        if self.interrupted:
            output = self.assistant_output.strip()
            if output:
                blocks.append(
                    "**Agent（被打断，以下是已经产生的部分输出）：**\n\n" + output
                )
            else:
                blocks.append(
                    "**Agent（被打断）：**\n\n"
                    "（这一轮还没有产生任何回答文本，模型可能还在思考或执行工具。）"
                )
            if self.stopped:
                blocks.append(
                    "**本轮被停止的命令 / 任务：**\n\n"
                    + "\n".join(f"- {item}" for item in self.stopped)
                )
            else:
                blocks.append(
                    "**进程状态：**\n\n"
                    "没有仍在运行的命令/任务（子进程可能已随 Ctrl+C 一起结束，"
                    "或工具还没真正启动）。"
                )
            if self.tools:
                blocks.append(
                    "**本轮已经发生的工具调用：**\n\n"
                    + "\n".join(tool.render() for tool in self.tools)
                )
            if self.error:
                blocks.append("**本轮错误：**\n\n" + self.error.strip())
        else:
            output = self.assistant_output.strip() or "（没有输出）"
            blocks.append("**Agent：**\n\n" + output)
            if self.tools:
                blocks.append(
                    "**本轮工具调用：**\n\n"
                    + "\n".join(tool.render() for tool in self.tools)
                )
            if self.error:
                blocks.append("**备注：**\n\n" + self.error.strip())

        return "\n\n".join(blocks)


@dataclass
class SessionHistory:
    """一个会话的全部历史。

    ``legacy`` 是启动时从旧 ``interrupt.md`` 读到的整份原文（可能为空）。
    它原样保留，并在下一次请求里排在所有新轮次之前；这样即使进程被重启，
    上一次被打断的上下文也不会丢。
    """

    legacy: str = ""
    turns: list[Turn] = field(default_factory=list)

    @property
    def has_history(self) -> bool:
        """有旧文件内容，或者本进程里已经聊过至少一轮。"""
        return bool(self.legacy.strip()) or bool(self.turns)

    def add(self, turn: Turn) -> None:
        """追加一轮；调用方负责在写入前设置好 interrupted。"""
        self.turns.append(turn)

    def clear(self) -> None:
        """清空内存里的历史（不负责删文件，删文件由调用方决定）。"""
        self.legacy = ""
        self.turns.clear()

    def completed_count(self) -> int:
        """正常完成的轮数（被打断的那一轮不算完成）。"""
        return sum(1 for turn in self.turns if not turn.interrupted)

    def render_turns(self) -> str:
        """按时间顺序渲染本进程里的所有轮次。"""
        return "\n\n".join(
            turn.render(index) for index, turn in enumerate(self.turns, start=1)
        )

    def render_body(self) -> str:
        """旧文件原文 + 本进程里的轮次，按“越早越靠前”排列。"""
        blocks: list[str] = []
        legacy = self.legacy.strip()
        if legacy:
            blocks.append(
                "## 更早的对话（原样来自上一次的 interrupt.md）\n\n" + legacy
            )
        if self.turns:
            blocks.append(self.render_turns())
        return "\n\n".join(blocks)

    def build_prompt(self, user_input: str) -> str:
        """把“历史 + 本次输入”拼成一次 ``Runner.run`` 的输入。

        顺序是刻意固定的：有历史时，历史一定在【本次用户输入】**之前**；
        没有历史时只发用户输入，不额外塞一句“没有历史”，避免干扰模型。
        """
        text = (user_input or "").strip()
        body = self.render_body()
        if not body:
            return text

        return (
            "【对话历史：打断之前已经发生过的对话，原始内容来自 interrupt.md】\n"
            f"{body}\n"
            "【对话历史结束】\n\n"
            "【本次用户输入】\n"
            f"{text}"
        )

    def render_document(self) -> str:
        """渲染完整的 ``interrupt.md``（含文件头与统计信息）。"""
        interrupted = [turn for turn in self.turns if turn.interrupted]
        if interrupted:
            last = interrupted[-1]
            if last.stopped:
                status = f"第 {len(self.turns)} 轮被用户用 Ctrl+C 打断，已停止 {len(last.stopped)} 个命令/任务"
            else:
                status = f"第 {len(self.turns)} 轮被用户用 Ctrl+C 打断，没有仍在运行的命令/任务"
        else:
            status = "没有打断记录"

        body = self.render_body().strip() or EMPTY_HISTORY_NOTE
        meta = "\n".join(
            [
                f"- 生成时间：{now_text()}",
                f"- 已有轮次：{len(self.turns)}（正常完成 {self.completed_count()}，"
                f"被打断 {len(interrupted)}）",
                f"- 当前状态：{status}",
            ]
        )
        return "\n".join([TITLE, "", INTRO, "", meta, "", body]) + "\n"


def read_interrupt_file(path: Path) -> str:
    """读出 ``interrupt.md`` 的全文；不存在 / 读失败时返回空串。

    用 ``utf-8-sig``：用户可能用记事本改过这个文件，开头带 BOM 时要剥掉，
    否则拼进提示词会多出一个不可见字符。
    """
    try:
        if not path.is_file():
            return ""
        return path.read_text(encoding="utf-8-sig", errors="replace").strip()
    except OSError:
        return ""


def load_history(path: Path) -> SessionHistory:
    """启动时加载旧历史：文件有内容就作为 ``legacy`` 原样保留。"""
    return SessionHistory(legacy=read_interrupt_file(path))


def write_interrupt_file(path: Path, history: SessionHistory) -> str:
    """把历史写成 ``interrupt.md``，返回写入的全文。

    先写同目录临时文件再 ``os.replace``：这样即使写到一半被再次 Ctrl+C，
    也不会留下半份文件（要么是旧版本，要么是新版本）。
    """
    text = history.render_document()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    return text


def clear_interrupt_file(path: Path) -> bool:
    """删除 ``interrupt.md``；返回是否真的删掉了文件。"""
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False
