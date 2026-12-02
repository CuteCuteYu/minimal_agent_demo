# mcp_demo

用 **OpenAI Agents SDK** 接 **MCP（Model Context Protocol）** 的最小示例，带一个可交互的终端。

整个 demo 只有一条主线：**agent 主代码里没有任何工具实现**。
模型能调哪些工具、这些工具怎么启动，全部写在 `main.py` 同目录的 `mcp.json` 里；
加一个 server（也就是加一批工具）、换成远程服务，只改这个 JSON，`main.py` 一行都不用动。

## 一次 MCP 工具调用发生了什么

```
用户提问：订单 A1001 买了什么、总价多少？
   │
   │  ① 模型只输出一个「调用请求」，此时没有任何代码被执行：
   │     mcp_orders__get_order   arguments={"order_id":"A1001"}
   ▼
  ② SDK 把这次调用转成 MCP 请求（JSON-RPC），
     通过 stdin/stdout 发【另一个进程】——demo_server.py
   │
   │  ③ server 进程执行 get_order()，结果按 MCP 协议写回 stdout
   ▼
  ④ SDK 把结果整理成 content 片段，作为 tool output 追加进对话历史
   │
   ▼
  ⑤ 带着真实数据再请求一次模型 → 自然语言结论
```

和 `function_call_demo` 的唯一区别就在第 ②③ 步：那边的工具是**本进程里的 Python 函数**，
这边是**另一个进程（或远端 HTTP 服务）**。在 SDK 侧只换了一个参数：
`Agent(tools=[...])` → `Agent(mcp_servers=[...])`。

## 运行

```powershell
cd mcp_demo

uv run python main.py --list            # 只连接、列工具；不调用模型、不需要密钥
uv run python main.py                   # 交互式终端（推荐）
uv run python main.py "A1003 都买了什么？"   # 只问这一句，答完退出
uv run python main.py --config other.json   # 换一份配置（默认用同目录 mcp.json）
uv run python test_units.py             # 13 组离线测试，不调用模型，约 7 秒
```

进入终端后：

```
================================================================
mcp-demo：工具全部来自 mcp.json 的 agent 终端
配置文件：D:\code\ai\agent_demo\mcp_demo\mcp.json
================================================================
[就绪] orders（stdio）：3 个工具
输入 /mcps 查看 MCP 配置，/reload 重新连接，/help 查看命令，/exit 退出。
mcp> 订单 A1001 买了什么？
```

| 输入 | 作用 |
| --- | --- |
| 直接打字 | 当作问题发给 agent；上下文会自动带上，可以接着追问“那 A1003 呢？” |
| `/mcps` | 查看 MCP 配置：配置文件、每个 server 的启动方式、连接状态、工具清单 |
| `/reload` | 重新读取 `mcp.json` 并重连（改完配置不用重启进程） |
| `/clear` | 清空会话上下文（MCP 连接不变） |
| `/help` | 显示帮助 |
| `/exit` | 退出（`Ctrl+C` / `Ctrl+D` 也行） |

`/mcps` 的输出就是「我改的配置到底生效了没有」的答案：

```
[配置] D:\code\ai\agent_demo\mcp_demo\mcp.json
[统计] server 1 个（可用 1 / 失败 0），停用 0 个，工具 3 个

orders  —  可用
  传输：stdio
  启动：D:\code\ai\agent_demo\.venv\Scripts\python.exe D:\code\ai\agent_demo\mcp_demo\demo_server.py
  工具：3 个
    - list_orders：按状态列出订单，只返回摘要（订单号、客户、状态、总价）。
    - get_order：查询单个订单的完整信息，含商品明细与总价。
    - server_time：返回 server 进程当前的本地时间与进程号（用来确认工具跑在独立进程里）。

提示：改完 mcp.json 输入 /reload 重新读取；模型侧工具名是 mcp_<server>__<tool>。
```

需要 `OPENAI_API_KEY` / `OPENAI_BASE_URL` / `OPENAI_MODEL` 三个变量（`config.py` 的取法与其它
demo 完全一致，注册表里的持久化值优先于进程环境变量）；`--list`、`/mcps`、`/reload` 都不需要密钥。

## 文件

| 文件 | 作用 |
| --- | --- |
| `main.py` | 终端循环 + 斜杠命令 + 时间线；`Agent(mcp_servers=...)` 就在这里 |
| `mcp.json` | **你唯一需要改的文件**：每个 server 的名字、启动方式、参数 |
| `mcp_config.py` | 唯一「懂」mcp.json 格式的地方：解析、占位符展开、字段校验、错误提示 |
| `mcp_runtime.py` | 连接生命周期：加载 / `/reload` 重连 / 状态快照 / 失败诊断 |
| `demo_server.py` | 自带的本地 MCP server（订单假数据），用 stdio 与 agent 通信 |
| `config.py` | `OPENAI_*` 环境变量 → 兼容网关模型对象，与其它 demo 同一套 |
| `test_units.py` | 离线测试：配置解析 / 占位符 / 真实 stdio 连接 / 降级 / 重连 / 终端命令 |

`demo_server.py` 是**独立进程**，agent 只通过 stdin/stdout 跟它说话：它的 `print()` 会破坏协议，
日志一律走 stderr（`log_level="WARNING"`）。

## 只改 mcp.json：四个常见场景

### 1. 再加一个 server（离线可试）

把同一份配置复制一份、改个名字，就能看到「多 server」的效果——两个 server 的工具会同时出现，
且不会因为重名打架：

```json
{
  "mcpServers": {
    "orders": {
      "command": "${PYTHON}",
      "args": ["${CWD}/demo_server.py"]
    },
    "orders2": {
      "command": "${PYTHON}",
      "args": ["${CWD}/demo_server.py"]
    }
  }
}
```

`/mcps` 会看到两个 server 各有 3 个工具；模型看到的名字分别是
`mcp_orders__get_order` 和 `mcp_orders2__get_order`。

### 2. 接一个现成的第三方 server（npx）

任何 MCP server 都能这样挂上来，不需要写一行 Python：

```json
{
  "mcpServers": {
    "orders": { "command": "${PYTHON}", "args": ["${CWD}/demo_server.py"] },
    "filesystem": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-filesystem", "${CWD}"]
    }
  }
}
```

第一次运行 `npx` 会联网下载包，所以慢一点（连接超时是 20 秒）。Windows 上 `npx` 是 `.cmd`，
MCP 客户端会自动用 `cmd /c` 包一层，不用自己写 `cmd /c npx ...`。

### 3. 接一个远程 HTTP server

有 `url` 就走 HTTP，不再起本地进程（默认流式 HTTP；要老式 SSE 就加 `"transport": "sse"`）：

```json
{
  "mcpServers": {
    "company": {
      "url": "https://mcp.example.com/mcp",
      "headers": { "Authorization": "Bearer ${ENV:MCP_TOKEN}" }
    }
  }
}
```

`${ENV:MCP_TOKEN}` 在启动时从环境变量读；没设置会直接报错，而不是发一个空的 `Bearer `。

### 4. 临时停用一个 server

```json
"filesystem": { "command": "npx", "args": ["-y", "..."], "enabled": false }
```

不用删配置，也不会启动它；`/mcps` 和启动横幅里会显示 `[跳过] filesystem（enabled = false）`。

## mcp.json 字段参考

| 字段 | 传输 | 说明 |
| --- | --- | --- |
| `command` | stdio | 必填。启动命令，如 `npx`、`uv`、`${PYTHON}` |
| `args` | stdio | 字符串数组，原样传给命令 |
| `env` | stdio | 追加/覆盖的环境变量；不写就继承当前进程环境 |
| `cwd` | stdio | 子进程工作目录，相对路径按 mcp.json 所在目录解析 |
| `url` | http / sse | 远程地址，必须 `http://` 或 `https://` |
| `headers` | http / sse | 请求头，密钥放这里（配合 `${ENV:...}`）；`/mcps` 只显示名字不显示值 |
| `transport` / `type` | 两者 | `stdio`（可省略）、`http`、`streamable-http`、`sse` |
| `enabled` | 两者 | `false` 表示跳过，默认 `true` |
| `cache_tools_list` | 两者 | 缓存工具清单，默认 `true`；server 工具会动态变化时设 `false` |

根节点写 `"mcpServers"`（Claude Desktop / Cursor 风格）或 `"servers"`（VS Code 风格）都认；
其余不认识的字段会被忽略，方便直接从别的工具里粘贴配置。

三个占位符：

| 占位符 | 展开成 | 用途 |
| --- | --- | --- |
| `${PYTHON}` | 当前跑 `main.py` 的解释器 | 保证 server 和 agent 用同一个 `.venv` |
| `${CWD}` | mcp.json 所在目录 | 引用同目录的脚本，不用写死绝对路径 |
| `${ENV:名字}` | 环境变量 | 放 token，避免把密钥写进文件 |

Windows 路径里的反斜杠要写成 `\\`（JSON 转义）——最省事的做法是用 `${CWD}` 拼。

## 工具名为什么多了前缀

`main.py` 里这一行是关键：

```python
Agent(..., mcp_servers=servers, mcp_config={"include_server_in_tool_names": True})
```

SDK 会把工具名变成 `mcp_<server 名>__<工具名>`（注意是**双下划线**）：
`mcp_orders__get_order`。这样两个 server 有同名工具也不会冲突。
想用原名就去掉这个参数，但**重名时 SDK 会直接抛错**，需要自己改名。

工具名、描述、参数 Schema 都来自 server 端的函数定义（`demo_server.py` 里的 docstring 与类型注解），
agent 侧不参与生成——这也是 MCP 的意义：**工具定义跟着服务走，不跟着 agent 走**。

## 启动时的错误处理

进入终端之前会先做一次「加载体检」：读配置 → 逐个连接 → 逐个拉工具清单。
任何一步出问题都**只降级、不崩溃**，并且会把「哪个 server、什么问题、怎么办」打在横幅里。

| 情况 | 处理 |
| --- | --- |
| 配置文件不存在 / JSON 语法错 / 字段不合法 | 打印字段级错误（带行列号、字段名），进入**降级模式**；终端照常可用 |
| 某个 server 起不来（命令不存在、一启动就崩） | 该 server 标记「连接失败」，**其它 server 照常工作**；横幅与 `/mcps` 给出排查方向 |
| server 连上了，但工具清单拉不到 | 标记「工具加载失败」，**不交给 Agent**——避免运行时才炸在模型那一步 |
| 一个可用 server 都没有 | 降级模式：仍可对话，但 `instructions` 明确要求「工具不可用、不要编造」；一次性问答直接返回 2 |
| `/reload` 时配置改坏了 | **保留上一次能用的连接**，会话不中断；只提示配置错误 |
| 某一轮模型/网关报错 | 打印一行错误，回到 `mcp>` 提示符，会话继续 |

配置写坏时的样子（终端没退出，只是没有工具）：

```
[配置错误] D:\code\ai\agent_demo\mcp_demo\mcp.json 不是合法 JSON：第 2 行第 1 列 —— Expecting value
        提示：Windows 路径里的反斜杠要写成 \\，或者直接用 ${CWD}。
[降级] 配置没读成功，本次没有任何 MCP 工具；修好 mcp.json 后输入 /reload。
[提示] /mcps 可以随时再看一次当前状态。
```

某个 server 挂掉、其它正常：

```
[就绪] orders（stdio）：3 个工具
[警告] dead（连接失败）：[WinError 2] 系统找不到指定的文件。
       → 命令/参数不对，或 server 启动就崩了；在终端手动执行上面那行『启动』命令能看到真实报错。
[跳过] off（enabled = false）
```

修好以后**不用重启进程**，直接：

```
mcp> /reload
[重连] 重新读取 mcp.json …
[状态] server 2 个（可用 2 / 失败 0），停用 0 个，工具 6 个
[就绪] 可用工具：list_orders、get_order、server_time、...
```

> SDK 自己也会往 stderr 打一行 `Failed to connect MCP server`，中文诊断紧跟其后。
> 那是 SDK 的日志，不代表终端崩了。

## 退出码与排错

| 退出码 | 含义 |
| --- | --- |
| 0 | 正常（交互式正常退出也算 0，即使有 server 处于降级） |
| 1 | 参数错误 / 配置错误（`--list`、一次性问答；报错会点名哪个 server 的哪个字段） |
| 2 | 运行失败：没有任何可用 server、连接失败、网关 / 密钥 / 模型报错 |
| 130 | Ctrl+C |

排错顺序建议：

1. `/mcps` 能不能看到工具？→ 看不到，是配置或 server 本身的问题，跟模型无关；
2. 报错里有没有 `mcpServers.<名字>.<字段>`？→ 有，就按字段改，然后 `/reload`；
3. `[警告] <server>（连接失败）` → 命令/参数不对，或 server 启动就崩了；手动跑一遍
   `启动` 那一行能看到它自己的报错；
4. `[警告] <server>（工具加载失败）` → 启动太慢（超时 20 秒）或 stdout 被 `print()` 污染；
5. 工具列出来了但模型不调用 → 看 `/mcps` 里的工具名，检查 `instructions` 里写的名字是否带前缀。

## 常见问题

**server 连不上 / 超时。** 连接超时是 20 秒（`mcp_runtime.py` 里 `CONNECT_TIMEOUT_SECONDS`）；
`npx -y` 首次下载包可能更久，先手动跑一次把它缓存下来。

**自己写的 server 一启动就超时。** 十有八九是往 stdout `print()` 了——stdout 是 JSON-RPC 协议通道，
日志必须写 stderr（`logging` 默认就是 stderr）。

**改了工具但模型看不到。** 默认 `cache_tools_list: true` 会缓存工具清单；本 demo 在 `/reload` 时
会重建连接，所以不存在这个问题，但常驻进程里要 `server.invalidate_tools_cache()` 或者把该字段
设为 `false`。

**某个 server 挂了，整轮都跑不了？** 不会。`McpRuntime` 用 `MCPServerManager(drop_failed_servers=True)`
逐个隔离，只有**全部**都不可用时才降级/返回 2。

**能同时用本地函数工具吗？** 可以，`Agent(tools=[...], mcp_servers=[...])` 两者并存，模型看到的是
合并后的工具清单。

## 和仓库里其它 demo 的关系

| demo | 工具在哪里 |
| --- | --- |
| `function_call_demo` | 本进程的 Python 函数（`@function_tool`） |
| `mcp_demo` | 另一个进程 / 远端服务（MCP server），配置写在 `mcp.json` |

MCP 只改变「工具从哪来」，`Runner.run`、时间线、`max_turns` 这些和 `function_call_demo` 完全一样。
