"""MCP 连接的生命周期：首次加载、/reload 重连、状态快照与错误诊断。

`main.py` 只关心两件事：``runtime.usable``（能用的 server 列表）用来建 Agent，
以及把 ``runtime`` 的渲染结果打给用户。至于「配置读不出来 / server 起不来 /
工具清单拉不到」分别意味着什么、该怎么提示，全部收在这个文件里。

这样分层的直接好处：终端层不需要认识 MCP 的任何细节，
换一个传输方式（stdio → http）只影响 ``mcp_config.py``，错误处理逻辑一行都不用改。
"""

from __future__ import annotations

import sys  # 重连提示走 stderr（不进 stdout 的正常输出流）
from dataclasses import dataclass, field  # 状态快照
from pathlib import Path  # 配置文件路径
from typing import Any  # 工具对象的类型不必写死

from agents.mcp import MCPServer, MCPServerManager

from mcp_config import (  # 只依赖「配置 → server」这一层
    LoadedConfig,
    McpConfigError,
    describe_server,
    load_config,
    transport_name,
)

# 单个 server 的启动 / 握手超时。npx 首次下载包会比较慢，留足 20 秒。
CONNECT_TIMEOUT_SECONDS = 20.0

# 两种失败原因分开记：给用户的建议完全不同
CONNECT_FAILED = "连接失败"
TOOLS_FAILED = "工具加载失败"


def first_line(exc: BaseException | str) -> str:
    """异常 / 多行文本只留第一行，终端里不刷屏。"""
    text = str(exc).strip() or type(exc).__name__
    return text.splitlines()[0]


def _print_block(tag: str, text: str) -> None:
    """打印多行信息：第一行带 [tag]，其余行缩进对齐。"""
    lines = str(text).strip().splitlines() or [""]
    print(f"[{tag}] {lines[0]}")
    for line in lines[1:]:
        print(f"        {line}")


@dataclass
class ServerState:
    """一个 server 本次加载的结果快照，启动横幅和 /mcps 都读它。"""

    name: str
    transport: str
    target: str  # 启动命令（stdio）或 URL（http/sse）
    connected: bool = False
    tools: list[Any] = field(default_factory=list)
    error_kind: str | None = None  # CONNECT_FAILED / TOOLS_FAILED
    error: str | None = None

    @property
    def usable(self) -> bool:
        """连上了、工具也拉到了，才交给 Agent——只连上但列不出工具的不算。"""
        return self.connected and self.error is None


class McpRuntime:
    """管理「配置 → 连接 → 工具清单」的全过程，并在重连时保持状态可回滚。"""

    def __init__(self, config_path: Path) -> None:
        self.config_path = Path(config_path).expanduser().resolve()
        self.config: LoadedConfig | None = None
        self.manager: MCPServerManager | None = None
        self.servers: list[MCPServer] = []  # 本次配置里所有启用的 server（含失败的）
        self.states: dict[str, ServerState] = {}  # 按名字索引的状态快照
        self.disabled: list[str] = []  # enabled = false 的名字
        self.usable: list[MCPServer] = []  # 真正交给 Agent 的
        self.config_error: str | None = None  # 配置层错误（读文件 / 解析 / 校验）

    # ---------- 查询 ----------

    @property
    def failed(self) -> list[ServerState]:
        return [state for state in self.states.values() if not state.usable]

    @property
    def total_tools(self) -> int:
        return sum(len(state.tools) for state in self.states.values() if state.usable)

    def summary(self) -> str:
        ok = len(self.states) - len(self.failed)
        return (
            f"server {len(self.states)} 个（可用 {ok} / 失败 {len(self.failed)}），"
            f"停用 {len(self.disabled)} 个，工具 {self.total_tools} 个"
        )

    @staticmethod
    def diagnose(state: ServerState) -> str:
        """把失败原因翻译成「下一步该干什么」。"""
        if state.error_kind == CONNECT_FAILED:
            return "命令/参数不对，或 server 启动就崩了；在终端手动执行上面那行『启动』命令能看到真实报错。"
        if state.error_kind == TOOLS_FAILED:
            return "server 连上了但工具清单拉不到：多半是启动太慢（超时），或往 stdout print() 破坏了 JSON-RPC。"
        return ""

    # ---------- 加载 / 重连 ----------

    async def load(self, *, reload: bool = False) -> bool:
        """读配置 → 连接 → 拉工具清单。

        返回 True 表示「按新配置重建了一次连接」。
        返回 False 有两种情况：
        * 首次加载就失败（此时 ``usable`` 为空，进入降级模式）；
        * /reload 时配置读失败——**保留上一次还能用的连接**，不让一个笔误把会话弄挂。
        """
        try:
            config = load_config(self.config_path)
        except McpConfigError as exc:
            self.config_error = str(exc)
            if reload and self.usable:
                _print_block("配置错误", self.config_error)
                print("[提示] 已保留上一次的连接；改好配置后再输入 /reload。")
            return False

        self.config_error = None
        await self.close()  # 重连前先拆掉旧连接
        self._reset()

        self.config = config
        self.disabled = list(config.disabled)

        if not config.servers:
            print("[提示] mcp.json 里没有启用的 server（全部 enabled = false？）", file=sys.stderr)
            return True

        manager = MCPServerManager(
            config.servers,
            connect_timeout_seconds=CONNECT_TIMEOUT_SECONDS,
        )
        try:
            await manager.connect_all()
        except Exception as exc:  # noqa: BLE001 - 兜底：连接阶段的意外异常不该炸掉终端
            self.config_error = f"连接 MCP server 时出错：{first_line(exc)}"
            try:
                await manager.cleanup_all()
            except Exception:  # noqa: BLE001 - 清理失败不影响已经打印的错误
                pass
            return False

        self.manager = manager
        self.servers = list(config.servers)

        for server in config.servers:
            await self._probe(server, manager)

        return True

    async def _probe(self, server: MCPServer, manager: MCPServerManager) -> None:
        """给一个 server 判定状态：连接失败 / 工具加载失败 / 可用。"""
        state = ServerState(
            name=server.name,
            transport=transport_name(server),
            target=describe_server(server),
        )

        error = manager.errors.get(server)
        if error is not None:
            state.error_kind = CONNECT_FAILED
            state.error = first_line(error)
        else:
            state.connected = True
            try:
                state.tools = await server.list_tools()
            except Exception as exc:  # noqa: BLE001 - 连上了但工具拉不到，降级但不拖垮其它 server
                state.error_kind = TOOLS_FAILED
                state.error = first_line(exc)

        self.states[state.name] = state
        if state.usable:
            self.usable.append(server)

    def _reset(self) -> None:
        self.config = None
        self.servers = []
        self.states = {}
        self.disabled = []
        self.usable = []

    async def close(self) -> None:
        """关掉所有连接（退出、重连、异常收尾都走这里），失败也不抛。"""
        manager, self.manager = self.manager, None
        if manager is None:
            return
        try:
            await manager.cleanup_all()
        except Exception:  # noqa: BLE001 - 退出路径上的清理失败不值得中断进程
            pass

    # ---------- 渲染 ----------

    def report_startup(self, *, interactive: bool = True) -> None:
        """进入终端时的横幅：先告诉用户现在能用什么、什么坏了、怎么办。"""
        print("=" * 64)
        print("mcp-demo：工具全部来自 mcp.json 的 agent 终端")
        print(f"配置文件：{self.config_path}")
        print("=" * 64)

        if self.config_error:
            _print_block("配置错误", self.config_error)
            print("[降级] 配置没读成功，本次没有任何 MCP 工具；修好 mcp.json 后输入 /reload。")
            print("[提示] /mcps 可以随时再看一次当前状态。")
            return

        for state in self.states.values():
            if state.usable:
                print(f"[就绪] {state.name}（{state.transport}）：{len(state.tools)} 个工具")

        for state in self.failed:
            print(f"[警告] {state.name}（{state.error_kind}）：{state.error}")
            print(f"       → {self.diagnose(state)}")

        for name in self.disabled:
            print(f"[跳过] {name}（enabled = false）")

        if not self.usable:
            print("[降级] 没有任何可用的 MCP 工具：可以对话，但订单查询会明确失败，不会编造数据。")

        if interactive:
            print("输入 /mcps 查看 MCP 配置，/reload 重新连接，/help 查看命令，/exit 退出。")

    def report_reload(self) -> None:
        """/reload 之后的简报：只讲变化，不重复整张配置表。"""
        print(f"[状态] {self.summary()}")
        for state in self.failed:
            print(f"[警告] {state.name}（{state.error_kind}）：{state.error}")
            print(f"       → {self.diagnose(state)}")
        for name in self.disabled:
            print(f"[跳过] {name}（enabled = false）")

        if self.usable:
            names = "、".join(
                tool.name for state in self.states.values() if state.usable for tool in state.tools
            )
            print(f"[就绪] 可用工具：{names}")
        else:
            print("[降级] 仍然没有可用工具；改好 mcp.json 后再输入 /reload。")

    def render(self) -> None:
        """/mcps：把配置、状态、工具清单一次性摊开。"""
        print(f"[配置] {self.config_path}")

        if self.config_error:
            _print_block("配置错误", self.config_error)
            if self.states:
                print("[提示] 上面是最近一次 /reload 的错误；当前展示的仍是上一次成功加载的连接。")

        print(f"[统计] {self.summary()}")

        for state in self.states.values():
            status = "可用" if state.usable else f"不可用（{state.error_kind}）"
            print(f"\n{state.name}  —  {status}")
            print(f"  传输：{state.transport}")
            print(f"  启动：{state.target}")
            if state.error:
                print(f"  错误：{state.error}")
                print(f"  建议：{self.diagnose(state)}")
            if state.usable:
                print(f"  工具：{len(state.tools)} 个")
                for tool in state.tools:
                    print(f"    - {tool.name}：{_tool_summary(tool)}")

        for name in self.disabled:
            print(f"\n{name}  —  已停用（enabled = false）")

        if not self.states and not self.disabled and not self.config_error:
            print("  （没有任何 server：mcpServers 是空的）")

        print("\n提示：改完 mcp.json 输入 /reload 重新读取；模型侧工具名是 mcp_<server>__<tool>。")


def _tool_summary(tool: Any, limit: int = 60) -> str:
    """工具描述的第一行，压成一行并截断。"""
    lines = (getattr(tool, "description", "") or "").strip().splitlines()
    text = " ".join(lines[0].split()) if lines else "(无描述)"
    return text if len(text) <= limit else text[:limit] + "…"
