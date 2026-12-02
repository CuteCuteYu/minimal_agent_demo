# agent-demo

一个共享同一份 Python 环境的 agent 示例集合：每个子目录只把 agent 的一个要素做到最小、可运行，
按需挑几个拼起来就是一个完整 agent（拼装方法见文末的提示词指南）。

## 目录结构

```
agent_demo\
├─ .venv\                # 共享虚拟环境（Python 3.12，所有依赖都装在这里）
├─ pyproject.toml        # 唯一的依赖声明
├─ uv.lock               # 唯一的锁文件
├─ .python-version       # 3.12
├─ .gitignore            # 唯一的忽略规则（覆盖所有 demo 的运行时产物）
├─ multi_agent_demo\     # 多 agent 并发流水线 demo
├─ todo_demo\            # 待办事项 demo
├─ function_call_demo\   # 自定义 function call（工具调用）最小示例
├─ skill_demo\           # 技能（.agents/skills/SKILL.md 按需加载）最小示例
├─ mcp_demo\             # OpenAI Agents SDK + MCP 最小示例（工具配置全在 mcp.json）
├─ history_demo\         # 跨会话记忆（memory.md）demo
├─ context_demo\         # 上下文接近 144k 时自动压缩历史 demo
├─ back_ground_task_demo\ # 一个后台任务agent：Python 启动 + 监控 + 结果回传 demo
├─ interrupted_demo\      # Ctrl+C 打断 agent，把对话历史存进 interrupt.md 的 demo
└─ privilege_demo\       # 权限开关（仅当前文件夹 / 所有权限）demo
```

项目级文件（`.gitignore`、`.python-version`、`pyproject.toml`、`uv.lock`）只保留根目录一份；
`multi_agent_demo` 的说明已并入本文件，该子目录里不再重复放 `README.md`。

## 环境准备：Python 与 uv

仓库不提交虚拟环境，只提交依赖声明；**Python 解释器和依赖都由 uv 按 `pyproject.toml` + `uv.lock` 复现**。
换一台机器只要有 `uv`（手动装一次）、能访问包索引的网络，再加上克隆仓库用的 `git` 就够了——Python 3.12 不必自己装。

| 依赖项 | 要求 | 备注 |
| --- | --- | --- |
| uv | 0.9 及以上（`uv --version` 确认） | 建环境、装依赖、锁定版本、跑脚本，只用这一个工具 |
| Python | 3.12（`.python-version` 固定，`requires-python = ">=3.12"`） | **不用自己装**：`uv sync` 发现本机没有 3.12 会自动下载一份托管版本 |
| 磁盘 | 约 500 MB | `.venv`（40 个包，约 70 MB）+ uv 托管的 Python + 下载缓存 |
| 网络 | 只有第一次 `uv sync` 需要 | 装完可离线运行；`uv sync` 幂等，可重复执行 |

### 安装 uv

Windows PowerShell（官方独立安装器，装到 `%USERPROFILE%\.local\bin` 并写入用户 PATH）：

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

也可以用包管理器：

```powershell
winget install --id=astral-sh.uv -e     # WinGet
scoop install main/uv                   # Scoop
```

macOS / Linux：

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
# 或：brew install uv / pipx install uv / pip install uv
```

装完**重开一个终端**（安装器修改的是用户级 PATH，当前窗口读不到新值），确认：

```powershell
uv --version           # 例如 uv 0.9.15
uv python list         # 能看到 3.12.x；没有也会在 uv sync 时自动下载
```

### 第一次运行

```powershell
cd D:\code\ai\agent_demo
uv sync                            # 建 .venv，按 uv.lock 装齐依赖（幂等）
uv run python -V                   # Python 3.12.x，用的是根目录 .venv

cd todo_demo
uv run python main.py "帮我准备周会材料"   # 需要先配好 OPENAI_*，见下一节「环境变量」
```

**不需要 `activate`**：`uv run` 会自动找到根目录 `.venv`；手动激活反而容易在子目录里误用另一个环境。
每个 demo 的 `test_units.py` 都不调用模型、不需要密钥，先跑它确认环境没问题：

```powershell
cd function_call_demo
uv run python test_units.py        # 约 1 秒，应该全部通过
```

### 装不上的常见原因

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `uv : 无法将“uv”项识别为 cmdlet…` | PATH 没刷新，或安装目录不在 PATH | 重开终端；仍不行就把 `%USERPROFILE%\.local\bin` 加进用户 PATH，或临时用 `& "$HOME\.local\bin\uv.exe" sync` |
| PowerShell 报“禁止运行脚本” | 执行策略限制 | 用上面的 `powershell -ExecutionPolicy ByPass -c …` 方式安装，不要为此永久改全局策略 |
| `uv sync` 卡住或超时 | 公司代理 / 网络不通 | 先设 `HTTPS_PROXY`、`HTTP_PROXY` 再重试；国内网络可临时换镜像（见下） |
| 找不到 Python 3.12 | 托管 Python 下载被禁或网络不通 | `uv python install 3.12`，或设 `UV_PYTHON_DOWNLOADS=automatic` |
| 依赖版本和锁文件不一致 | 改了 `pyproject.toml` 却没重新锁定 | `uv lock` 后 `uv sync`；不要手改 `uv.lock` |
| 子目录里冒出新的 `.venv` | 在子目录里执行了 `uv init` 或放了 `pyproject.toml` | 删掉子目录的 `pyproject.toml` / `.venv`，项目级文件只留根目录一份 |

国内网络可以只在当前终端换索引（不写进仓库，也不影响别人）：

```powershell
$env:UV_DEFAULT_INDEX = "https://pypi.tuna.tsinghua.edu.cn/simple"   # PyPI 镜像
$env:UV_PYTHON_INSTALL_MIRROR = "https://你的镜像前缀"                 # 替换托管 Python 的下载前缀，具体见 uv 文档
uv sync
```

## 为什么只有一份环境

原来虚拟环境在 `multi_agent_demo\.venv`，只有那个文件夹能用，其它 demo 要么装第二份、要么手动指过去。
现在把它提到 `agent_demo` 根目录，所有子文件夹共用：

* uv 会从子文件夹**逐级向上**找到根 `pyproject.toml`，认定项目根就是 `agent_demo`，
  虚拟环境固定是 `agent_demo\.venv`——所以在任何一个 demo 目录里执行
  `uv sync` / `uv run ...`，用的都是同一份环境，不会在子文件夹里另建 `.venv`；
* 依赖和锁文件也都只有根目录一份，装一次所有 demo 都能 import。

环境本身与迁移前完全一致：Python 3.12.11，`openai-agents 0.26.2`、`openai 3.62.2` 等 40 个包（与旧 `.venv` 逐条比对无差异）。

## 常用命令

在**任意子文件夹**（或根目录）里都能直接用：

```bash
uv sync                    # 按 uv.lock 同步共享环境（幂等）
uv run python main.py      # 用共享环境跑脚本（工作目录不变）
uv add xxx                 # 给共享环境加依赖，写回根 pyproject.toml + uv.lock
uv remove xxx
```

不用 uv、直接跑解释器也可以：

```powershell
..\.venv\Scripts\python.exe main.py                            # 在子文件夹里
D:\code\ai\agent_demo\.venv\Scripts\python.exe main.py         # 绝对路径
```

## 环境变量

所有 demo 共用同一套「OpenAI 兼容网关」配置，**真正必需的是三个变量**（各 demo 的 `config.py` 统一读取）：

| 变量 | 必需 | 作用 | 示例 |
| --- | --- | --- | --- |
| `OPENAI_API_KEY` | 是 | 网关的 API 密钥 | `sk-...` |
| `OPENAI_BASE_URL` | 是 | 网关地址，结尾 `/` 会被去掉；SDK 在它后面拼 `/chat/completions`（多数网关带 `/v1` 段，如 `https://api.example.com/v1`） | `https://api.example.com/v1` |
| `OPENAI_MODEL` | 是 | 模型名 | `gpt-4o-mini` |

`config.py` 会扫描本机**所有以 `openai` 开头**的变量（大小写不敏感），但只消费上面三个；
需要调用模型的入口缺任何一个都会在启动时以 `SystemExit` 退出，并列出「缺少哪些变量、当前找到了哪些 `openai*` 变量名」，
**不会打印变量的值**（`--check`、`--schema` 这类离线命令不加载配置，不需要密钥）。

模型通道由代码固定，不需要环境变量：默认切到 `chat_completions`（第三方网关一般只实现这个）并关闭 tracing。
`skill_demo` 是唯一例外——它显式走 Responses API，`base_url` 末尾不是 `/v1` 时会自动补上。

### 取值优先级（Windows 特有）

`config.py` 的取值顺序是：**注册表里的用户级设置 > 注册表里的系统级设置 > 当前进程的环境变量**。
非 Windows 平台没有这一层，直接读进程环境变量。

原因很实际：进程环境只是「终端启动那一刻的快照」。你用 `setx` 或系统设置改完变量，
再回到**已经打开的**终端里跑程序，进程里拿到的仍是旧值。仓库以「这台机器上的持久化配置」为准，
避免「明明改了模型名，跑起来还是旧模型」。

### 怎么设置（推荐用户级持久化）

PowerShell（设置一次，之后新开的终端、VS Code、IDE 都读得到）：

```powershell
[Environment]::SetEnvironmentVariable("OPENAI_API_KEY",  "sk-你的密钥",               "User")
[Environment]::SetEnvironmentVariable("OPENAI_BASE_URL", "https://api.example.com/v1", "User")
[Environment]::SetEnvironmentVariable("OPENAI_MODEL",    "gpt-4o-mini",               "User")
```

等价的 `setx` 写法（同样写进注册表）：

```powershell
setx OPENAI_API_KEY "sk-你的密钥"
setx OPENAI_BASE_URL "https://api.example.com/v1"
setx OPENAI_MODEL "gpt-4o-mini"
```

设置完**重开终端**。只想对当前终端生效（CI、临时试验）时用 `$env:`：

```powershell
$env:OPENAI_MODEL = "gpt-4o-mini"
uv run python main.py "..."
```

### 怎么确认配好了

先看持久化的值是否存在；只打印变量名和长度，不把密钥打到屏幕上：

```powershell
foreach ($name in "OPENAI_API_KEY","OPENAI_BASE_URL","OPENAI_MODEL") {
    $value = [Environment]::GetEnvironmentVariable($name, "User")
    if ($value) { "{0} = 已设置（{1} 字符）" -f $name, $value.Length }
    else        { "{0} = 未设置" -f $name }
}
```

再看代码实际读到什么（任意 demo 目录下都能跑）：

```powershell
cd function_call_demo
uv run python -c "from config import OpenAIConfig; print(OpenAIConfig.from_env().describe())"
```

输出形如 `base_url=https://api.example.com/v1  model=gpt-4o-mini  api_key=sk-abc***wxyz`（密钥已脱敏）。

### 可选：各 demo 的调参变量

都有默认值，不设置也能跑；只有调优、压测、演示压缩时才需要：

| 变量 | 默认 | 所属 demo | 作用 |
| --- | --- | --- | --- |
| `TODO_AGENT_TIMEOUT` | 900 | todo_demo | 单次 agent 调用超时（秒） |
| `HISTORY_AGENT_TIMEOUT` | 600 | history_demo | 主 agent / 记忆 agent 超时 |
| `CONTEXT_AGENT_TIMEOUT` | 600 | context_demo | 主 agent 单轮超时 |
| `CONTEXT_COMPACT_TIMEOUT` | 300 | context_demo | 压缩 agent 超时 |
| `CONTEXT_WINDOW_TOKENS` | 144000 | context_demo | 上下文窗口；触发线默认是它的 90% |
| `CONTEXT_TRIGGER_RATIO` | 0.90 | context_demo | 触发压缩的比例 |
| `CONTEXT_KEEP_RECENT_ITEMS` | 6 | context_demo | 压缩后原样保留的最近消息条数 |
| `BG_AGENT_TIMEOUT` | 600 | back_ground_task_demo | 主 agent 单轮超时 |
| `BG_MAX_SCRIPT_CHARS` | 20000 | back_ground_task_demo | `write_task_script` 单个脚本的字符上限 |
| `BG_POLL_INTERVAL` | 0.5 | back_ground_task_demo | 后台日志轮询间隔（秒） |
| `BG_MONITOR_TIMEOUT` | 1800 | back_ground_task_demo | 观察 agent 的整体超时 |
| `BG_TASK_MAX_SECONDS` | 7200 | back_ground_task_demo | 编排层最多等后台进程多久 |

其余 `CONTEXT_*` / `BG_*` 见对应 demo 的 README；`PRIVILEGE_MODE`、`PRIVILEGE_ROOT`
是 `privilege_demo` 启动子进程时自己注入的内部变量，**不要手动设置**。

MCP server 需要 token 时，不要写进 `mcp.json`，用占位符从环境变量取：

```json
"env": { "TOKEN": "${ENV:MY_MCP_TOKEN}" }
```

（`${PYTHON}`、`${CWD}` 由 `mcp_demo/mcp_config.py` 解析，`${ENV:名字}` 读进程环境变量。）

### 安全约定

* 密钥只放在环境变量里，**不要**写进 `README.md`、代码、`mcp.json`、后台任务的脚本或日志；
* 用「用户级」而不是「系统级」变量，除非这台机器是多人共用；
* `back_ground_task_demo` 的后台进程会继承当前环境变量（含 `OPENAI_API_KEY`），
  提示词已明确要求脚本不输出 `os.environ`、不把密钥写进命令行/日志——自定义脚本时请遵守；
* 换机器或换账号：重新设这三个变量即可，仓库里不需要改任何文件。

## 十个 demo

### multi_agent_demo

用 **OpenAI Agents SDK** 实现的三角色并发流水线：

* **研究 A / 研究 B** 同时启动，各自把结果写进自己的文件夹（份数、次数都不限）；
* **监工** 每秒轮询两个文件夹的变化，一有变化就把新增/改写的文件总结进自己的专属文件夹；
* 研究 agent 完成后**主动发送结束信号**（运行时事件，不落文件），两个信号都到齐才汇总。

```
研究 A ──写文件──> workspace/research_a/*  ─┐
                                             ├─> 监工每秒轮询文件变化
研究 B ──写文件──> workspace/research_b/*  ─┘        │
                                                     ├─ 有变化 → 读新增/改写 → 增量总结 → workspace/summary/
                                 结束信号（asyncio.Queue）┤
                                                     └─ 两个信号都收到 → 汇总 summary/ → 总体结果
```

```bash
cd multi_agent_demo
uv run python main.py               # 正常流程，约 45 秒（需要 OPENAI_API_KEY）
uv run python test_units.py         # 纯函数单测，不调用模型，约 1 秒
uv run python test_signal_guard.py  # 失败路径验证，退出码 2，约 10 秒
```

**五条硬性语义**

1. **结束信号是运行时事件，不是文件**——信号走 `asyncio.Queue` 直接投递给监工，
   研究文件夹里只有研究成果。
2. **结束的唯一依据是信号**——不看文件数量、不看份数、也不看 `Runner.run` 是否返回。
3. **信号之后不接受写入**——写入被拒绝并记违规，本轮判定失败，调用方**整体重开一轮**；
   不会出现"信号之后写的内容静默消失"。
4. **单文件 1 MB 上限**——读超限截断并给出 `offset` 续读；写之前若目标文件已超限，
   改用 `xxx_part2.md` 新文件；超过 1 MB 的文件不参与内容摘要比对。
5. **单机单进程**——启动时用操作系统文件锁占住 `.run.lock`，第二个实例直接退出，
   避免两个进程共用 `workspace/` 互相覆盖。

**关于跨批记忆**：监工每次只看新文件，不保留对话上下文。这是刻意的——
`summary/` 里的笔记本身就是记忆，总体汇总时一次性读回；跨批推理交给文件而不是上下文。

**三个防护怎么验证**

* **单实例锁**（跨进程，实测）：已有实例在跑时再启动，输出
  "已有另一个流水线实例在运行（.run.lock 被占用），本进程退出，避免 workspace 被覆盖。"
  锁用的是系统字节范围锁（Windows `msvcrt.locking` / POSIX `flock`），不是"文件存在即占用"——
  进程崩溃时内核自动释放，不会留下需要人工删除的死锁文件。
* **1 MB 读写上限**（`test_units.py`）：读取截断 / 分段续读 / 非法参数报错，
  写入超限改 `_part2` / 未超限原地覆盖，全部通过。
* **失败即重开**（`test_signal_guard.py`）：把一个"不调用任何工具的假研究员"换进去，
  其余流程（轮询、队列、判定、重开、退出码）完全走真实代码——
  缺信号 → 判失败 → 重开一轮 → 再失败 → 退出码 2，且没有产出总体结果。

**目录与产物**

```
workspace/
├─ research_a/   研究员 A 专属：01_overview.md 02_highlights.md 03_usage.md
├─ research_b/   研究员 B 专属：01_overview.md 02_concepts.md   03_usage.md
└─ summary/      监工专属：batch_01.md … batch_05.md overall_report.md
```

每轮启动清空 `workspace/`；重开一轮时同样清空，上一轮产物全部作废。

**设计取舍（这一轮修的四个问题）**

| # | 问题 | 后果 | 修法 |
| --- | --- | --- | --- |
| 1 | 信号发出后仍可继续写 | 监工已停，文件静默丢失 | 拒写 + 记 `VIOLATIONS`，本轮判失败 → 重开一轮 |
| 2 | 单文件无大小上限 | 超大文件撑爆监工上下文 | 读：截断 + `offset` 续读；写：目标超限则改写到 `_partN` |
| 3 | 可同时跑多个进程 | 共用 `workspace/` 互相覆盖 | 启动即取系统文件锁，第二个实例退出 |
| 4 | 失败路径只有退出码 | 一次误发信号就整轮作废且不重试 | 抽出 `run_round()` 返回 `(ok, reason)`，`run()` 循环重开，最多 2 轮 |

**仍存在的风险（取舍）**

* **拒写后模型不理会**：本轮一定判失败并重开，但重开仍由模型重新研究，成本翻倍；
  `MAX_ROUNDS=2` 是成本与成功率的折中，可调。
* **大文件不参与摘要比对**：超过 1 MB 只比大小和 mtime，极端情况下漏掉同长度改写。
* **`read_all_summary_notes` 无分页**：批次笔记累计过大时最终汇总可能撑上下文。
* **单机有效**：锁只在同一台机器、同一文件系统上有效；换了共享盘/NFS 不做保证。

**环境变量**：和其它 demo 共用 `OPENAI_API_KEY` / `OPENAI_BASE_URL` / `OPENAI_MODEL` 三项
（取值优先级见上文「环境变量」一节）。

`config.py` 会把 SDK 默认的 Responses 通道切到 `chat_completions`（第三方网关通常只实现这个），
并关闭 tracing（兼容网关没有上报端点）。

### todo_demo

```bash
cd todo_demo
uv run python main.py "帮我准备下周一向客户演示新版数据看板的上线方案"   # 一句话 → 清单 → 逐项执行 → 验收 → 总结
uv run python test_units.py                                          # 纯函数 + 编排逻辑测试，不调用模型，约 1 秒
```

三个 agent（规划者 / 执行者 / 检查者）由 `main.py` 的串行循环驱动：一次只派一项、
每项做完立刻做一次 AI 验收（返回 `{"result":0|1,"reason":…,"problems":[…],"remaining":[…]}`，
0=完成、1=未完成），未通过就带着具体问题重做，最多 5 次；5 次仍不过则上报规划者，
由它说明原因并与其余事项一起汇总。详见 [todo_demo/README.md](todo_demo/README.md)。

### function_call_demo

```powershell
cd function_call_demo
uv run python main.py                  # 默认问题：北京 vs 上海，谁更适合户外跑步
uv run python main.py "广州和成都呢？"   # 换一个问题
uv run python main.py --schema         # 只看发给模型的工具定义；不联网、不需要密钥
uv run python test_units.py            # 4 组离线测试（含假模型回环），不调用模型，约 1 秒
```

自定义 function call 的最小闭环，全文两百来行，只有一个 agent、两个工具、一次 `Runner.run`：
模型输出 `function_call`（函数名 + JSON 参数）→ SDK 在本进程里调 Python 函数 →
返回值作为 `function_call_output` 回填 → 模型再回答。`main.py` 会把这条时间线逐步打印出来，
一次提问里模型自己决定并发调用 4 次（两城市 × 天气/空气质量）。
`--schema` 打印模型真正看到的工具定义（函数名 → `name`、docstring → `description`、
类型注解 → JSON Schema），这是排查「工具不触发 / 参数填错」的第一现场。
详见 [function_call_demo/README.md](function_call_demo/README.md)。

### skill_demo

```powershell
cd skill_demo
uv run python main.py --check             # 只检查技能加载：不联网、不需要密钥
uv run python main.py                     # 默认问题：整理 1.4.0 发布说明
uv run python main.py "把这段讨论整理成会议纪要：……"
uv run python main.py --skills-dir PATH --check   # 检查另一个技能目录
uv run python test_units.py               # 16 组离线单测，不调用模型，约 1 秒
```

给 agent 加「领域说明书」的最小闭环：用户只在 `.agents/skills/<技能名>/SKILL.md` 写
YAML frontmatter（`name` + `description`）+ Markdown 正文，**不改 Python**，下次启动就自动发现。
加载分三级：启动时只把 `name` + `description` 放进 system prompt；模型判断任务匹配后调用
`load_skill` 取正文；正文里提到的 `references/` 文件再用 `read_skill_resource` 按需读取——
技能再多，也只有被用到的那个会占上下文。技能写坏只影响它自己：加载器把错误收进启动报告，
并在 system prompt 里列出「不可用的技能」，agent 仍能启动、仍能回答别的问题。

`description` 是唯一的语义路由信息（写清「做什么 + 什么时候用」），代码既不关键词匹配也不做向量检索。
本 demo 显式走 Responses API（其它 demo 走 Chat Completions），原因和网关的两个坑见
[skill_demo/README.md](skill_demo/README.md)。

### mcp_demo

```powershell
cd mcp_demo
uv run python main.py --list             # 连接 MCP server、列出工具；不调用模型、不需要密钥
uv run python main.py                    # 交互式终端；/mcps 看配置，/reload 重连，/exit 退出
uv run python main.py "A1003 都买了什么？"  # 只问一句，答完退出
uv run python test_units.py              # 13 组离线测试（含真实 stdio 子进程），不调用模型，约 7 秒
```

用 **OpenAI Agents SDK** 接 **MCP** 的最小示例：agent 主代码里**没有任何工具实现**——
模型能调哪些工具、这些工具怎么启动，全写在 `main.py` 同目录的 `mcp.json` 里，
加一个 server、换成远程 HTTP 服务都只改这个 JSON。和 `function_call_demo` 相比只换了一个参数：
`Agent(tools=[...])` → `Agent(mcp_servers=[...])`；模型调工具时 SDK 把调用转成 JSON-RPC
发给 server 进程（`demo_server.py`，自带订单假数据），结果再回填进对话历史。
工具名会加 `mcp_<server>__<tool>` 前缀，多个 server 有同名工具也不冲突。
配置层（`mcp_config.py`）支持 `${PYTHON}` / `${CWD}` / `${ENV:变量}` 占位符、`enabled: false`
停用、stdio 与 http 两种传输，写错时直接点名 `mcpServers.<名字>.<字段>`。

终端里输入 `/mcps` 可随时查看配置文件、每个 server 的启动命令、连接状态与工具清单；
启动时先做一次加载体检——配置读不出来、某个 server 起不来、连上了但工具清单拉不到，
都只降级不崩溃（横幅里写清哪个 server 出了什么问题），全部不可用时进入降级模式并禁止模型编数据；
改完 `mcp.json` 输入 `/reload` 即可重连，坏配置会保留上一次能用的连接。
详见 [mcp_demo/README.md](mcp_demo/README.md)。

### history_demo

```bash
cd history_demo
uv run python main.py                        # 交互式，可连做多件事；/clear 清空记忆，/exit 退出
uv run python main.py "帮我写一份周报"        # 只做这一件，做完退出
uv run python main.py /clear                 # 只清空 memory.md，不调用模型
uv run python test_units.py                 # 纯函数 + 记忆编排测试，不调用模型，约 1 秒
```

用根目录的 `memory.md` 跨会话记住事情：第一次进入（文件为空）不注入记忆；每完成一件事，
单独启动一个"记忆agent"把用户输入和 agent 输出总结后追加进 `memory.md`；下次进入时，
在每次用户输入之前先把整份记忆发给 AI。会话里输入 `/clear` 可清空 `memory.md`，
让下一次输入/下次启动回到"第一次进入"的状态。详见 [history_demo/README.md](history_demo/README.md)。

### context_demo

```powershell
cd context_demo
uv run python main.py                        # 交互式，可连聊多轮；/reset 清空历史，/exit 退出
uv run python main.py "帮我写一份周报"        # 只做这一件，做完退出
uv run python main.py /reset                 # 只清空会话历史，不调用模型
uv run python test_units.py                 # 25 组纯函数 + 编排测试，不调用模型，约 1 秒

# 几轮内看到压缩：把窗口调小（触发线 = 窗口的 90%）
$env:CONTEXT_WINDOW_TOKENS="6000"; uv run python main.py
```

用 SDK 的 `SQLiteSession` 保存整段对话；`ContextWatcher` 挂在 `Runner.run` 的 hooks 上，
每次模型输出后记下这次请求真实的 token 用量，每轮结束再按历史估算一次、两者取大。
一旦接近 144k（默认到 90% = 129,600），就在这一轮输出之后**单独启动一个"压缩agent"**
（新开一条对话），把更早的对话压成六节式摘要；编排层随后用
`session.clear_session()` + `session.add_items([摘要, *最近几条])` 替换历史。
被压掉的原文完整落盘到 `workspace/context/transcript-NN.md`，主 agent 可以用
`search_archive` 按关键词回查——摘要负责"记得住"，归档负责"查得到"。
压缩 agent 失败时走确定性兜底摘要，不会卡在"永远超线"。详见
[context_demo/README.md](context_demo/README.md)。

### back_ground_task_demo

```powershell
cd back_ground_task_demo
uv run python main.py                        # 交互式；/status 看后台任务，/exit 退出
uv run python main.py "帮我跑一个 30 秒的后台任务"  # 一次跑完，默认等后台结果送达
uv run python main.py --no-wait "..."        # 本轮结束就退出，不等后台
uv run python test_units.py                  # 21 组离线测试（含真实 subprocess），不调用模型
```

主 agent 判断任务需要较长时间时，不再同步等待：把任务交给一个独立的
「后台任务agent」。这个 agent 用 Python `subprocess` 启动完全独立的进程
（Windows 底层仍是 CreateProcess，Linux/macOS 使用新 session），**在同一个 agent
loop 里**先启动、再持续观察终端输出和 PID；主 agent 只等“进程已启动”，拿到
任务 ID/PID 后做阶段汇报并结束当前轮。后台完成后：

* 主循环还在跑 → 结果排队，这一轮结束立刻送进主循环；
* 主循环已空闲 → 直接唤醒主循环，带着 `SQLiteSession` 里的历史启动新一轮 agent。

agent 失败/超时不会丢结果：用退出码 + 日志末尾生成确定性报告。完全独立进程
在主进程退出后仍会继续跑。

复杂逻辑（管道、循环、多步骤）不要依赖 shell：主 agent 会先用
`write_task_script` 把 Python 脚本写到 `workspace/scripts/`，再让后台任务执行
`python workspace/scripts/xxx.py`。后台进程继承当前环境变量（含 `OPENAI_API_KEY`），
提示词明确要求脚本不要输出 `os.environ`、不要把密钥写进日志或命令行。详见
[back_ground_task_demo/README.md](back_ground_task_demo/README.md)。

### interrupted_demo

```powershell
cd interrupted_demo
uv run python main.py          # 交互式；执行中 Ctrl+C 打断，/exit 退出
uv run python main.py "先起一个常驻服务，再跑一个 120 秒的慢任务"
uv run python main.py /clear   # 只删除 interrupt.md
uv run python test_units.py    # 16 组离线测试（含真实进程取消），不调用模型
```

演示“用户按 Ctrl+C 打断 agent”的完整闭环：执行中按 Ctrl+C → 调用 SDK 的
`RunResultStreaming.cancel("immediate")` 取消这一轮 → 前台命令 / 后台任务
`Popen.kill()` → 把用户输入、agent 已产生的输出、被停掉的进程写进
`interrupt.md` → 下一次输入时把这份 Markdown 放在用户输入之前发给模型。

信号处理只用标准库 `signal` + `loop.call_soon_threadsafe`，命令用
`subprocess.Popen(program, args)` 直接启动（不经过 shell），结束用
`Popen.kill()`；没有 `ctypes`、`taskkill`、Job Object 等 Windows 专有 API。
细节、SDK 能力取舍（为什么不用 `RunState` / `SQLiteSession`）和已知边界见
[interrupted_demo/README.md](interrupted_demo/README.md)。

### privilege_demo

```powershell
cd privilege_demo
uv run python main.py                        # 交互式：先选 1/2，再对话；/privilege 随时切换
uv run python main.py --mode folder "看看根目录并建个 hello.py，然后运行它"
uv run python main.py --mode all "把 hello 写到 D:\tmp\hello.txt"
uv run python test_units.py                  # 33 组离线测试，不调用模型
```

给 agent loop 加一个权限开关，两种模式在启动时选，也能在终端随时切：

* **folder（1，仅当前文件夹）**：之后所有工具与命令只能作用于根目录。文件工具越界直接拒绝；
  命令只允许运行根目录内的 Python 脚本，脚本内部的读写再由 `guard/sitecustomize.py` 的
  Python 审计钩子（PEP 578）兜底；
* **all（2，所有权限）**：工具与命令可作用于本机普通用户能访问的所有文件夹，命令不做白名单。

切换命令是 `/privilege folder` 和 `/privilege all`（也接受 `1`/`2`），另有 `/status`、
`/reset`、`/exit`。拒绝时工具返回 `{ok:false, denied:true, error, hint}` 并在终端实时打印；
提示词要求模型「不要用 `..`、符号链接、绝对路径、shell 绕过，把原因告诉用户」，是否放开由用户决定。

实现分两层：`permissions.py` 在调用前做路径/命令检查（相对路径以根目录为基准，`realpath`
解析 junction，`normcase` 忽略大小写）；`run_command` 在 folder 模式下固定用当前解释器 +
`PYTHONPATH` 注入审计钩子，把「脚本内部」的写、读、拉进程、`ctypes` 也一起拦住——只把 cwd
设成根目录是拦不住 `open(r"C:\Windows\x", "w")` 的。详见
[privilege_demo/README.md](privilege_demo/README.md) 第五节（逐层拆解 folder 权限的实现）。

需要新依赖时在任意子目录 `uv add <包名>`，依赖与锁文件统一落在根目录。

## 怎么用 AI 提示词，把零散要素拼成一个完整 agent

这个仓库是「零件盒」：每个 demo 只把 agent 的一个要素做到最小、可运行、可测试。
真正的 agent 不是把这十个目录复制粘贴到一起，而是**先定任务，再挑零件，最后说清楚零件之间怎么接**。
下面这套写法就是给 AI 的「装配说明书」。

### 第一步：先认识零件

| 要素 | 看哪个 demo | 它解决的问题 | 装配时的关键点 |
| --- | --- | --- | --- |
| 模型与网关 | 各 demo 的 `config.py` | `OPENAI_*` → 可用的模型对象 | 所有 agent 共用一个 client；关 tracing；`base_url` 去尾斜杠 |
| 工具调用 | `function_call_demo` | 模型输出 `function_call` → 本进程 Python 函数 → 结果回填 | 函数名、docstring、类型注解就是模型看到的 schema；出错要回填，不要抛 |
| 技能 | `skill_demo` | 领域流程、规范、模板按需加载 | prompt 里只放 `name` + `description`，正文用工具取 |
| 外部工具 | `mcp_demo` | 工具由独立进程或远程服务提供，agent 里不写实现 | 配置坏了要降级；工具名带 server 前缀 |
| 跨会话记忆 | `history_demo` | 记住上次做了什么、用户偏好 | 记忆落文件（`memory.md`），由单独 agent 追加 |
| 上下文压缩 | `context_demo` | 长对话不撑爆窗口 | 摘要 + 原文归档：摘要管「记得住」，归档管「查得到」 |
| 后台长任务 | `back_ground_task_demo` | 几分钟到几小时的任务不阻塞对话 | 先返回任务 ID/PID，结果回传；日志是唯一真相 |
| 打断与续跑 | `interrupted_demo` | 用户 Ctrl+C 后不丢进度 | 中断现场写文件，下一轮注入 |
| 权限边界 | `privilege_demo` | 只允许动指定目录和命令 | 代码层拦截 + 提示词要求一致；拒绝要可见 |
| 多 agent 编排 | `multi_agent_demo` | 并行分工、汇总 | 结束信号是运行时事件，不是文件；失败重开 |
| 规划-验收闭环 | `todo_demo` | 一句话 → 清单 → 逐项做 → 验收 → 重试 | 验收返回结构化 JSON；重试有上限 |

### 第二步：先写任务画像（5 个问题）

写提示词之前自己先回答；答不上来的，AI 也补不出来：

1. **谁用、多久用一次**——一次性脚本、每天定时、还是交互式多轮？
2. **输入是什么、交付物是什么**——文件？JSON？回复？格式写死才可验收。
3. **必须发生什么、绝不能发生什么**——权限、费用、数据外发、误删。
4. **一次多久**——30 秒内能同步等，10 分钟就必须后台化。
5. **失败时期望什么**——重试几次、降级到什么程度、还是转人工？

这五个答案直接决定要哪些零件：能同步等就不需要后台任务；没有跨会话需求就不需要记忆；
只读一个目录就不需要 `privilege_demo` 的审计钩子。

### 第三步：用这个模板让 AI 出装配方案

把下面整段复制给 AI（Claude、ChatGPT、DeepSeek 都行），把 `<>` 换成你的任务：

```text
你是我的 agent 架构师。请用 Python 3.12 + OpenAI Agents SDK（本仓库安装的 openai-agents 0.26.x）
设计并实现一个能真实跑起来的 agent。

## 任务目标
<一句话目标，例如：把每天的会议记录整理成结构化纪要，按日期归档>

## 使用场景
- 谁用：<…>
- 输入：<每次一条消息？一个文件？一段粘贴的文字？>
- 交付物：<文件路径 + 格式；例如 workspace/notes/2026-12-02.md，含「结论/待办/风险」三节>
- 频率：<单次 / 每天一次 / 交互式多轮>
- 单次时长：<秒级 / 分钟级 / 可能超过 10 分钟>

## 必须与禁止
必须：<…>
禁止：<…>
- 权限：只能读写 <目录>；不得访问 <…>；除 <网关地址> 外不得联网
- 预算：单次任务最多 <N> 次模型调用

## 可复用的零件（都在本仓库，优先复用，不要重写）
- 模型配置：各 demo 的 config.py
- 工具调用：function_call_demo
- 技能：skill_demo
- 外部工具：mcp_demo
- 记忆：history_demo
- 上下文压缩：context_demo
- 后台长任务：back_ground_task_demo
- 打断续跑：interrupted_demo
- 权限：privilege_demo
- 多 agent：multi_agent_demo
- 规划-验收：todo_demo
请按任务需要挑选，并说明「为什么需要 / 为什么不选」。

## 我要你先交方案，不要直接写代码
1. 装配清单：最终文件树；每个文件对应复用哪个 demo 的哪个文件，要改什么
2. 一张文字流程图：谁调用谁、状态存在哪里、结束条件是什么
3. 要素取舍：先做哪几个，哪些明确不做（并说明理由）
4. 失败策略：超时、重试次数、降级、权限拒绝时分别怎么处理
5. 验收标准：怎么判断这个 agent 算做对了

## 方案确认后，再交代码
- 单文件或少量文件均可；遵循仓库约定：项目级文件只在根目录一份，
  不要在子目录里 uv init / 新建 pyproject.toml / .venv
- 附一份不调用模型的离线测试（纯函数 + 假模型回环）
- 给出运行命令和一组真实输入示例
```

### 第四步：把模糊要求改成可验收的句子

AI 写出来的 agent 质量，八成取决于你把话说得多具体。对照改一遍：

| 模糊写法 | 改成 |
| --- | --- |
| 「整理一下会议记录」 | 「输出 Markdown，三节：结论、待办（负责人 + 期限）、风险；待办提取不到就留空，不要编」 |
| 「可以访问文件」 | 「只能读写 `workspace/`；越界返回 `{ok:false, denied:true}` 并说明原因」 |
| 「失败了重试」 | 「验收不通过就带着问题重做，最多 5 次；仍不过就上报，不继续烧 token」 |
| 「记得之前的事」 | 「每轮结束由记忆 agent 追加到 `memory.md`；启动时整份注入；`/clear` 清空」 |
| 「别太久」 | 「超过 2 分钟的任务交给后台，先返回任务 ID，完成后把结果送回主循环」 |

还有三条最容易被忽略的：

* **指定复用哪个 demo 的哪个文件**——不说，AI 会从零重写一套；
* **先要最小版本**——一个 agent + 两个工具能跑通，再谈技能、记忆、后台；
* **要离线测试**——不调模型就能验证解析、路径防护、重试和降级，调模型只验证「接得上」。

### 第五步：拿一个例子走一遍

假设要做「每天把会议记录整理成纪要，并且只能写 `workspace/notes`」：

1. **任务画像**：每天一次；输入是一段文字；交付 `workspace/notes/YYYY-MM-DD.md`；
   单次 1 分钟内；失败要明确报错，不能静默。
2. **选零件**：模型配置（任一 `config.py`）+ 工具（照 `function_call_demo` 的写法加一个
   `write_note(date, content)`）+ 权限（`privilege_demo` 的 folder 模式）。**不选**后台任务
   （1 分钟内可同步等）、不选 MCP（没有外部系统）、暂不选记忆（按日期归档本身就是记忆）。
3. 先让 AI 交装配清单，确认文件树和流程，再让它写第一版；
4. 第一版只跑离线测试 + 一次真实输入，通过了再加要素。

**迭代时用这条追加提示词**，而不是把第一版需求重发一遍：

```text
在刚才的实现上增加 <要素>，要求：
1. 只改必要的文件，列出每个文件的 diff 级说明；
2. 新增的失败路径要有兜底（不抛异常、给出可读原因）；
3. 补对应的离线测试，并说明原来的测试为什么不会被破坏；
4. 如果这个要素和现有权限/提示词冲突，先指出来再改。
```

### 第六步：验收清单

一个「完整 agent」至少要满足下面几条，缺一条就还只是 demo：

- [ ] 缺 `OPENAI_*` 时启动即退出，提示缺少哪个变量（且不打印值）；
- [ ] 工具 / 技能 / MCP 失败时把错误回填给模型，而不是让进程崩掉；
- [ ] 有超时和重试上限，不会无限烧 token；
- [ ] 长任务不阻塞对话（后台 + 结果回传）；
- [ ] 产出落盘到明确目录，路径有边界检查；
- [ ] 记忆、归档是文件，不是靠上下文硬记；
- [ ] 离线测试覆盖解析、路径防护、重试、降级；
- [ ] 提示词里的权限描述和代码里的检查一致；
- [ ] 日志和报告里没有密钥、没有 `os.environ` 全量输出。

### 常见错误

| 错误 | 后果 | 正确做法 |
| --- | --- | --- |
| 一次要求「把十个 demo 全拼起来」 | 代码量爆炸，出错定位不到 | 先 1 个 agent + 2 个工具，跑通再加 |
| 只写角色设定，不写交付物格式 | 每次输出都不一样，无法验收 | 输出契约写死（路径、小节、JSON 字段） |
| 把技能正文直接塞进 system prompt | 上下文爆、触发混乱 | 只放 `name` + `description`，正文按需 load |
| 用对话上下文当记忆 | 重启就失忆 | 记忆落文件，摘要 + 归档 |
| 让 agent 同步等长任务 | 对话卡死、超时重来 | 后台任务 + 结果回传 |
| 权限只写在提示词里 | 模型可以用别的路径绕过 | 代码层拦截，提示词与其保持一致 |
| 没有离线测试就接真模型 | 改一次调一次，烧钱且慢 | 纯函数测试 + 假模型回环 |
| 在子目录里 `uv init` | 共享环境失效，另建 `.venv` | 项目级文件只在根目录一份 |

### 一句话总结

**提示词里写清「目标 + 交付物 + 边界 + 失败策略 + 验收标准」，代码里只保留必须由代码保证的边界**——
其余交给模型判断；每加一个要素，就问一次「它的失败路径长什么样」。

## 注意事项

* **不要**在任何 demo 目录里执行 `uv init`，也不要新建 `pyproject.toml`、`.gitignore`、
  `.python-version`——项目级文件只有根目录一份，重复一份会让 uv 把子目录当成独立项目、
  另建 `.venv`，共享就失效了；
* 文档也统一放根目录本文件——`multi_agent_demo` 的说明已经并入，其它 demo 的
  `README.md` 是各自的详细说明，需要时可以按同样方式并入；
* 依赖只写在根 `pyproject.toml`，锁文件只有根 `uv.lock`；
* 换机器或重装环境：根目录 `uv sync` 即可（Python 3.12 由 uv 管理）；
* IDE：VS Code 打开 `agent_demo` 根目录或任意子文件夹时，手动把解释器选成
  `D:\code\ai\agent_demo\.venv\Scripts\python.exe`（仓库不提交 `.vscode/` 配置）。
