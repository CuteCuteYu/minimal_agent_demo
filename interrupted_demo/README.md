# interrupted_demo：Ctrl+C 打断 agent，并把对话历史存进 interrupt.md

演示一个“可以被打断、打断后还能接着聊”的 agent loop：

* 用户在**终端**里按 `Ctrl+C`，正在执行的 agent 立即停下；
* 正在跑的前台命令、已经启动的常驻任务**真的被结束**（不是只停止打印）；
* 打断之前的**全部对话历史**（每一次用户输入 + 每一次 agent 输出）写进
  `interrupt.md`；
* 用户继续输入时，`interrupt.md` 的内容作为对话历史，排在这次输入**之前**
  一起发给模型——模型知道“上一轮做到哪、为什么断了”。

用 **OpenAI Agents SDK** 实现，但不依赖任何 Windows 专有 API；命令、SIGINT、
异步等待全部走 Python 标准库。

## 需求对照

| # | 需求 | 代码落点 |
| --- | --- | --- |
| 1 | 打断后停止当前所有命令 | `main.py::run_turn` 收到 SIGINT → `result.cancel("immediate")`；`processes.py::CommandRunner.kill_all` / `BackgroundTasks.stop_all` 逐个 `Popen.kill()` |
| 2 | 把所有对话历史存进 `interrupt.md` | `transcript.py::Turn` 记录每轮；`SessionHistory.render_document` 生成 Markdown；`write_interrupt_file` 原子写盘 |
| 3 | 继续对话时带上 `interrupt.md` | 启动时 `load_history` 读入旧文件；`SessionHistory.build_prompt` 把历史放在【本次用户输入】之前 |

## 运行

```powershell
cd interrupted_demo

uv run python main.py          # 交互式；Ctrl+C 打断，/exit 退出
uv run python main.py "请先起一个常驻服务，再跑一个 120 秒的慢任务"
uv run python main.py /clear   # 只删除 interrupt.md，不调用模型
uv run python test_units.py    # 16 组离线测试，不调用模型
```

> 本目录**不建自己的 `.venv`**：Python 环境由上层 `agent_demo\.venv` 共享。
> 不要在 `interrupted_demo` 里执行 `uv init`，也不要新建 `pyproject.toml`。

### 一次完整的演示

在交互式会话里输入：

```
先起一个常驻服务，再跑一个 120 秒的慢任务
```

终端里会依次看到：

```
[工具调用] start_task({"label":"常驻服务","program":"python","args":["service_task.py"]})
[t=   2.1s] [任务] 已启动 task-01（pid 19920）：常驻服务
[工具结果] { "ok": true, "task_id": "task-01", ... }

[工具调用] run_command({"program":"python","args":["slow_task.py","120"],"timeout_seconds":180})
[t=   3.2s] [命令] 已启动 pid 4092
```

这时按 `Ctrl+C`：

```
[打断] 已停止 2 个命令/任务，对话历史已写入 interrupt.md（827 字符）。
[打断] 直接输入下一句话即可继续；这条输入会带上 interrupt.md 作为对话历史。
[t=   7.3s] [会话] ✗ 第 1 轮被 Ctrl+C 打断；已停止 2 个进程；历史已保存
```

回到输入提示符后，直接问：

```
刚才我们做到哪了？
```

启动横幅会显示“发现 interrupt.md（N 字符）”，模型能准确说出上一轮起了
`task-01`、跑了 `slow_task.py 120`、按 Ctrl+C 时两个进程都被停掉。

## 一次打断的完整时序

```
用户 Ctrl+C
   │
   ▼
main.py 的 SIGINT 处理器（主线程）
   │  ① 快照：当时还活着的 前台命令 / 后台任务
   │  ② loop.call_soon_threadsafe(interrupt_event.set)
   ▼
watcher 协程（事件循环里）
   │  result.cancel("immediate")        ← SDK 自带的中断入口
   ▼
RunResultStreaming.stream_events() 正常结束
   │  已流式打印的文本留在 text_parts
   ▼
run_turn 收尾
   │  CommandRunner.kill_all()          前台命令 Popen.kill()
   │  BackgroundTasks.stop_all()        常驻任务 Popen.kill()
   │  SessionHistory.add(被中断的一轮)
   │  write_interrupt_file(interrupt.md)
   ▼
回到 input()，等下一句话
   │
   ▼
下一次 build_prompt：interrupt.md 内容在前，本次输入在后 → Runner.run_streamed
```

关键点：**SIGINT 处理器不直接操作 asyncio 内部状态**。它只做一个线程安全的
唤醒（`call_soon_threadsafe`），真正的取消交给事件循环里的 watcher。这样既
不会被信号处理器的重入搞乱，也能在 Windows 上稳定工作（实测自定义处理器在
阻塞等待时也能被及时调用）。

## 为什么用 SDK 的这些能力

| SDK 能力 | 在本 demo 里的用途 |
| --- | --- |
| `Runner.run_streamed` + `RunResultStreaming.stream_events` | 边生成边打印；被打断时已经打印的文本能存进历史 |
| `RunResultStreaming.cancel("immediate")` | SDK 自带的用户中断入口（文档示例就是 `if user_interrupted(): result.cancel(...)`），取消 run loop、工具任务和事件队列 |
| `RunItemStreamEvent`（`tool_call_item` / `tool_call_output_item`） | 记录这一轮调过哪些工具，写进 `interrupt.md` 的“本轮已经发生的工具调用” |
| `function_tool` | 把 `run_command` / `start_task` 等 async 函数暴露给模型；取消会以 `CancelledError` 传进工具协程 |
| `Agent` / `Runner` | 主 agent 本体，没有额外封装 |

**为什么不用 `RunState`**：`RunState` 是为“工具审批中断”设计的（`state.approve()`
/ `state.reject()` 后继续），而这里的中断是用户主动取消整轮，没有待审批的
工具调用需要恢复。

**为什么不用 `SQLiteSession`**：需求明确要求把历史落到可读的 `interrupt.md`，
并在下一次请求里显式带过去。自己维护 `SessionHistory` 能保证“文件里是什么、
发给模型的就是什么”，也方便人直接打开检查。如果只需要进程内记忆、不要求
Markdown 文件，`SQLiteSession` 是更省事的选择——`Runner.run(..., session=...)`
会自动读写历史。

## 跨平台：没有 Windows 专有 API

| 事情 | 做法 | 说明 |
| --- | --- | --- |
| 启动命令 | `subprocess.Popen([program, *args], shell=False)` | Windows 底层是 `CreateProcessW`，POSIX 是 `execvp`；Python 处理引号，不经过 `cmd` / `/bin/sh` |
| 结束进程 | `Popen.kill()` | Windows 是 `TerminateProcess`，POSIX 是 `SIGKILL` |
| 等待/超时 | `asyncio.to_thread(proc.communicate, timeout=...)` | 阻塞调用放到线程，外层协程可取消 |
| Ctrl+C | `signal.signal(SIGINT, handler)` + `loop.call_soon_threadsafe` | 标准库；Windows 主线程可用，POSIX 也可用 |
| 事件循环 | 一个 `asyncio.new_event_loop()` 贯穿整个会话 | 不用每轮 `asyncio.run`，避免 httpx 客户端跨事件循环报 `Event loop is closed` |
| 后台任务日志 | `Popen(stdout=log_file)` | 不经过父进程管道，父进程退出后日志仍可读 |

代码里没有 `ctypes`、`taskkill`、Job Object、`CREATE_NEW_PROCESS_GROUP`、
`msvcrt` 之类的东西；`processes.py` 里唯一的平台判断只用于把 argv 拼成
**给人看的**命令行（`list2cmdline` / `shlex.join`），不参与执行。

### 边界：只杀直接子进程

因为命令不经过 shell，一个 `program + args` 就是一个进程，`Popen.kill()`
足够。如果子进程自己又启动了孙进程，本 demo **不会**递归清理；需要树形清理
时可以在 `processes.py::kill_process` 里换成跨平台的 `psutil`，但那会引入
新依赖。需要管道、重定向、多步逻辑时，正确做法是写一个 Python 脚本再运行，
而不是拼 shell 命令。

## `interrupt.md` 长什么样

```markdown
# 会话历史（interrupt.md）

> 本文件由 interrupted_demo 在用户按下 Ctrl+C 打断 agent 时自动生成。
> ...

- 生成时间：2026-12-02 19:15:56
- 已有轮次：1（正常完成 0，被打断 1）
- 当前状态：第 1 轮被用户用 Ctrl+C 打断，已停止 2 个命令/任务

## 第 1 轮（已中断）

**用户：**

请严格按顺序做两件事……

**Agent（被打断）：**

（这一轮还没有产生任何回答文本，模型可能还在思考或执行工具。）

**本轮被停止的命令 / 任务：**

- 后台任务 常驻服务（task-01，pid 19920）
- 前台命令 ...python.exe slow_task.py 120（pid 4092）

**本轮已经发生的工具调用：**

- `start_task` {"label":"常驻服务","program":"python","args":["service_task.py"]}
- `run_command` {"program":"python","args":["slow_task.py","120"],"timeout_seconds":180}
```

文件是**原子写入**的：先写 `interrupt.md.tmp`，再 `os.replace` 成
`interrupt.md`。写到一半又被 Ctrl+C 时，读到的仍是上一份完整文件。

## 终端命令

| 输入 | 作用 |
| --- | --- |
| 普通一句话 | 交给 agent；若存在 `interrupt.md`，历史会先发给模型 |
| `/status` | 历史轮次、`interrupt.md` 状态、前台命令、后台任务 |
| `/clear` | 清空内存历史并删除 `interrupt.md`；不停止后台任务 |
| `/stop` | 停止所有后台任务 |
| `/exit` / `退出` | 退出（空闲时 Ctrl+C 也可以退出） |
| `/help` | 命令列表 |

退出码：`0` 正常；`1` 启动参数为空；`2` 有一轮失败；`130` 被 Ctrl+C 打断
（一次性模式）或空闲时 Ctrl+C。

## 文件与产物

| 路径 | 作用 |
| --- | --- |
| `main.py` | agent loop、SIGINT 处理、流式执行、工具定义 |
| `transcript.py` | `Turn` / `SessionHistory` / `interrupt.md` 读写与提示词拼装 |
| `processes.py` | 跨平台前台命令与后台任务管理 |
| `config.py` | 读 `openai*` 环境变量，切到兼容网关的 `chat_completions` |
| `slow_task.py` | 慢任务脚本（每秒一行，`Ctrl+C` 可打断） |
| `service_task.py` | 常驻任务脚本（定时心跳，不会自己退出） |
| `test_units.py` | 16 组离线测试（进程、超时、取消、历史结构） |
| `interrupt.md` | 被打断时生成；下一次启动/下一次输入作为历史 |
| `workspace/tasks/` | 后台任务日志 `task-01.log` … |

`interrupt.md` 和 `workspace/` 都是运行时产物，已被根 `.gitignore` 忽略。

## 测试覆盖

`uv run python test_units.py`（不联网、不调用模型）：

* `interrupt.md` 里正常轮 + 打断轮都在，含停止的进程和工具调用；
* 还没有输出就被打断时，文件会明确写“还没有产生回答文本”；
* 旧文件内容（legacy）不会被新轮次覆盖；
* `build_prompt` 里历史一定在【本次用户输入】之前；
* 没有历史时提示词就是纯用户输入，不额外加前缀；
* 原子写盘、BOM 读取、空文件/缺失文件；
* 前台命令成功/非零退出、超时杀进程、取消杀进程；
* SIGINT watcher 真的调用 SDK 的 `cancel("immediate")`；
* 后台任务启动/停止/批量停止、日志尾部读取。

## 已知取舍

* **历史每次都整份重发**：`build_prompt` 把 legacy + 所有轮次都带上，长会话会
  越来越贵；需求要“所有对话历史”，这里不做摘要/截断。真要控成本，可以在
  `SessionHistory.render_body` 里加“只保留最近 N 轮 + 一份摘要”的策略。
* **`interrupt.md` 只在打断时刷新**：正常 `/exit` 不会重写它。所以新进程启动时
  看到的是“最后一次打断时的历史”，不是上一次会话的全部正常轮次。进程内继续
  对话不受影响（`history.turns` 在内存里）。
* **只杀直接子进程**：见上文“边界”。
* **共享控制台**：子进程和父进程在同一个控制台/进程组里，Ctrl+C 会同时送达；
  demo 再把仍然存活的进程 `kill()` 一遍。所以报告里可能写“已停止 2 个”，
  即使其中某个是自己响应 Ctrl+C 退出的——两种路径都算停止。
* **信号快照有极小窗口**：SIGINT 到达时工具可能刚好在 `Popen` 前后；报告以
  “信号时刻还活着的进程”为准，`kill_all` 再兜一次底。
* **没有权限限制**：命令的工作目录是本 demo 目录，但没有限制模型访问其它路径；
  需要权限边界时参考 `privilege_demo`。
