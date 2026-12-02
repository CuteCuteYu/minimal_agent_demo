# back_ground_task_demo：一个后台任务agent，Python 启动 + 监控 + 回传

主 agent 遇到长任务时**不等待**：把任务交给一个独立的「后台任务agent」。这个 agent
用 Python `subprocess` 启动一个完全独立的进程（Windows 底层仍是 CreateProcess，
Linux/macOS 用新 session），然后**在同一个 agent loop 里**持续观察终端输出和 PID；
主 agent 只等“进程已启动”，拿到 PID 后向用户做阶段汇报，结束当前这一轮。

任务完成后，按主循环的状态分两路：

* **主循环还在跑** → 结果先排队，这一轮结束的瞬间立刻送进主循环；
* **主循环已经空闲** → 结果直接唤醒主循环，带着之前的对话历史启动新一轮 agent 继续任务。

> 这一版把“启动进程”和“监控进程”合并进了**同一个后台任务 agent**：
> 不再有“管理器用 Windows API 启动 + 另建一个监控 agent”两套东西。启动方式也
> 从直接调 `CreateProcessW` 换成 Python `subprocess.Popen`，所以 Windows / Linux /
> macOS 都能用。

---

## 一、需求对照

| # | 需求 | 落点 |
| --- | --- | --- |
| 1 | 用户需要长任务时启动后台任务 | 主 agent 系统提示 + `main.py::long_task_hint`（关键词提示，不替模型做决定） |
| 2 | 启动进程用 Python 代码，兼容其他操作系统 | `process_launcher.py::launch_process`（`subprocess.Popen`；Windows 透传独立进程标志，POSIX 用 `start_new_session`） |
| 3 | 启动和监控结合到一个 agent；主 agent 不等待 | `background.py::build_background_agent`：同一 agent 先调 `start_process`，再调 `wait_for_change`；主 agent 的工具只等“启动成功”，不等任务完成 |
| 4 | 后台完成时主循环未完成 → 排队，主循环完成后立刻传送 | `background.py::DeliveryRouter`：`begin_turn` / `submit` 进 `pending` / `end_turn` 立刻入 inbox |
| 5 | 后台完成时主循环已完成 → 主动启动 agent，发送结果 + 之前对话历史 | `DeliveryRouter.submit` 直接入 inbox → supervisor 被唤醒 → `AgentSession.handle_background` 用同一个 `SQLiteSession` 开新一轮 |

> **“结束主循环”在本 demo 里的含义**：结束**当前这一轮 agent run**，把控制权交回
> 进程级 supervisor，而不是让 Python 进程退出。需求 4/5 要求“稍后把结果送回来 /
> 主动启动新循环”，必须有一个常驻的接收方；如果进程直接退出，就没人接结果了。
> supervisor 只做事件分发，不调用模型；进程退出 = 整段会话结束。

## 二、两个循环 + 一个后台任务agent

```
用户输入
   │
   ▼
主 agent 一轮（AgentSession.run_turn，带 SQLiteSession 历史）
   ├─ 短任务 ──► 直接回答 ──► 本轮结束
   └─ 长任务 ──► start_background_task
                    │  创建任务、调度后台任务agent
                    ▼
        后台任务agent-bg-NN（一个独立的 Runner.run）
          1) start_process ──► Python subprocess.Popen
          2) wait_for_change × N（看日志 + PID/退出码）
          3) 进程结束 ──► 最终 JSON 报告
                    │
                    ▼
              编排层复核：进程真的结束了吗？
                    │
                    ▼
               BackgroundResult
                    │
                    ▼
              DeliveryRouter
              ├─ busy  → pending ──► end_turn() ──► inbox ──► 主循环下一轮
              └─ idle  → inbox ──► 唤醒 supervisor ──► 新一轮 agent（同一份历史）
```

* **主 agent 一轮**：`AgentSession.run_turn`，用 `Runner.run(..., session=SQLiteSession)`；
  这一轮里所有工具调用、用户输入、回答都会进历史。
* **后台任务agent**：一个独立的 `Runner.run`，没有主 agent 的会话历史；它只负责
  “启动这个进程 + 判断这个进程结束没有”。
* **supervisor**：`main.py::run_session` 里的 while，只等 `inbox`：
  用户输入 / 后台完成 / EOF；它不判断任务，也不调用模型。

## 三、一次完整时间线（实测）

```
[t= 2.3s] [后台任务] → 已创建 bg-01「单agent验证」，交给后台任务agent 启动并监控
[t= 2.3s] [后台任务agent] → 已创建「后台任务agent-bg-01」
[t= 3.6s] [后台任务agent] → bg-01 已用 Python subprocess 启动：PID 13516，日志 ...\bg-01.log
[t= 5.9s] [主agent] ← 本轮完成（历史 0 → 5 条）
         主 agent 的回答：已启动 bg-01……后台任务agent 正在监控……我不会等待它
[t= 9.1s] [后台任务] bg-01 进程已结束（PID 13516，退出码 0，exited）
[t=12.6s] [后台任务agent] ← bg-01 结论：成功（退出码 0）
[t=12.6s] [后台任务] ← bg-01 成功，来源 background_agent
[t=12.6s] [编排] bg-01 完成，主循环空闲 → 立即唤醒主循环，启动新一轮 agent
[t=14.6s] [主agent] ← 本轮完成（历史 5 → 7 条）
         主 agent 的最终回答：任务成功、每段输出、结果/日志/报告位置
```

如果任务在主 agent 还在生成阶段汇报时就结束了，日志会变成：

```
[编排] bg-01 完成，但主循环仍在进行 → 排在第 1 位，等这一轮结束立刻送过去
[编排] bg-01 之前已排队 → 主循环刚结束，立即投递给主 agent
```

## 四、需求 1：长任务怎么识别

识别分两层，**最终决定权在主 agent**：

1. **关键词提示**（`main.py::LONG_TASK_KEYWORDS` / `long_task_hint`）：
   用户输入命中“批量、爬取、下载、编译、训练、转码、扫描、全量、几分钟、
   后台任务……”时，编排层会在用户输入后面附一段提示，提醒主 agent 优先用后台任务。
   它只提醒，不替代模型判断——用户说“写一份 300 字周报”不会命中。
2. **主 agent 系统提示**：明确写了“预计超过 30 秒就不要在当前轮同步做”，
   并给出启动后必须做的三件事（阶段汇报、任务 ID/PID/日志、明确不等待）。

短任务、概念解释、写短文仍然直接做完，不会为了演示而强行后台化。

## 五、需求 2：跨平台启动（Python `subprocess`）

`process_launcher.py::launch_process` 是唯一的启动入口：

| 细节 | 做法 |
| --- | --- |
| 启动 API | `subprocess.Popen`；Windows 上 CPython 底层调用 `CreateProcessW` |
| Windows 独立性 | `CREATE_NEW_PROCESS_GROUP` + `CREATE_NO_WINDOW` + 尽量 `CREATE_BREAKAWAY_FROM_JOB` |
| POSIX 独立性 | `start_new_session=True`（新 session，父进程退出不会带走它） |
| stdout/stderr | 直接重定向到 `workspace/background/bg-NN.log`，不经过父进程管道 |
| stdin | `DEVNULL`，后台任务不应该等键盘输入 |
| 编码 | 环境变量强制 `PYTHONIOENCODING=utf-8`、`PYTHONUNBUFFERED=1`、`PYTHONUTF8=1` |
| 退出判断 | `Popen.poll()`（保留的进程句柄）+ `pid_alive()` 二次复核 |
| 日志读取 | `LogTailer` 按字节偏移增量读，只交出完整行，不切断 UTF-8 多字节字符 |
| 父进程退出 | 子进程是独立 session / 进程组；父进程只持有句柄，不拥有“关闭即杀”的关系 |

命令不经过 shell：Windows 交给 CreateProcess（venv python 会被改写，见下）；POSIX 用
`shlex.split` 拆 argv。所以不支持 `|`、`>`、`&&` 这类 shell 语法；需要复杂逻辑就写脚本，
让后台任务运行脚本。

> **PID 一致性（已修复）**：Windows 上 `.venv\Scripts\python.exe` 是一个 launcher，
> 它会再启动 base 解释器；如果直接 Popen 这个 launcher，报告 PID 会是 launcher 的，
> 而脚本里 `os.getpid()` 是 base 解释器的——两者对不上。
> `process_launcher._prepare_python_command` 现在会识别“命令的第一个 token 就是当前
> `sys.executable`”的情况，改为启动 `sys._base_executable`，并传入
> `__PYVENV_LAUNCHER__` 指向 venv launcher。base 解释器仍然使用 venv 的
> `pyvenv.cfg` / site-packages（`sys.prefix` 仍是 venv），但全程只有一个进程，
> 报告 PID 与脚本 `os.getpid()` 完全一致。Linux/macOS 的 venv 通常没有这一层。

## 六、需求 3：一个 agent 同时启动和监控

`BackgroundTaskManager.launch` 不再自己启动进程；它只创建任务对象，然后：

1. 创建 `后台任务agent-bg-NN`，把任务 ID、命令、工作目录、日志路径告诉它；
2. `launch` 等一个 `started_event`：后台任务agent 的第一步必须调用
   `start_process`，工具里执行 `task.start()`（即 `process_launcher.launch_process`），
   成功后 set 这个 event，并把 PID 写进 `bg-NN.json`；
3. 主 agent 的工具拿到 PID 后返回，主 agent 向用户汇报并结束本轮；
4. 后台任务agent 继续在同一个 `Runner.run` 里反复调用 `wait_for_change`，
   观察终端输出和 PID，直到进程结束，输出最终 JSON。

`start_process` 和 `wait_for_change` 都在同一个 agent 的工具列表里，共享同一个
`BackgroundTask`。因此“启动”和“监控”不是两个 agent、也不是两段编排代码，而是
一个 agent loop 的两个阶段。

“启动成功之后才让主 agent 继续”由 `started_event` 保证：如果 agent 没有调用
`start_process`、或启动命令失败，`launch` 会在 `BG_START_TIMEOUT`（默认 45 秒）
内报错，任务被清理，主 agent 会收到“启动失败”，不会出现“以为启动了、其实没有”的状态。

### 复杂逻辑怎么写：先写脚本

后台任务的命令**不经过 shell**，`|`、`>`、`&&` 不会被解释。主 agent 的工具列表里
因此有 `write_task_script`：

1. 主 agent 判断任务需要管道/循环/多步骤/JSON 解析等复杂逻辑；
2. 调用 `write_task_script(filename, content)`，脚本只能写到
   `workspace/scripts/`（只允许 `.py`，不能带目录，单文件默认 ≤ 20,000 字符）；
3. 再调用 `start_background_task("...", "python workspace/scripts/xxx.py <参数>")`；
4. 脚本从 demo 根目录运行，能 import 共享 `.venv` 的依赖；stdout/stderr 自动写日志，
   不要在脚本或命令里再加重定向。

提示词里明确告诉主 agent 和后台任务agent：**不要用 shell 管道/重定向，复杂逻辑写成
脚本**；后台任务agent 看到的命令只是一条已经拼好的 argv/命令行。

### 环境变量：继承，但不要泄露

子进程会继承当前进程的全部环境变量，包括 `OPENAI_API_KEY` 等敏感变量。这是为了让
后台脚本在需要时能调用模型，但主 agent 和后台任务agent 的提示词都明确要求：

* 不要 `print(os.environ)`，不要遍历/输出整个环境变量表；
* 不要把密钥写进命令行参数、日志、报告或产出文件；
* 任务不需要模型/密钥时，脚本不要读取这些变量；需要时只读必要的单个变量；
* `start_background_task` 的返回值也会再次提醒这一点。

当前实现**故意不做自动剥离**：如果需要更严格的隔离，可以在
`process_launcher.launch_process` 的 `env` 字典里过滤敏感变量，或给
`start_background_task` 增加“干净环境”选项；demo 选择把规则写进 agent 提示词，
避免后台脚本因为缺少变量而静默失败。

## 七、监控判定与兜底

后台任务agent 的工具：

| 工具 | 作用 |
| --- | --- |
| `start_process()` | 第一步：用 Python subprocess 启动进程，返回 PID/日志 |
| `wait_for_change(timeout_seconds)` | 阻塞到“有新输出”或“进程退出”或超时，返回 PID/退出码/新增输出快照 |
| `read_log_tail(tail_chars)` | 读日志末尾，用于复核完整输出 |

判定规则写进 agent 的 instructions：

1. **PID / 退出码是硬依据**：`wait_for_change` 返回“已结束（退出码 …）”或 PID 不存在，才算结束；
2. **终端输出只是线索**：`[TASK_DONE]` / `[TASK_FAILED]` 不能单独作为结束依据；
3. 进程没结束就不许输出最终结论，继续 `wait_for_change`；
4. 退出码非 0 或输出有明确报错 → `failed`；退出码 0 且无明确报错 → `success`；
   任务明确打印 `[TASK_FAILED]` 时，即使退出码是 0 也按 `failed` 处理；
5. 结束后输出 JSON：

```json
{"status":"success|failed","summary":"一句话结论","highlights":["关键进展"],"errors":[]}
```

编排层不盲信 agent：

* agent 说完成、但 PID 还在 → **复核，继续确定性等待进程结束**；
* agent 超时 / 报错 / 输出无法解析 → `fallback_verdict` 用退出码 + 日志末尾生成报告；
* 退出码非 0 时，即使模型说“成功”，最终状态也强制为 `failed`；
* 超过 `BG_TASK_MAX_SECONDS` 仍未结束 → 停止监控，状态 `timeout`；**不会杀死进程**
  （它是完全独立的）。

完成后写两份东西：

* `workspace/background/bg-NN-report.md`：状态、退出码、耗时、摘要、要点、错误、日志末尾；
* `bg-NN.json`：PID、命令行、工作目录、日志、报告、状态，供下一轮进程/人工排查。

## 八、需求 4 / 5：两条投递路径

`DeliveryRouter` 只做一件判断：**当前有没有主 agent 在一轮里跑**。

```python
# 主循环开始一轮
router.begin_turn()

# 后台任务agent 完成时
if router.busy:
    router.pending.append(result)       # 需求 4：排队，不打断当前轮
else:
    router.inbox.put_nowait(event)      # 需求 5：空闲 → 立即唤醒

# 主循环这一轮结束（finally 里也会调用）
for result in router.end_turn():        # pending → inbox，下一件事就是它
    ...
```

* **需求 4（主循环未完成）**：结果进 `pending`；这一轮 `run_turn` 的 `finally` 调
  `router.end_turn()`，把 pending 按顺序放进 `inbox`。supervisor 的下一次
  `await inbox.get()` 立刻拿到，不需要轮询、不需要等超时。
* **需求 5（主循环已完成）**：supervisor 正停在 `await inbox.get()`；`submit` 直接
  `put_nowait`，它立刻醒，调用 `AgentSession.handle_background` 启动新一轮
  `Runner.run`。这一轮用的是**同一个 `SQLiteSession`**，所以“之前的对话历史”
  （用户说过什么、主 agent 已经汇报过什么）会一起发给 AI。

多个任务同时完成时，pending 按完成顺序逐个投递，每个结果都会触发一次
“处理后台通知”的 agent 轮次；不会丢结果，也不会把几条结果合并成一条。

## 九、运行

```powershell
cd back_ground_task_demo

# 交互式：/status 看后台任务，/reset 清空会话历史，/exit 退出
uv run python main.py

# 一次跑完：默认会等后台结果送达（否则进程退出后没人接收）
uv run python main.py "请用后台任务运行 python slow_task.py --seconds 30 --steps 6，任务名“30秒演示任务”"

# 演示“主 agent 不等待”：本轮结束就退出，不等后台（结果不会再自动送回）
uv run python main.py --no-wait "请用后台任务运行 python slow_task.py --seconds 60"
```

一次典型交互：

```text
请输入你想让我做的事（/status 查看后台任务，/reset 清空历史，/exit 退出）：帮我跑一个 30 秒的批量导出
[t= 2.9s] [后台任务] → 已创建 bg-01「30 秒批量导出」，交给后台任务agent 启动并监控
...
主 agent 的回答：
已启动后台任务 bg-01……我不会等待它，后台任务agent 完成后会把结果送回主循环。

（约 30 秒后，用户还没输入新内容）
[t=34.2s] [编排] bg-01 完成，主循环空闲 → 立即唤醒主循环，启动新一轮 agent
主 agent 对后台任务 bg-01 的回答：
任务成功……结果文件是 workspace/background/demo-slow-task-result.md……
```

演示脚本 `slow_task.py`：

```powershell
# 成功：分段打印进度，写结果文件，输出 [TASK_DONE]，退出码 0
uv run python slow_task.py --seconds 10 --steps 4

# 失败：中途打印错误，输出 [TASK_FAILED]，退出码 2
uv run python slow_task.py --seconds 10 --steps 4 --fail
```

主 agent 启动它时，命令直接写 `python slow_task.py --seconds 30` 即可；
`normalize_command` 会把 `python` 换成**当前解释器**，保证能 import 到共享 `.venv`
的依赖。

## 十、可调参数

| 环境变量 | 默认 | 作用 |
| --- | --- | --- |
| `BG_AGENT_TIMEOUT` | `600` | 主 agent 一轮的本地超时（秒） |
| `BG_START_TIMEOUT` | `45` | 主 agent 等“后台任务agent 启动进程”的上限；不是等任务完成 |
| `BG_POLL_INTERVAL` | `0.5` | 任务/监控轮询间隔（秒） |
| `BG_MONITOR_WAIT_SECONDS` | `30` | `wait_for_change` 单次默认等待上限 |
| `BG_MONITOR_MAX_TURNS` | `40` | 后台任务agent 最多模型轮数（启动 + 监控 + 收尾） |
| `BG_MONITOR_TIMEOUT` | `1800` | 后台任务agent 整体本地超时（秒） |
| `BG_TASK_MAX_SECONDS` | `7200` | 从任务启动算起，最多监控多久；超时只停监控、不杀进程 |
| `BG_OUTPUT_CHUNK_CHARS` | `4000` | 单次给 agent 的新增输出上限 |
| `BG_REPORT_TAIL_CHARS` | `6000` | 报告/通知里保留的日志末尾长度 |
| `BG_MAX_SCRIPT_CHARS` | `20000` | `write_task_script` 单个脚本的字符上限 |

模型配置沿用其它 demo 的约定：`OPENAI_API_KEY`、`OPENAI_BASE_URL`、`OPENAI_MODEL`；
Windows 上注册表里的持久化设置优先于当前进程环境变量。

## 十一、文件与产物

| 路径 | 作用 |
| --- | --- |
| `main.py` | 主 agent、工具、会话、supervisor、两路投递的入口 |
| `background.py` | 后台任务对象、后台任务agent（启动+监控）、判定/兜底、`DeliveryRouter`、报告 |
| `process_launcher.py` | 跨平台 `subprocess.Popen` 启动、PID 检查、日志增量读取 |
| `runlog.py` | 主循环/后台/agent 共用的时间线日志 |
| `config.py` | 读取 `openai*` 环境变量并切到兼容网关 |
| `slow_task.py` | 模拟耗时任务的演示脚本 |
| `test_units.py` | 21 组离线测试（不调用模型） |
| `workspace/background/bg-NN.log` | 后台进程的 stdout + stderr |
| `workspace/background/bg-NN.json` | 任务元数据（PID、命令行、状态、报告位置） |
| `workspace/background/bg-NN-report.md` | 后台任务agent 的结论/兜底报告 |
| `workspace/scripts/` | 主 agent 用 `write_task_script` 写的复杂任务脚本 |
| `workspace/session.db` | `SQLiteSession` 的对话历史 |

`workspace/` 已被根 `.gitignore` 忽略。任务编号会扫描已有 `bg-NN.json` 接着往下排，
不会因为重新启动 main.py 而覆盖上一轮的日志/报告。

## 十二、离线测试

```powershell
uv run python test_units.py
```

21 组测试，不调用任何模型，约 4~6 秒：

* `process_launcher` 真启动进程、stdout/stderr 真落日志、退出码/PID 正确；
* venv 场景下报告 PID 与脚本 `os.getpid()` 一致，且 `sys.prefix` 仍是共享 `.venv`；
* 日志增量读取不切断 UTF-8 多字节字符、最后没有换行的半行也能在结束时取出；
* `[TASK_DONE]` 被日志分块读到（`[TASK_` + `DONE]`）时仍能识别；
* 后台任务agent 输出解析、退出码否决模型结论、兜底报告；
* `write_task_script` 只允许 `.py`、拒绝目录/空内容/超长；
* agent 提前返回时，编排层仍会等进程真的结束才投递；
* agent 没有调用 `start_process` 时，`launch` 报错并清理任务；
* `DeliveryRouter`：忙时排队顺序、`end_turn` 立刻投递、空闲直接唤醒；
* `/reset` 不加载模型配置。

## 十三、已知取舍与限制

* **启动阶段有模型延迟**：主 agent 的工具要等后台任务agent 第一次模型调用并执行
  `start_process`（通常 1~4 秒）。这仍然远小于长任务本身，且只等“启动”，不等完成；
  `BG_START_TIMEOUT` 控制这个上限。如果连启动也等不了，可以在工具里直接启动进程，
  但那就不是“启动和监控在同一个 agent”了。
* **venv launcher 的 PID 已统一**：见第五节；`launch_process` 会改写为 base 解释器，
  报告 PID 与脚本 `os.getpid()` 一致；如果显式指定了其它 Python 解释器则不做改写。
* **后台任务agent 有模型调用成本**：每次 `wait_for_change` 是一次模型轮次，但它会阻塞
  到有变化/退出，安静的长任务大约每 30 秒一次，不会 0.5 秒一次空转。
* **超时不杀进程**：`BG_TASK_MAX_SECONDS` 到点只停止监控并投递 `timeout` 报告；
  进程是完全独立的，要停只能自己 terminate（demo 没有做自动杀进程）。
* **子进程继承当前环境变量**：包括 `OPENAI_API_KEY`。提示词已明确要求 agent 不打印
  `os.environ`、不把密钥写进命令行/日志；当前**没有自动剥离**变量，需要更严格隔离时
  可在 `process_launcher.launch_process` 的 `env` 里过滤。
* **命令不经过 shell**：不支持 `|`、`>`、`&&`（输出已经自动落日志）。复杂逻辑先用
  `write_task_script` 写 Python 脚本，再让后台任务执行 `python workspace/scripts/xxx.py`。
* **agent 启动失败不会留下任务**：`launch` 报错并清理任务；主 agent 会收到失败原因，
  由它决定换命令还是直接在当前轮做。
* **`--no-wait` 会放弃结果**：本轮结束进程就退出，后台任务还在跑，但没有后台任务agent
  接收结果；交互式模式不会这样。
* **会话历史按进程隔离**：`SESSION_ID` 带时间戳和 PID，进程退出后下次是“新会话”；
  想跨进程续聊，把 `main.py::SESSION_ID` 改成固定值即可（`context_demo` 就是这么做的）。
