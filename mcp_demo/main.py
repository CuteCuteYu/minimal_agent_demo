"""mcp_demo：OpenAI Agents SDK + MCP 的最小闭环（带终端交互）。

这个 demo 只有一条主线：**agent 代码里没有任何工具实现**。
模型能调用哪些工具、这些工具怎么启动，全部写在同目录的 ``mcp.json`` 里。
``main.py`` 只做三件事：

1. 读 ``mcp.json``（``mcp_config.py``）并连接 server（``mcp_runtime.py``）；
2. 把能用的 server 交给 ``Agent(mcp_servers=...)``——模型一调工具，SDK 就把调用
   转成 MCP 请求发给 server，拿到结果再回填进对话历史；
3. 在终端里循环「读一行 → 处理（普通问题 / 斜杠命令）」。

和 ``function_call_demo`` 的区别只有一个「工具在哪里执行」：

* ``function_call_demo``：工具是 Python 函数，在 agent 进程里直接调用；
* ``mcp_demo``：工具在 server 进程 / 远端，agent 只发 JSON-RPC 请求。

运行：

    uv run python main.py                       # 交互式终端（推荐）
    uv run python main.py "A1003 发货了吗？"     # 只问这一句，答完退出
    uv run python main.py --list                # 只连接并列工具，不调用模型、不需要密钥
    uv run python main.py --config other.json   # 换一份配置（默认用同目录 mcp.json）

终端命令：

    /mcps     查看 MCP 配置：配置文件、每个 server 的启动方式、连接状态、工具清单
    /reload   重新读取 mcp.json 并重连（改完配置不用重启进程）
    /clear    清空会话上下文（MCP 连接保持不变）
    /help     显示帮助
    /exit     退出（Ctrl+C / Ctrl+D 也行）

启动时的错误处理：配置读不出来、某个 server 起不来、连上了但工具清单拉不到，
都只降级、不崩溃——横幅里会说清楚哪个 server 出了什么问题、下一步怎么办，
剩下的 server 照常工作；全部不可用时进入「降级模式」，仍可对话但不会编造订单数据。

退出码：0 = 正常；1 = 启动参数或配置错误；2 = 运行失败（无可用 server / 网络 / 模型报错）。
"""

from __future__ import annotations

import asyncio  # Runner.run / MCP 连接都是异步的
import json  # 工具结果不是文本时，兜底序列化
import sys  # 命令行参数 + 重设控制台编码
from pathlib import Path  # --config 路径
from typing import Any, Callable  # 时间线里的类型不固定；read 可注入（便于单测）

from agents import Agent, ItemHelpers, Runner  # SDK 最小三件套
from agents.items import MessageOutputItem, ToolCallItem, ToolCallOutputItem

from config import OpenAIConfig, build_model  # 环境变量 → 兼容网关模型
from mcp_config import default_config_path  # 默认配置文件位置（与 main.py 同级）
from mcp_runtime import McpRuntime  # 配置 → 连接 → 状态 / 诊断

INSTRUCTIONS = (
    "你是一个订单助手。订单数据只能通过 MCP 工具查询（工具名带服务前缀，"
    "例如 mcp_orders__get_order、mcp_orders__list_orders），不要凭印象编造。"
    "先给结论，再列关键字段：订单号、客户、金额、状态。"
)

# 一个 server 都用不了时追加的约束：宁可说“查不了”，也不许编数据
NO_TOOLS_NOTE = (
    "注意：当前没有任何可用的 MCP 工具。如果用户问订单、金额、状态这类数据，"
    "直接说明工具当前不可用、请检查 mcp.json 后输入 /reload，不要编造任何订单信息。"
)

PROMPT = "mcp> "

HELP = """终端命令：
  /mcps     查看 MCP 配置：配置文件、每个 server 的启动方式、连接状态、工具清单
  /reload   重新读取 mcp.json 并重连（改完配置不用重启进程）
  /clear    清空会话上下文（MCP 连接保持不变）
  /help     显示本帮助
  /exit     退出（Ctrl+C / Ctrl+D 也行）

其余输入都当作问题发给 agent，例如：订单 A1001 买了什么？"""

USAGE = """用法：
  python main.py                 进入交互式终端（输入 /mcps 查看 MCP 配置）
  python main.py "问题..."        只问这一句，答完退出
  python main.py --list          只连接 MCP server 并列出工具，不调用模型、不需要密钥
  python main.py --config FILE   指定另一份 mcp.json

终端里可用：/mcps  /reload  /clear  /help  /exit

只改 mcp.json 就能增删 MCP server，main.py 一行都不用动。"""


# ============================================================
# 一、时间线：这次调用是不是真走了 MCP，一眼能看出来
# ============================================================


def _compact(text: str, limit: int) -> str:
    """压成一行（时间线要能一眼扫完），太长就截断。"""
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "…"


def _render_result(output: Any, limit: int = 400) -> str:
    """MCP 工具结果是 content 片段列表（TextContent 等），只取其中的文本。"""
    if isinstance(output, list):
        texts = [
            part["text"]
            for part in output
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        ]
        if texts:
            return _compact(" | ".join(texts), limit)
    if isinstance(output, dict) and isinstance(output.get("text"), str):
        return _compact(output["text"], limit)
    if isinstance(output, str):
        return _compact(output, limit)
    return _compact(json.dumps(output, ensure_ascii=False, default=str), limit)


def print_timeline(items: list[Any]) -> None:
    """按发生顺序打印每一步（只打本轮新增的记录）。

    最后一条 MessageOutputItem 是最终回答，留给 ``[回答]`` / ``[结论]``，这里不重复。
    """
    final_index = len(items) - 1 if items and isinstance(items[-1], MessageOutputItem) else -1
    step = 0

    for index, item in enumerate(items):
        if isinstance(item, ToolCallItem):
            call = item.raw_item  # 模型给出的调用请求：工具名 + JSON 参数字符串
            step += 1
            print(f"  {step}. 模型 → 调用 {call.name}({_compact(call.arguments, 240)})")
        elif isinstance(item, ToolCallOutputItem):
            # MCP server 返回、再被 SDK 整理成 content 片段的结果
            step += 1
            print(f"  {step}. MCP  → 结果 {_render_result(item.output)}")
        elif isinstance(item, MessageOutputItem) and index != final_index:
            step += 1
            print(f"  {step}. 模型 → 中间说明 {_compact(ItemHelpers.text_message_output(item), 200)}")


# ============================================================
# 二、一轮问答：模型 → MCP 工具 → 回填 → 最终回答
# ============================================================


def make_agent(runtime: McpRuntime, model: Any) -> Agent:
    """每一轮按「当前能用的 server」重建 Agent：/reload 之后新工具立刻生效。"""
    instructions = INSTRUCTIONS if runtime.usable else INSTRUCTIONS + NO_TOOLS_NOTE
    return Agent(
        name="订单助手",
        instructions=instructions,
        mcp_servers=runtime.usable,  # 关键一行：工具来源是 MCP server，不是 Python 函数
        # 工具名加 server 前缀（mcp_orders__get_order），多个 server 同名工具也不冲突
        mcp_config={"include_server_in_tool_names": True},
        model=model,
    )


async def ask(agent: Agent, history: list[Any], question: str) -> tuple[str, list[Any]]:
    """问一句：历史 + 新问题 → 模型；返回（回答，更新后的历史）。"""
    print("[时间线]")
    # max_turns 限制「模型 ↔ 工具」往返次数，防止模型无限调工具
    result = await Runner.run(
        agent,
        [*history, {"role": "user", "content": question}],
        max_turns=10,
    )
    print_timeline(result.new_items)
    return str(result.final_output), result.to_input_list()


async def ask_once(runtime: McpRuntime, question: str) -> int:
    """非交互模式：连好 server，问一句就退出。"""
    try:
        openai = OpenAIConfig.from_env()
    except SystemExit as exc:  # 缺 OPENAI_* 变量
        print(f"[失败] {exc}", file=sys.stderr)
        return 2
    print(f"[模型] {openai.describe()}")

    agent = make_agent(runtime, build_model(openai))
    print(f"[提问] {question}")
    try:
        answer, _ = await ask(agent, [], question)
    except Exception as exc:  # noqa: BLE001 - 网关 / 密钥 / 模型报错：一行摘要即可
        print(f"\n[失败] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    print(f"\n[结论] {answer}")
    return 0


# ============================================================
# 三、交互式终端
# ============================================================


def _read_line(prompt: str) -> str:
    return input(prompt)


def _build_model_once() -> Any | None:
    """首次提问时才加载模型配置：/mcps、/reload 不需要密钥也能用。"""
    try:
        openai = OpenAIConfig.from_env()
    except SystemExit as exc:
        print(f"[失败] {exc}", file=sys.stderr)
        return None
    print(f"[模型] {openai.describe()}")
    return build_model(openai)


async def repl(runtime: McpRuntime, *, read: Callable[[str], str] = _read_line) -> int:
    """终端主循环：斜杠命令 + 普通提问；MCP 连接在整段会话里保持。"""
    runtime.report_startup(interactive=True)

    model: Any | None = None
    history: list[Any] = []

    while True:
        try:
            raw = read(PROMPT)
        except (EOFError, KeyboardInterrupt):
            print()
            break

        line = raw.strip()
        if not line:
            continue

        command = line.split()[0].lower()

        if command in {"/exit", "/quit"}:
            break
        if command in {"/help", "/?"}:
            print(HELP)
            continue
        if command == "/mcps":
            runtime.render()
            continue
        if command == "/clear":
            history.clear()
            print("[会话] 已清空上下文（MCP 连接保持不变）。")
            continue
        if command == "/reload":
            print("[重连] 重新读取 mcp.json …")
            if await runtime.load(reload=True):
                runtime.report_reload()
            continue
        if line.startswith("/"):
            print(f"[命令] 未知命令 {command}；输入 /help 查看可用命令。")
            continue

        # ---- 普通提问 ----
        if model is None:
            model = _build_model_once()
            if model is None:
                continue

        try:
            answer, history = await ask(make_agent(runtime, model), history, line)
        except Exception as exc:  # noqa: BLE001 - 单轮失败不结束会话
            print(f"[失败] {type(exc).__name__}: {exc}", file=sys.stderr)
            continue

        print(f"\n[回答] {answer}\n")

    print("再见。")
    return 0


# ============================================================
# 四、入口：参数解析
# ============================================================


def parse_args(argv: list[str]) -> tuple[str | None, Path, bool] | int:
    """解析命令行；返回 (问题, 配置路径, 是否只看工具)，参数有问题时直接返回退出码。"""
    config_path = default_config_path()
    list_only = False
    words: list[str] = []

    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg in {"-h", "--help"}:
            print(USAGE)
            return 0
        if arg in {"-l", "--list"}:
            list_only = True
        elif arg == "--config":
            index += 1
            if index >= len(argv):
                print("--config 后面要跟一个文件路径", file=sys.stderr)
                return 1
            config_path = Path(argv[index]).expanduser()
        elif arg.startswith("--config="):
            config_path = Path(arg.split("=", 1)[1]).expanduser()
        elif arg.startswith("-"):
            print(f"未知参数：{arg}\n\n{USAGE}", file=sys.stderr)
            return 1
        else:
            words.append(arg)  # 其余都当作问题的一部分，可以带空格
        index += 1

    question = " ".join(words) or None
    return question, config_path, list_only


async def run(question: str | None, config_path: Path, *, list_only: bool) -> int:
    runtime = McpRuntime(config_path)
    try:
        await runtime.load()

        if list_only:
            runtime.render()
            if runtime.config_error:
                return 1
            return 0 if runtime.usable else 2

        if question is not None:
            runtime.report_startup(interactive=False)
            if runtime.config_error:
                return 1
            if not runtime.usable:
                print("[失败] 没有可用的 MCP 工具；改好 mcp.json 后再试。", file=sys.stderr)
                return 2
            return await ask_once(runtime, question)

        return await repl(runtime)
    finally:
        await runtime.close()


def main() -> int:
    # Windows 控制台默认 GBK，中文日志直接 print 会乱码；统一成 UTF-8
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    parsed = parse_args(sys.argv[1:])
    if isinstance(parsed, int):
        return parsed
    question, config_path, list_only = parsed

    try:
        return asyncio.run(run(question, config_path, list_only=list_only))
    except KeyboardInterrupt:
        print("\n已中断。")
        return 130
    except SystemExit as exc:
        # OpenAIConfig.from_env 用 SystemExit 报「缺环境变量」这类配置错误
        print(f"[失败] {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - 网关 / 密钥 / 模型报错：一行摘要即可
        print(f"\n[失败] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
