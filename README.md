# agent-demo

一个共享同一份 Python 环境的 agent 示例集合。

## 目录结构

```
agent_demo\
├─ .venv\                # 共享虚拟环境（Python 3.12，所有依赖都装在这里）
├─ pyproject.toml        # 唯一的依赖声明
├─ uv.lock               # 唯一的锁文件
├─ .python-version       # 3.12
├─ .gitignore            # 唯一的忽略规则（覆盖所有 demo 的运行时产物）
├─ .vscode\              # 已把解释器指向共享 .venv
├─ multi_agent_demo\     # 多 agent 并发流水线 demo
├─ todo_demo\            # 待办事项 demo
├─ history_demo\         # 跨会话记忆（memory.md）demo
└─ context_demo\         # 上下文接近 144k 时自动压缩历史 demo
```

项目级文件（`.gitignore`、`.python-version`、`pyproject.toml`、`uv.lock`）只保留根目录一份；
`multi_agent_demo` 的说明已并入本文件，该子目录里不再重复放 `README.md`。

## 为什么只有一份环境

原来虚拟环境在 `multi_agent_demo\.venv`，只有那个文件夹能用，其它 demo 要么装第二份、要么手动指过去。
现在把它提到 `agent_demo` 根目录，所有子文件夹共用：

* uv 会从子文件夹**逐级向上**找到根 `pyproject.toml`，认定项目根就是 `agent_demo`，
  虚拟环境固定是 `agent_demo\.venv`——所以在任何一个 demo 目录里执行
  `uv sync` / `uv run ...`，用的都是同一份环境，不会在子文件夹里另建 `.venv`；
* 依赖和锁文件也都只有根目录一份，装一次所有 demo 都能 import。

环境本身与迁移前完全一致：Python 3.12.11，`openai-agents 0.26.2`、`openai 3.62.2` 等 39 个包（与旧 `.venv` 逐条比对无差异）。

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

## 四个 demo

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

**环境变量**：启动时扫描本机所有以 `openai` 开头的环境变量（大小写不敏感），用到
`OPENAI_API_KEY`（密钥）、`OPENAI_BASE_URL`（兼容 /v1 网关地址）、`OPENAI_MODEL`（模型名）。
取值优先级：**Windows 注册表中持久化的设置 > 进程环境变量**（进程环境只是启动时的快照）；
非 Windows 直接读进程环境。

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
压缩 agent 失败时走确定性兜底摘要，不会卡在"永远超线"。详见 [context_demo/README.md](context_demo/README.md)。

需要新依赖时在任意子目录 `uv add <包名>`，依赖与锁文件统一落在根目录。

## 注意事项

* **不要**在任何 demo 目录里执行 `uv init`，也不要新建 `pyproject.toml`、`.gitignore`、
  `.python-version`——项目级文件只有根目录一份，重复一份会让 uv 把子目录当成独立项目、
  另建 `.venv`，共享就失效了；
* 文档也统一放根目录本文件——`multi_agent_demo` 的说明已经并入，其它 demo 的
  `README.md` 是各自的详细说明，需要时可以按同样方式并入；
* 依赖只写在根 `pyproject.toml`，锁文件只有根 `uv.lock`；
* 换机器或重装环境：根目录 `uv sync` 即可（Python 3.12 由 uv 管理）；
* IDE：用 VS Code 打开 `agent_demo` 根目录时，`.vscode/settings.json` 已指向共享解释器；
  单独打开子文件夹时，手动选 `D:\code\ai\agent_demo\.venv\Scripts\python.exe`。
