"""privilege_demo：给 agent loop 加一个「权限开关」。

两种权限：

* **folder（1）**：本次 agent loop 的所有工具与命令只能作用于**当前文件夹**
  （启动时的工作根目录）。文件工具越界直接拒绝；命令只允许运行根目录内的 Python
  脚本，脚本内部再由 ``guard/sitecustomize.py`` 的审计钩子限制读写。
* **all（2）**：所有工具与命令都可以作用于本机普通用户有权限的任意文件夹。

选择方式：

* 启动时菜单选 1 / 2，或命令行 ``--mode folder|all``；
* 运行中在终端输入 ``/privilege folder`` 或 ``/privilege all`` 随时切换（下一轮生效）。

运行：

    uv run python main.py                          # 交互式，先选权限
    uv run python main.py --mode all               # 交互式，直接以 all 进入
    uv run python main.py --mode folder "看看 workspace 里有什么"
    uv run python main.py --root D:\\project --mode folder
    uv run python test_units.py                    # 离线测试，不调用模型

退出码：0 = 正常；1 = 启动参数/配置有问题；2 = 运行失败；130 = Ctrl+C。
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agents import Agent, ItemHelpers, Runner
from agents.items import MessageOutputItem, ToolCallItem, ToolCallOutputItem
from agents.memory import SQLiteSession

from config import OpenAIConfig, build_model
from permissions import AuditEntry, PrivilegeMode, PrivilegePolicy
from tools import build_tools

# ============================================================
# 一、常量与路径
# ============================================================

BASE_DIR = Path(__file__).resolve().parent
WORKSPACE = BASE_DIR / "workspace"
SESSION_DB = WORKSPACE / "session.db"
AUDIT_LOG = WORKSPACE / "privilege.log"
GUARD_DIR = BASE_DIR / "guard"  # 子进程审计钩子（folder 模式注入）

# 每个进程一个会话 ID：进程退出后自然“新会话”，重新启动会重新选权限
SESSION_ID = f"privilege-demo-{dt.datetime.now():%Y%m%d-%H%M%S}-{os.getpid()}"

MAX_TURNS = 12
EXIT_WORDS = {"exit", "quit", "q", "/exit", "/quit", "退出", "结束"}

USAGE = """用法：python main.py [--mode folder|all] [--root 目录] [问题...]

  --mode folder|all   启动时的权限（交互式会先让你选，指定后跳过菜单）
  --root 目录          “当前文件夹”；默认是本 demo 所在目录
  -h, --help           显示本帮助

运行中可用命令：
  /privilege folder    切换到「仅当前文件夹」
  /privilege all       切换到「所有权限」
  /privilege           查看当前权限与用法
  /status              查看权限、根目录、会话历史与拒绝记录
  /reset               清空对话历史（权限不变）
  /exit                退出

示例：
  python main.py --mode all "在 workspace 里建个 hello.txt 并读取它"
  python main.py --mode folder --root D:\\work "统计这个目录的 .py 文件数量"
"""

PROMPT = "\n请输入任务（/privilege folder|all、/status、/reset、/exit）："


@dataclass
class Options:
    question: str | None = None
    mode: PrivilegeMode | None = None
    root: Path | None = None
    help: bool = False


# ============================================================
# 二、参数与权限选择
# ============================================================


def _take_value(argv: list[str], index: int, flag: str) -> tuple[str, int]:
    if index + 1 >= len(argv):
        raise ValueError(f"{flag} 缺少取值")
    return argv[index + 1], index + 2


def parse_args(argv: list[str]) -> Options:
    """解析命令行；未知参数直接报错，不猜。"""
    options = Options()
    words: list[str] = []
    index = 0

    while index < len(argv):
        arg = argv[index]

        if arg in ("-h", "--help"):
            options.help = True
            return options

        if arg in ("--mode", "-m") or arg.startswith("--mode="):
            if arg.startswith("--mode="):
                value, index = arg.split("=", 1)[1], index + 1
            else:
                value, index = _take_value(argv, index, "--mode")
            try:
                options.mode = PrivilegeMode.parse(value)
            except ValueError as exc:
                raise ValueError(f"--mode：{exc}") from exc
            continue

        if arg == "--root" or arg.startswith("--root="):
            if arg.startswith("--root="):
                value, index = arg.split("=", 1)[1], index + 1
            else:
                value, index = _take_value(argv, index, "--root")
            if not value.strip():
                raise ValueError("--root 不能为空")
            options.root = Path(value.strip())
            continue

        if arg.startswith("-") and arg != "-":
            raise ValueError(f"未知参数：{arg}")

        words.append(arg)
        index += 1

    options.question = " ".join(words).strip() or None
    return options


def choose_mode(root: Path) -> PrivilegeMode:
    """启动时的权限菜单：只在交互式终端里出现。"""
    print("=" * 64)
    print(" privilege_demo：给 agent loop 选一个权限")
    print("=" * 64)
    print("  1) folder  仅当前文件夹")
    print(f"     工具与命令只能作用于：{root}")
    print("  2) all     所有权限")
    print("     工具与命令可以作用于本机普通用户能访问的所有文件夹")
    print("-" * 64)
    print("  选择后本次 agent loop 全程生效；")
    print("  随时可输入 /privilege folder 或 /privilege all 切换")
    print("=" * 64)

    while True:
        try:
            raw = input("请选择 1 或 2（回车默认 1）：").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return PrivilegeMode.FOLDER
        if not raw:
            return PrivilegeMode.FOLDER
        try:
            return PrivilegeMode.parse(raw)
        except ValueError:
            print("  只接受 1 / 2（或 folder / all），请重新输入。")


def print_banner(policy: PrivilegePolicy) -> None:
    info = policy.describe()
    print("=" * 64)
    print(f" 权限：{info['mode']}（{info['label']}）")
    print(f" 根目录：{policy.root}")
    print(f" 命令：{info['command_rule']}")
    print(" 切换：/privilege folder | /privilege all    状态：/status    退出：/exit")
    print("=" * 64)


def print_denial(entry: AuditEntry) -> None:
    """工具执行中实时打印被拒绝的操作，方便观察权限边界。"""
    print(f"\n[权限] 拒绝 {entry.action}：{entry.target}", flush=True)
    print(f"[权限] 原因：{entry.reason}", flush=True)


# ============================================================
# 三、agent：每轮重建，把当前权限写进提示词
# ============================================================


def build_agent(policy: PrivilegePolicy, model: Any) -> Agent:
    info = policy.describe()

    if policy.is_folder_mode:
        boundary = (
            "你现在的权限是 folder（仅当前文件夹）。\n"
            f"- 所有路径必须落在 {policy.root} 之内；相对路径以该目录为基准。\n"
            "- run_command 只允许运行该目录内的 .py 脚本；脚本内部的文件读写同样被限制在该目录。\n"
            "- 越界操作会返回 ok=false、denied=true，这是权限边界，不是 bug。"
        )
    else:
        boundary = (
            "你现在的权限是 all（所有权限）。\n"
            "- 可以访问本机普通用户有权限的任意文件夹，也可以运行任意命令。\n"
            "- 仍然不要主动读写系统目录、其它用户目录或密钥文件；用户明确要求时再访问根目录之外的路径。"
        )

    instructions = f"""你是「权限演示助手」，运行在一个带权限开关的 agent loop 里。

{boundary}

当前状态：
- 模式：{info['mode']}（{info['label']}）
- 根目录：{info['root']}
- 切换方式：只有用户能在终端输入 /privilege folder 或 /privilege all；你没有切换工具，不要声称已经切换。

工作方式：
1. 需要读写文件或运行命令时用工具，不要凭空描述结果；需要确认权限时调用 get_privilege。
2. 路径用相对根目录的写法（如 workspace/demo.txt），不要自己拼绝对路径去猜用户的意思。
3. 工具返回 denied=true 时，说明这是用户选择的权限边界：不要换一种写法重试（不要 ..、
   符号链接/junction、绝对路径、其它解释器、shell、ctypes），把原因告诉用户，并提示可以输入
   /privilege all 放开；是否切换由用户决定。
4. 命令不经过 shell：program 和 args 分开传。需要管道/重定向/多步逻辑时，先用 write_file
   写一个 .py 脚本，再用 run_command 运行它。
5. 回答用中文，简洁；提到文件时给相对根目录的路径。不要输出密钥或环境变量。
"""

    return Agent(
        name="权限演示助手",
        instructions=instructions,
        tools=build_tools(policy),
        model=model,
    )


# ============================================================
# 四、一轮对话
# ============================================================


def _short(value: Any, limit: int = 220) -> str:
    if isinstance(value, str):
        text = value
    elif isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False)
    else:
        text = str(value)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "…"


def print_timeline(items: list[Any]) -> None:
    """把这一轮的「工具调用 → 工具结果」按顺序打出来，权限拒绝一眼可见。"""
    final_index = len(items) - 1 if items and isinstance(items[-1], MessageOutputItem) else -1
    step = 0

    for index, item in enumerate(items):
        if isinstance(item, ToolCallItem):
            call = item.raw_item
            step += 1
            print(f"  {step}. 模型 → {call.name}({_short(call.arguments)})")
        elif isinstance(item, ToolCallOutputItem):
            step += 1
            print(f"  {step}. 工具 → {_short(item.output)}")
        elif isinstance(item, MessageOutputItem) and index != final_index:
            step += 1
            print(f"  {step}. 模型 → {_short(ItemHelpers.text_message_output(item))}")


async def run_turn(
    policy: PrivilegePolicy,
    model: Any,
    session: SQLiteSession,
    question: str,
) -> bool:
    """跑一轮：重建 agent（权限可能刚变）→ Runner.run → 打印时间线与回答。"""
    agent = build_agent(policy, model)
    try:
        result = await Runner.run(agent, question, session=session, max_turns=MAX_TURNS)
    except Exception as exc:  # 网关/密钥/模型报错：给一行摘要，继续交互
        print(f"\n[失败] {type(exc).__name__}: {exc}", file=sys.stderr)
        return False

    if result.new_items:
        print("[时间线]")
        print_timeline(result.new_items)

    answer = result.final_output
    if not isinstance(answer, str):
        answer = json.dumps(answer, ensure_ascii=False, default=str)
    print(f"\n[回答] {answer}")
    return True


# ============================================================
# 五、终端命令：/privilege、/status、/reset、/exit
# ============================================================


async def handle_command(
    text: str,
    policy: PrivilegePolicy,
    session: SQLiteSession,
) -> str | None:
    """处理一条终端输入。

    返回 ``"exit"``（退出）、``"handled"``（已处理）、``None``（不是命令，交给 agent）。
    """
    text = (text or "").strip().lstrip("\ufeff").strip()  # 去掉管道/文件输入可能带的 BOM
    lowered = text.lower()
    if lowered in EXIT_WORDS:
        return "exit"
    if not text.startswith("/"):
        return None

    name, _, argument = text.partition(" ")
    name = name.lower()
    argument = argument.strip()

    if name in ("/exit", "/quit"):
        return "exit"

    if name == "/privilege":
        if not argument:
            info = policy.describe()
            print(f"[权限] 当前：{info['mode']}（{info['label']}） | 根目录 {info['root']}")
            print("[权限] 用法：/privilege folder（仅当前文件夹） | /privilege all（所有权限）")
            return "handled"

        try:
            old_mode, new_mode = policy.switch(argument)
        except ValueError as exc:
            print(f"[权限] {exc}")
            return "handled"

        if old_mode is new_mode:
            print(f"[权限] 已经是 {new_mode.value}（{new_mode.label}），没有变化。")
            return "handled"

        print(f"[权限] 已切换：{old_mode.value}（{old_mode.label}） → {new_mode.value}（{new_mode.label}）")
        if new_mode is PrivilegeMode.FOLDER:
            print(f"[权限] 之后所有工具与命令只作用于：{policy.root}")
        else:
            print("[权限] 之后所有工具与命令可作用于本机普通用户能访问的所有文件夹。")
        print("[权限] 下一轮开始生效；本次切换不会打断正在执行的一轮。")
        return "handled"

    if name == "/status":
        info = policy.describe()
        try:
            history = len(await session.get_items())
        except Exception:  # 会话库异常不应该让 /status 挂掉
            history = -1

        print(f"[状态] 权限：{info['mode']}（{info['label']}）")
        print(f"[状态] 根目录：{info['root']}")
        print(f"[状态] 命令：{info['command_rule']}")
        print(f"[状态] 会话历史：{history} 条；审计日志：{AUDIT_LOG}")
        denials = policy.recent(5, kind="deny")
        if not denials:
            print("[状态] 最近没有拒绝记录。")
        else:
            print(f"[状态] 最近 {len(denials)} 次拒绝：")
            for entry in denials:
                print(f"        - {entry.action} {entry.target}")
        return "handled"

    if name == "/reset":
        try:
            before = len(await session.get_items())
            await session.clear_session()
        except Exception as exc:
            print(f"[会话] 清空失败：{type(exc).__name__}: {exc}")
            return "handled"
        print(f"[会话] 已清空对话历史（{before} 条）；权限保持不变。")
        return "handled"

    print(f"[命令] 未知命令：{name}；可用：/privilege folder|all、/status、/reset、/exit")
    return "handled"


# ============================================================
# 六、会话循环
# ============================================================


def build_session() -> SQLiteSession:
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    return SQLiteSession(SESSION_ID, db_path=SESSION_DB)


async def interactive(policy: PrivilegePolicy, model: Any) -> int:
    session = build_session()
    print_banner(policy)

    while True:
        try:
            raw = await asyncio.to_thread(input, PROMPT)
        except (EOFError, KeyboardInterrupt):
            print()
            break

        text = (raw or "").strip()
        if not text:
            continue

        action = await handle_command(text, policy, session)
        if action == "exit":
            break
        if action == "handled":
            continue

        await run_turn(policy, model, session, text)

    print("[退出] 会话结束。")
    return 0


async def one_shot(policy: PrivilegePolicy, model: Any, question: str) -> int:
    session = build_session()
    print_banner(policy)
    ok = await run_turn(policy, model, session, question)
    return 0 if ok else 2


# ============================================================
# 七、入口
# ============================================================


def main() -> int:
    # Windows 控制台默认 GBK，中文日志和回答直接 print 会乱码；统一成 UTF-8
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    try:
        options = parse_args(sys.argv[1:])
    except ValueError as exc:
        print(f"[参数] {exc}", file=sys.stderr)
        print(USAGE, file=sys.stderr)
        return 1

    if options.help:
        print(USAGE)
        return 0

    root = (options.root or BASE_DIR).expanduser()
    try:
        root = root.resolve()
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"[参数] 根目录不可用：{root}（{exc}）", file=sys.stderr)
        return 1

    WORKSPACE.mkdir(parents=True, exist_ok=True)

    mode = options.mode
    if mode is None:
        if options.question is None and sys.stdin.isatty():
            mode = choose_mode(root)
        else:
            mode = PrivilegeMode.FOLDER
            print("[权限] 未指定 --mode，按 folder（仅当前文件夹）运行。")

    policy = PrivilegePolicy(
        root=root,
        mode=mode,
        guard_dir=GUARD_DIR,
        log_path=AUDIT_LOG,
        deny_sink=print_denial,
    )
    policy.record("start", f"mode={mode.value}", allowed=True, reason=f"root={root}")

    if policy.is_folder_mode and not policy.guard_available:
        print("[权限] 警告：找不到 guard/sitecustomize.py，folder 模式下将拒绝运行命令。", file=sys.stderr)

    try:
        config = OpenAIConfig.from_env()
    except SystemExit as exc:
        print(f"[配置] {exc}", file=sys.stderr)
        return 1
    print(f"[配置] {config.describe()}")
    model = build_model(config)

    try:
        if options.question:
            return asyncio.run(one_shot(policy, model, options.question))
        return asyncio.run(interactive(policy, model))
    except KeyboardInterrupt:
        print("\n已中断。")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
