"""把 ``mcp.json`` 翻译成 SDK 能直接用的 ``MCPServer`` 对象。

demo 里只有这个文件「懂」配置文件的格式，``main.py`` 拿到的永远是一组
已经构造好的 server 对象——它不关心对方是本地进程还是远程 HTTP 服务。

配置文件与 ``main.py`` 放在同一目录，格式兼容 Claude Desktop / Cursor /
VS Code 的常见写法：

    {
      "mcpServers": {
        "orders": {
          "command": "${PYTHON}",
          "args": ["${CWD}/demo_server.py"]
        }
      }
    }

支持的东西（其余字段一律忽略，方便直接从别的工具粘贴配置）：

* 根键：``mcpServers``（优先）或 ``servers``；
* 本地进程：``command`` / ``args`` / ``env`` / ``cwd``；
* 远程服务：``url`` / ``headers``，``transport`` 取 ``sse`` 或 ``http``；
* ``enabled: false``：临时停用一个 server，不用删配置；
* ``cache_tools_list``：是否缓存工具清单（默认 true，省掉重复的 list_tools 往返）；
* 三个占位符：``${PYTHON}``（当前解释器）、``${CWD}``（mcp.json 所在目录）、
  ``${ENV:变量名}``（读环境变量，用来放密钥，避免把 token 写进文件）。
"""

from __future__ import annotations

import json  # 解析 mcp.json
import os  # 占位符 ${ENV:...} 的默认来源
import re  # 占位符匹配
import sys  # ${PYTHON} 指向当前解释器
from dataclasses import dataclass  # 加载结果用不可变数据类承载
from pathlib import Path  # 配置文件路径
from typing import Any, Mapping  # 类型标注

from agents.mcp import MCPServer, MCPServerSse, MCPServerStdio, MCPServerStreamableHttp

CONFIG_NAME = "mcp.json"  # 默认文件名：与 main.py 同级

# 两种根键写法：Claude Desktop 用 mcpServers，VS Code 用 servers
ROOT_KEYS = ("mcpServers", "servers")

# url 型配置里，这些 transport 别名都当成「流式 HTTP」处理
_STREAMABLE_HTTP_ALIASES = frozenset({"http", "streamable-http", "streamable_http", "streamablehttp"})

_PLACEHOLDER = re.compile(r"\$\{([^{}]+)\}")  # ${PYTHON} / ${CWD} / ${ENV:NAME}


class McpConfigError(Exception):
    """配置有问题时抛出：消息是给人看的，调用方直接打印即可，不需要堆栈。"""


@dataclass(frozen=True)
class LoadedConfig:
    """一次成功加载的结果。"""

    path: Path  # 实际读的配置文件
    servers: list[MCPServer]  # 已构造好、还没连接的 server
    disabled: list[str]  # 写了 enabled: false 的名字，只用于日志


def default_config_path() -> Path:
    """默认配置文件：与 main.py 同目录的 mcp.json（不受当前工作目录影响）。"""
    return Path(__file__).resolve().parent / CONFIG_NAME


def transport_name(server: MCPServer) -> str:
    """给日志用的传输名；不认识的子类就退化成类名。"""
    if isinstance(server, MCPServerStdio):
        return "stdio"
    if isinstance(server, MCPServerSse):
        return "sse"
    if isinstance(server, MCPServerStreamableHttp):
        return "streamable-http"
    return type(server).__name__


def _tidy_path(text: str) -> str:
    """只给展示用：把 `${CWD}/x` 这种「反斜杠 + 正斜杠」混排的路径统一一下。

    不做真正的路径处理，也不碰 URL（``https://`` 里的斜杠必须原样保留）。
    """
    if "\\" in text and "/" in text and "://" not in text:
        return os.path.normpath(text)
    return text


def describe_server(server: MCPServer) -> str:
    """一行式「怎么启动 / 连到哪」，给启动横幅和 /mcps 用。"""
    if isinstance(server, MCPServerStdio):
        params = server.params
        pieces = [str(params.command), *(params.args or [])]
        return " ".join(_tidy_path(piece) for piece in pieces)

    if isinstance(server, (MCPServerSse, MCPServerStreamableHttp)):
        params = server.params or {}
        text = str(params.get("url", ""))
        headers = params.get("headers") or {}
        if headers:
            # 只列 header 名字：值多半是 token，不能打到终端里
            text += "  headers=" + ",".join(sorted(headers))
        return text

    return type(server).__name__


# ============================================================
# 一、占位符展开
# ============================================================


def _expand(text: str, *, base_dir: Path, environ: Mapping[str, str]) -> str:
    """把 ${...} 换成真实值；换不出来就报错，绝不悄悄留一个 "${...}" 给子进程。"""

    def replace(match: re.Match[str]) -> str:
        token = match.group(1).strip()

        if token == "PYTHON":
            # 用「当前跑 main.py 的解释器」，而不是 PATH 里的 python：
            # 这样 MCP server 一定和 agent 用同一套依赖（同一个 .venv）。
            return sys.executable
        if token == "CWD":
            return str(base_dir)
        if token.upper().startswith("ENV:"):
            name = token[4:].strip()
            value = environ.get(name)
            if value is None or not value.strip():
                raise McpConfigError(
                    f"占位符 ${{{token}}} 引用的环境变量 {name} 没有设置（或为空）"
                )
            return value

        raise McpConfigError(
            f"不认识的占位符 ${{{token}}}；支持 ${{PYTHON}}、${{CWD}}、${{ENV:变量名}}"
        )

    return _PLACEHOLDER.sub(replace, text)


# ============================================================
# 二、字段校验：错了就报清楚是哪个 server 的哪个字段
# ============================================================


def _mapping(value: Any, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise McpConfigError(f"{where} 必须是 JSON 对象，现在是 {type(value).__name__}")
    return value


def _text(value: Any, where: str) -> str:
    if not isinstance(value, str):
        raise McpConfigError(f"{where} 必须是字符串，现在是 {type(value).__name__}")
    return value


def _string_list(value: Any, where: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise McpConfigError(f"{where} 必须是字符串数组，例如 [\"-y\", \"某个包\"]")
    return list(value)


def _string_map(value: Any, where: str) -> dict[str, str]:
    if not isinstance(value, dict) or any(not isinstance(item, str) for item in value.values()):
        raise McpConfigError(f"{where} 必须是「字符串 → 字符串」的对象")
    return {str(key): item for key, item in value.items()}


# ============================================================
# 三、单个 server 的构造
# ============================================================


def _build_server(
    name: str,
    spec: dict[str, Any],
    *,
    base_dir: Path,
    environ: Mapping[str, str],
) -> MCPServer:
    """按一份配置造出对应的 MCPServer 子类；有 url 走远程，否则走 stdio。"""

    def expand(text: str) -> str:
        return _expand(text, base_dir=base_dir, environ=environ)

    where = f"mcpServers.{name}"
    transport = str(spec.get("transport") or spec.get("type") or "").strip().lower()

    cache_tools_list = spec.get("cache_tools_list", True)
    if not isinstance(cache_tools_list, bool):
        raise McpConfigError(f"{where}.cache_tools_list 必须是 true / false")

    # ---------- 远程：url + headers ----------
    if "url" in spec:
        url = expand(_text(spec["url"], f"{where}.url")).strip()
        if not url.lower().startswith(("http://", "https://")):
            raise McpConfigError(f"{where}.url 必须以 http:// 或 https:// 开头，现在是 {url!r}")

        params: dict[str, Any] = {"url": url}
        if "headers" in spec:
            headers = _string_map(spec["headers"], f"{where}.headers")
            params["headers"] = {key: expand(value) for key, value in headers.items()}

        if transport == "" or transport in _STREAMABLE_HTTP_ALIASES:
            return MCPServerStreamableHttp(params, cache_tools_list=cache_tools_list, name=name)
        if transport == "sse":
            return MCPServerSse(params, cache_tools_list=cache_tools_list, name=name)

        raise McpConfigError(
            f"{where}.transport = {transport!r} 不支持；有 url 时只能是 http 或 sse"
        )

    # ---------- 本地进程：command + args ----------
    if transport not in {"", "stdio"}:
        raise McpConfigError(f"{where}.transport = {transport!r} 不支持；本地 server 只能是 stdio")

    if "command" not in spec:
        raise McpConfigError(
            f"{where} 缺少 command（本地 server 写 command，远程 server 写 url）"
        )

    command = expand(_text(spec["command"], f"{where}.command")).strip()
    if not command:
        raise McpConfigError(f"{where}.command 不能为空")

    args = [expand(arg) for arg in _string_list(spec.get("args", []), f"{where}.args")]

    stdio_params: dict[str, Any] = {"command": command, "args": args}

    if "env" in spec:
        env = _string_map(spec["env"], f"{where}.env")
        stdio_params["env"] = {key: expand(value) for key, value in env.items()}

    if "cwd" in spec:
        cwd = Path(expand(_text(spec["cwd"], f"{where}.cwd"))).expanduser()
        # 相对路径按「mcp.json 所在目录」解析，而不是按启动 main.py 的目录
        stdio_params["cwd"] = cwd if cwd.is_absolute() else (base_dir / cwd)

    return MCPServerStdio(stdio_params, cache_tools_list=cache_tools_list, name=name)


# ============================================================
# 四、入口：读文件 → 校验 → 一组 server
# ============================================================


def load_config(
    path: str | Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> LoadedConfig:
    """读 mcp.json 并构造 server 列表；这里的 server 还没连接。"""

    config_path = Path(path).expanduser().resolve() if path else default_config_path()
    if not config_path.is_file():
        raise McpConfigError(
            f"找不到配置文件：{config_path}\n"
            f"提示：把 MCP 配置写在 main.py 同目录的 {CONFIG_NAME} 里，或用 --config 指定路径。"
        )

    try:
        text = config_path.read_text(encoding="utf-8-sig")  # utf-8-sig：兼容记事本加的 BOM
    except OSError as exc:
        raise McpConfigError(f"读取 {config_path} 失败：{exc}") from exc

    if not text.strip():
        raise McpConfigError(f"{config_path} 是空文件，至少要有一个 mcpServers 节点")

    try:
        root = json.loads(text)
    except json.JSONDecodeError as exc:
        raise McpConfigError(
            f"{config_path} 不是合法 JSON：第 {exc.lineno} 行第 {exc.colno} 列 —— {exc.msg}\n"
            f"提示：Windows 路径里的反斜杠要写成 \\\\，或者直接用 ${{CWD}}。"
        ) from exc

    root = _mapping(root, config_path.name)

    servers_raw: dict[str, Any] | None = None
    for key in ROOT_KEYS:
        if key in root:
            servers_raw = _mapping(root[key], key)
            break
    if servers_raw is None:
        raise McpConfigError(
            f"{config_path.name} 里没有 {' 或 '.join(ROOT_KEYS)} 节点；"
            f'格式应为 {{"mcpServers": {{"名字": {{...}}}}}}'
        )

    environ = dict(os.environ) if environ is None else dict(environ)
    base_dir = config_path.parent

    servers: list[MCPServer] = []
    disabled: list[str] = []

    for raw_name, raw_spec in servers_raw.items():
        name = str(raw_name).strip()
        if not name:
            raise McpConfigError("mcpServers 里有空名字的 server")

        spec = _mapping(raw_spec, f"mcpServers.{name}")

        enabled = spec.get("enabled", True)
        if not isinstance(enabled, bool):
            raise McpConfigError(f"mcpServers.{name}.enabled 必须是 true / false")
        if not enabled:
            disabled.append(name)
            continue

        servers.append(_build_server(name, spec, base_dir=base_dir, environ=environ))

    return LoadedConfig(path=config_path, servers=servers, disabled=disabled)
