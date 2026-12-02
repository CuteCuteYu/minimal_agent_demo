"""离线单测（不调用模型）：配置解析、占位符、错误提示、真实 MCP 连接、终端命令。

为什么这些点必须锁住：

* **配置解析**错一次，用户改 mcp.json 就变成了「改了没反应」——最难查的一类问题；
* **占位符**错一次，子进程拿到的是字面量 ``${PYTHON}``，报错信息还看不出原因；
* **连接 + 工具回填**错一次，模型看到的工具清单是空的，于是它自己编答案；
* **启动降级**错一次，一个 server 配错就把整个终端炸掉，用户连 /mcps 都进不去。

除了会真的拉起 ``demo_server.py`` 子进程（仍不联网），其余全是纯本地逻辑，
跑完约 10 秒。

运行：uv run python test_units.py
"""

from __future__ import annotations

import asyncio  # MCP 连接 / Runner.run 都是异步的
import contextlib  # 测试里吞掉运行时打印的横幅
import io  # 同上：把 stdout 收进字符串
import json  # 造临时配置、解析工具结果
import logging  # 调低 SDK 的预期日志级别
import os  # 比对 server 的 pid
import sys  # 重设控制台编码
import tempfile  # 造临时 mcp.json
from pathlib import Path  # 路径比较
from typing import Any  # 假模型的方法签名按 SDK 原样标注

from agents import Agent, ModelResponse, Runner, Usage  # 跑一轮用的全部零件
from agents import set_tracing_disabled  # 单测不上报 trace
from agents.mcp import MCPServerStdio, MCPServerStreamableHttp
from agents.models.interface import Model  # 假模型要实现的接口
from openai.types.responses import (  # 假模型要造的响应对象
    ResponseOutputMessage,
    ResponseOutputText,
)

import demo_server  # 被测的 MCP server（同目录）
import main as cli  # 被测入口（终端循环）
import mcp_config  # 被测的配置层（同目录）
import mcp_runtime  # 被测的运行时（连接 / 降级 / 重连）

HERE = Path(__file__).resolve().parent


# ============================================================
# 一、工具函数
# ============================================================


def write_config(text: str) -> Path:
    """把一段 JSON 写进临时目录的 mcp.json，返回路径（用 remove_config 清理）。"""
    tmp = tempfile.mkdtemp(prefix="mcp_demo_")
    path = Path(tmp) / "mcp.json"
    path.write_text(text, encoding="utf-8")
    return path


def remove_config(path: Path) -> None:
    """删掉临时配置和它所在的临时目录。"""
    path.unlink(missing_ok=True)
    path.parent.rmdir()


def expect_error(text: str, needle: str) -> None:
    """配置有问题时必须抛 McpConfigError，且报错里点名问题所在。"""
    path = write_config(text)
    try:
        mcp_config.load_config(path)
    except mcp_config.McpConfigError as exc:
        message = str(exc)
    else:
        raise AssertionError(f"应当报 McpConfigError，配置：{text}")
    finally:
        remove_config(path)
    assert needle in message, f"报错里没有 {needle!r}：{message}"


def quiet(coro: Any) -> Any:
    """跑协程的同时吞掉运行时打印（状态横幅），只留断言失败信息。"""
    with contextlib.redirect_stdout(io.StringIO()):
        return asyncio.run(coro)


# ============================================================
# 二、配置：默认 mcp.json 到底被解析成了什么
# ============================================================


def test_default_config() -> None:
    """默认 mcp.json → 一个 stdio server，命令和脚本路径都已经展开。"""
    config = mcp_config.load_config()  # 不传路径：用 main.py 同目录的 mcp.json

    assert config.path == HERE / "mcp.json"
    assert config.disabled == []
    assert [server.name for server in config.servers] == ["orders"]

    server = config.servers[0]
    assert isinstance(server, MCPServerStdio)
    # ${PYTHON} → 当前解释器：保证 server 和 agent 用同一套依赖
    assert server.params.command == sys.executable
    # ${CWD} → mcp.json 所在目录，而不是启动 main.py 时所在的目录
    assert Path(server.params.args[0]) == HERE / "demo_server.py"
    assert server.cache_tools_list is True  # 默认缓存工具清单
    assert mcp_config.transport_name(server) == "stdio"

    # /mcps 里显示的「启动」一行：命令 + 参数
    assert str(HERE / "demo_server.py") in mcp_config.describe_server(server)


def test_placeholders() -> None:
    """${PYTHON} / ${CWD} / ${ENV:...} 三种占位符都要换成真实值。"""
    path = write_config(
        json.dumps(
            {
                "mcpServers": {
                    "x": {
                        "command": "${PYTHON}",
                        "args": ["${CWD}/a.py", "--token", "${ENV:DEMO_TOKEN}"],
                        "env": {"TOKEN": "${ENV:DEMO_TOKEN}"},
                        "cwd": "sub",
                    }
                }
            }
        )
    )
    try:
        server = mcp_config.load_config(path, environ={"DEMO_TOKEN": "abc"}).servers[0]
    finally:
        pass

    assert server.params.command == sys.executable
    # 临时目录可能是 8.3 短路径，比较前先 resolve()
    assert Path(server.params.args[0]) == (path.parent / "a.py").resolve()
    assert server.params.args[1:] == ["--token", "abc"]
    assert server.params.env == {"TOKEN": "abc"}
    # 相对 cwd 按 mcp.json 所在目录解析
    assert Path(server.params.cwd) == (path.parent / "sub").resolve()

    # 变量没设置时必须报错，而不是悄悄传个空串给子进程
    expect_error(
        '{"mcpServers": {"x": {"command": "${PYTHON}", "args": ["${ENV:DEMO_MISSING}"]}}}',
        "DEMO_MISSING",
    )
    remove_config(path)


def test_remote_and_disabled() -> None:
    """url 型配置走 HTTP；enabled: false 只跳过、不报错。"""
    path = write_config(
        json.dumps(
            {
                "servers": {  # VS Code 风格的根键也认
                    "remote": {
                        "url": "https://example.com/mcp",
                        "headers": {"Authorization": "Bearer ${ENV:DEMO_TOKEN}"},
                    },
                    "off": {"enabled": False, "command": "whatever"},
                    "local": {"command": "${PYTHON}", "args": ["x.py"]},
                }
            }
        )
    )
    try:
        config = mcp_config.load_config(path, environ={"DEMO_TOKEN": "t0ken"})
    finally:
        remove_config(path)

    assert config.disabled == ["off"]
    assert [server.name for server in config.servers] == ["remote", "local"]

    remote, local = config.servers
    assert isinstance(remote, MCPServerStreamableHttp)
    assert remote.params == {
        "url": "https://example.com/mcp",
        "headers": {"Authorization": "Bearer t0ken"},
    }
    assert mcp_config.transport_name(remote) == "streamable-http"
    assert isinstance(local, MCPServerStdio)

    # /mcps 只显示 header 名字，绝不把 token 打到终端里
    described = mcp_config.describe_server(remote)
    assert "example.com" in described and "Authorization" in described
    assert "t0ken" not in described


def test_config_errors() -> None:
    """常见的配置错误：每条都要能指着文件说清楚错在哪。"""
    expect_error('{"mcpServers": ', "不是合法 JSON")
    expect_error("{}", "mcpServers")
    expect_error('{"mcpServers": {"a": {"command": "x", "args": "-y"}}}', "args")
    expect_error('{"mcpServers": {"a": {}}}', "command")
    expect_error('{"mcpServers": {"a": {"command": "x", "transport": "websocket"}}}', "transport")
    expect_error('{"mcpServers": {"a": {"url": "ftp://example.com"}}}', "http://")
    expect_error('{"mcpServers": {"a": {"command": "x", "enabled": "no"}}}', "enabled")


def test_missing_file() -> None:
    """配置文件不存在时，提示要告诉用户「放在哪」。"""
    try:
        mcp_config.load_config(HERE / "不存在的.json")
    except mcp_config.McpConfigError as exc:
        assert "mcp.json" in str(exc)
    else:
        raise AssertionError("文件不存在时应当报错")


# ============================================================
# 三、server 本身：数据逻辑直接调（不经过 MCP 协议）
# ============================================================


def test_server_data() -> None:
    """工具函数就是普通 Python 函数，可以脱离 MCP 直接测数据逻辑。"""
    assert len(demo_server.list_orders()) == 4
    assert {row["order_id"] for row in demo_server.list_orders("shipped")} == {"A1001", "A1003"}
    assert {row["order_id"] for row in demo_server.list_orders("已发货")} == {"A1001", "A1003"}

    order = demo_server.get_order("a1003")  # 订单号大小写不敏感
    assert order["customer"] == "王强"
    assert order["total"] == 504.0  # 3 × 129 + 3 × 39
    assert order["items"][0]["name"] == "无线鼠标"

    try:
        demo_server.get_order("A999")
    except ValueError as exc:
        assert "A999" in str(exc)
    else:
        raise AssertionError("查不到的订单应当抛 ValueError")


# ============================================================
# 四、协议：真的拉起子进程，走一遍 stdio JSON-RPC
# ============================================================


def test_mcp_stdio_roundtrip() -> None:
    """连接 demo_server.py：列工具、调工具，结果由「另一个进程」算出来。"""

    async def scenario() -> None:
        server = mcp_config.load_config().servers[0]
        async with server:  # 进入上下文 = 启动子进程 + 初始化会话
            tools = await server.list_tools()
            assert {tool.name for tool in tools} == {"list_orders", "get_order", "server_time"}

            result = await server.call_tool("get_order", {"order_id": "A1001"})
            text = result.content[0].text  # MCP 返回的是 content 片段
            data = json.loads(text)
            assert data["customer"] == "张伟"
            assert data["total"] == 998.0

            # server_time 里的 pid 必须不是当前进程：工具确实跑在子进程里
            time_result = await server.call_tool("server_time", {})
            assert json.loads(time_result.content[0].text)["pid"] != os.getpid()

    asyncio.run(scenario())


class FakeModel(Model):
    """假模型：只记录它看到的工具清单，然后直接给一句最终回答。

    它证明了最关键的一件事：MCP server 上的工具，真的被 SDK 变成了模型可见的工具。
    """

    def __init__(self) -> None:
        self.tool_names: list[str] = []
        self.calls = 0

    async def get_response(
        self,
        system_instructions: str | None,
        input: Any,
        model_settings: Any,
        tools: list[Any],
        output_schema: Any,
        handoffs: list[Any],
        tracing: Any,
        *,
        previous_response_id: str | None = None,
        conversation_id: str | None = None,
        prompt: Any = None,
    ) -> ModelResponse:
        self.calls += 1
        self.tool_names = [tool.name for tool in tools]
        return ModelResponse(
            output=[
                ResponseOutputMessage(
                    id="msg_1",
                    content=[
                        ResponseOutputText(
                            text="（假模型）已收到工具清单。",
                            type="output_text",
                            annotations=[],
                        )
                    ],
                    role="assistant",
                    status="completed",
                    type="message",
                )
            ],
            usage=Usage(),
            response_id="resp_1",
        )

    async def stream_response(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError("本 demo 只用非流式接口")


def test_agent_sees_mcp_tools() -> None:
    """Agent(mcp_servers=...) 之后，模型拿到的工具名是 mcp_<server>__<tool>。"""

    async def scenario() -> tuple[list[str], str]:
        server = mcp_config.load_config().servers[0]
        async with server:
            model = FakeModel()
            agent = Agent(
                name="测试助手",
                instructions="按需调用工具",
                mcp_servers=[server],
                mcp_config={"include_server_in_tool_names": True},
                model=model,
            )
            result = await Runner.run(agent, "有哪些订单？")
            return model.tool_names, result.final_output

    names, output = asyncio.run(scenario())
    assert set(names) == {
        "mcp_orders__list_orders",
        "mcp_orders__get_order",
        "mcp_orders__server_time",
    }, names
    assert output == "（假模型）已收到工具清单。"


# ============================================================
# 五、运行时：启动加载 / 单点失败降级 / 重连（终端启动时的错误处理）
# ============================================================


def test_runtime_load_ok() -> None:
    """正常配置：一个可用 server、3 个工具。"""

    async def scenario() -> None:
        runtime = mcp_runtime.McpRuntime(HERE / "mcp.json")
        try:
            assert await runtime.load() is True
            assert [server.name for server in runtime.usable] == ["orders"]

            state = runtime.states["orders"]
            assert state.usable
            assert len(state.tools) == 3
            assert str(HERE / "demo_server.py") in state.target

            assert "可用 1" in runtime.summary()
            assert runtime.total_tools == 3
            assert runtime.failed == []
        finally:
            await runtime.close()

    quiet(scenario())


def test_runtime_partial_failure() -> None:
    """一个 server 起不来：只降级那一个，其余照常进 Agent。"""
    path = write_config(
        json.dumps(
            {
                "mcpServers": {
                    "orders": {
                        "command": sys.executable,
                        "args": [str(HERE / "demo_server.py")],
                    },
                    "broken": {"command": "definitely-not-a-real-binary-xyz"},
                }
            }
        )
    )

    async def scenario() -> tuple[list[str], mcp_runtime.ServerState]:
        runtime = mcp_runtime.McpRuntime(path)
        try:
            assert await runtime.load() is True
            return [server.name for server in runtime.usable], runtime.states["broken"]
        finally:
            await runtime.close()

    try:
        usable, broken = quiet(scenario())
    finally:
        remove_config(path)

    assert usable == ["orders"]
    assert not broken.usable
    assert broken.error_kind == mcp_runtime.CONNECT_FAILED
    assert broken.error  # 例如 [WinError 2] 系统找不到指定的文件
    assert "手动执行" in mcp_runtime.McpRuntime.diagnose(broken)


def test_runtime_bad_reload_keeps_connection() -> None:
    """/reload 读到坏配置：保留上一次的连接，不把已经跑通的会话弄挂。"""
    path = write_config(
        json.dumps(
            {
                "mcpServers": {
                    "orders": {
                        "command": sys.executable,
                        "args": [str(HERE / "demo_server.py")],
                    }
                }
            }
        )
    )

    async def scenario() -> tuple[bool, str | None, int]:
        runtime = mcp_runtime.McpRuntime(path)
        try:
            assert await runtime.load() is True
            path.write_text("{ 这不是合法 JSON", encoding="utf-8")
            rebuilt = await runtime.load(reload=True)
            return rebuilt, runtime.config_error, len(runtime.usable)
        finally:
            await runtime.close()

    try:
        rebuilt, error, usable = quiet(scenario())
    finally:
        remove_config(path)

    assert rebuilt is False  # 没有按新配置重建
    assert error and "不是合法 JSON" in error
    assert usable == 1  # 旧连接还在


async def run_repl_lines(runtime: mcp_runtime.McpRuntime, lines: list[str]) -> tuple[int, str]:
    """跑一段终端会话：用固定输入替代键盘，返回（退出码，打印内容）。"""
    pending = list(lines)

    def fake_read(prompt: str) -> str:
        if not pending:
            raise EOFError
        return pending.pop(0)

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = await cli.repl(runtime, read=fake_read)
    return code, out.getvalue()


def test_repl_commands() -> None:
    """终端命令：/mcps 看配置、/help 有帮助、/reload 重连、/clear 清上下文。"""

    async def scenario() -> tuple[int, str]:
        runtime = mcp_runtime.McpRuntime(HERE / "mcp.json")
        try:
            assert await runtime.load() is True
            return await run_repl_lines(runtime, ["/mcps", "/help", "/reload", "/nope", "/clear", "/exit"])
        finally:
            await runtime.close()

    code, text = quiet(scenario())
    assert code == 0
    assert "[配置]" in text and "orders" in text  # /mcps
    assert "终端命令" in text  # /help
    assert "[状态]" in text  # /reload 的结果
    assert "未知命令" in text  # /nope 被兜住
    assert "已清空上下文" in text
    assert "再见" in text


def test_repl_degraded_bad_config() -> None:
    """配置就是坏的：仍然能进终端、能 /mcps 看错误、能 /exit 正常退出。"""

    async def scenario() -> tuple[int, str, bool]:
        path = write_config("{ 坏掉的 JSON")
        runtime = mcp_runtime.McpRuntime(path)
        try:
            loaded = await runtime.load()
            code, text = await run_repl_lines(runtime, ["/mcps", "/exit"])
            return code, text, loaded
        finally:
            await runtime.close()
            remove_config(path)

    code, text, loaded = quiet(scenario())
    assert loaded is False
    assert code == 0  # 降级不等于崩溃
    assert "[配置错误]" in text
    assert "降级" in text


# ============================================================
# 六、入口
# ============================================================

TESTS = [
    test_default_config,
    test_placeholders,
    test_remote_and_disabled,
    test_config_errors,
    test_missing_file,
    test_server_data,
    test_mcp_stdio_roundtrip,
    test_agent_sees_mcp_tools,
    test_runtime_load_ok,
    test_runtime_partial_failure,
    test_runtime_bad_reload_keeps_connection,
    test_repl_commands,
    test_repl_degraded_bad_config,
]


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    set_tracing_disabled(True)  # 只跑本地逻辑，不需要上报
    # MCP 子进程的 stderr 日志会转发到这里，单测里没必要看
    logging.getLogger("openai.agents").setLevel(logging.CRITICAL)
    logging.getLogger("mcp").setLevel(logging.CRITICAL)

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
