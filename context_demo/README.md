# context-demo：上下文接近 144k 时自动压缩历史的 agent loop

用 **OpenAI Agents SDK** 实现一个“上下文快满就自己整理记忆”的 agent loop：每轮输出之后
量一次上下文，接近 144k（默认到 90% = 129,600）就**单独启动一个压缩 agent**，把更早的
对话压成一份摘要，再用「摘要 + 最近几条原文」替换掉会话历史。

| 部分 | 职责 |
| --- | --- |
| **agent loop**（`main.py::run_session`） | 一次进程 = 一段对话；每轮「用户输入 → 主 agent → 检查上下文 →（到线才）压缩」 |
| **主 agent** | 带着会话历史干活；需要时查压缩归档、把交付物写到 `workspace/files/` |
| **ContextWatcher** | 挂在 `Runner.run(hooks=...)` 上，模型每回一次就记下这次请求真实的 `input_tokens` |
| **压缩 agent** | 到线后 `Runner.run` **新开一条对话**，只拿“更早的旧对话 + 上一版摘要”，输出一份摘要 |
| **编排层** | 决定切哪一段、先把原文落盘、再用摘要替换历史（模型碰不到 session） |

---

## 需求 1：每次输出之后检查上下文长度

“上下文长度”有两个来源，**取大**：

| 来源 | 怎么来的 | 用途 |
| --- | --- | --- |
| **实测** | `ContextWatcher.on_llm_end` 从 `ModelResponse.usage` 里取 `input_tokens + output_tokens` | 网关报了多少就看多少，这是准的 |
| **估算** | 按 session 里的历史文本算：中文 1 字符 ≈ 1 token，其余 4 字符 ≈ 1 token，加 900 的提示词/工具开销 | 网关不报 usage 时兜底；也覆盖“最后一轮输出还没进过请求”的部分 |

`ContextWatcher` 挂在 `Runner.run(worker, ..., hooks=watcher)` 上：模型每回一次（包括
“决定调用工具”的中间步）都会触发 `on_llm_end`，于是**每次模型输出之后**都记了一笔。
一轮结束后 `check_context()` 再按会话历史估算一次，两者取大，和触发线比较：

```
[上下文] 本轮上下文约 1,629 / 触发线 1,620（1,800 的 90%） = 101%｜实测 1,338 / 估算 1,629
```

为什么不在“一轮中间”直接换历史：`Runner.run` 正在用一份内存里的输入列表跑这一轮，
中途清空 session 会让“这一轮写回历史”和“刚写进去的摘要”互相覆盖。所以探针在轮内只
记录，真正的替换发生在每轮结束之后；触发线留 10% 的余量，就是用来吸收轮内最后几步的
增长的（`max_turns=12` 也是这个余量的兜底）。

## 需求 2：接近 144k 就启动独立的压缩 agent

触发线 = 窗口 × 90%：

```
144,000 × 0.90 = 129,600 tokens
```

不到 144,000 就动手，是因为**压缩 agent 自己也要把这段历史读一遍**：它的一次请求里
要放“旧对话全文 + 指令 + 上一版摘要”。如果等到 144,000 再压，光把历史塞进压缩 agent
就超窗了。90% 这个比例正好让“要压的那段 + 指令 + 输出”待在窗口内。

到线之后，`compress_history()` 用 `Runner.run(compress_agent, prompt)` **新开一条对话**：

* 它看不到主 agent 正在做的事，也看不到主 agent 的工具定义，上下文预算全花在读旧历史上；
* 一次最多 2 轮、输出上限 1,500 tokens，只回一段中文摘要；
* 摘要固定按六节组织：用户目标与约束 / 已完成的事 / 关键事实与数字 / 用户的偏好与纠正 /
  未完成与下一步 / 仍有效的产出文件。

## 需求 3：怎么压缩

一次压缩的完整流程（`compress_history()`）：

```
会话历史 ──┬─ 更早的（要压掉的） ──▶ 归档 transcript-NN.md（先落盘）
           │                     └─▶ 压缩 agent ──▶ 摘要
           └─ 最近的（原样保留） ────────────────┐
                                                   ▼
                     session.clear_session() + add_items([摘要消息, *最近几条])
                                                   ▼
                                      下一次请求：一份摘要 + 最近几条原文
```

几个关键决定：

* **切分只切在用户消息上**：工具调用和它的输出是一个整体，从中间切开，保留下来的历史
  会以 `function_call_output` 开头，下一次请求直接 400。`split_history()` 会从候选位置
  一路往回挪到最近的用户消息，找不到就退化成“整段一起压”。
* **最近的几条原样保留**：默认最多 6 条，且总预算跟着窗口走（15%，最多 24,000 tokens）。
  细节不经过模型转述，最近一轮的上下文最完整。预算不够时先截长文本（工具结果最大），
  再从最旧的一端**整组**丢；工具调用参数是 JSON，永远不截。
* **摘要是一条 `role=user` 消息**：各家兼容网关对 system 消息的位置限制不一样，user
  最保险；内容开头写明“这是上下文压缩摘要 · 第 N 次 · 覆盖了哪些消息、原文在哪”，
  模型才不会把它当成用户新提的要求。
* **压缩是有损的，所以原文另存**：每次压缩先把被压掉的旧对话完整写进
  `workspace/context/transcript-NN.md`（单条最多 4,000 字符），主 agent 之后可以用
  `search_archive` 按关键词回查。摘要负责“记得住”，归档负责“查得到”。
* **失败不阻断**：压缩 agent 超时/报错/输出太短（比如只回一句“好的”）时，走
  `fallback_compaction_summary()`：不调用模型，按固定规则拼一段“自动摘录”，历史照样变短。
  loop 不会卡在“永远超线”的状态里。
* **一次压缩必须见效**：替换历史后再量一次；如果还是超线（保留的最近几条自己就很大），
  就丢掉原样保留的部分、只留摘要。
* **版本号与审计**：`compact-01.md`、`compact-02.md`……记录触发时的实测用量、压缩前后
  条数与估算、覆盖了多少条、摘要来源（压缩 agent 还是兜底）、模型实际看到的那版摘要。

## 用到了 SDK 的哪些原有功能

| SDK 能力 | 这里怎么用 |
| --- | --- |
| `SQLiteSession` | 对话历史存本地 SQLite（`workspace/session.db`），进程重启还能接着聊 |
| `Runner.run(..., session=...)` | 每轮自动带上历史、自动写回，不用手工拼 `input` 列表 |
| `session.get_items()` / `clear_session()` / `add_items()` | 检查前读历史；压缩时清空再写回“摘要 + 最近几条” |
| `RunHooksBase.on_llm_end` | 每次模型输出后拿 `ModelResponse.usage`，记录真实输入 tokens |
| `Agent` + `Runner.run` | 压缩 agent 就是另一个 `Agent`，每次压缩都是全新对话（无工具、无人格） |
| `ModelSettings(max_tokens=…)` | 控制主 agent 单次回复长度、压缩 agent 摘要长度 |
| `function_tool` | 主 agent 的 `write_file` / `read_file` / `list_files` / `search_archive` |

SDK 里其实自带了一个 `OpenAIResponsesCompactionSession`（session 装饰器，每轮判断后调用
`responses.compact` 接口压缩历史），思路和这里一样。没用它是因为它只支持 OpenAI
Responses API 的模型名（`gpt-*` / `o*`），而本 demo 走第三方 `/chat/completions`
网关（`deepseek-v4.1-flash`），拿不到 `responses.compact`。这里用“自有压缩 agent +
手工替换 session”复刻了同样的三段式：**每轮判断 → 压缩 → 替换历史**；换成 OpenAI 官方
通道时，把 `compress_history()` 换成那个 session 装饰器即可。

## 运行

```powershell
cd context_demo
uv run python main.py                                    # 交互式：/reset 清空历史，/exit 退出
uv run python main.py "帮我写一份周报"                    # 只做这一件，做完退出
uv run python main.py /reset                             # 只清空会话历史，不调用模型
uv run python test_units.py                              # 25 组纯函数 + 编排测试，不调用模型，约 1 秒
```

### 几轮就能看到压缩（小窗口演示）

144k 的窗口要聊很久才会到线，演示时把窗口调小：

```powershell
$env:CONTEXT_WINDOW_TOKENS="6000"      # 触发线变成 5,400
$env:CONTEXT_KEEP_RECENT_ITEMS="4"     # 压缩后原样保留最近 4 条
uv run python main.py                  # 接着聊 3~4 轮
```

可调的环境变量：

| 变量 | 默认 | 作用 |
| --- | --- | --- |
| `CONTEXT_WINDOW_TOKENS` | `144000` | 上下文窗口 |
| `CONTEXT_TRIGGER_RATIO` | `0.90` | 触发比例（到窗口的这个比例就压） |
| `CONTEXT_TRIGGER_TOKENS` | 空 | 直接给绝对触发线，优先于上面两个 |
| `CONTEXT_KEEP_RECENT_ITEMS` | `6` | 压缩后原样保留的最近消息条数 |
| `CONTEXT_KEEP_RECENT_TOKENS` | `0` | 原样保留部分的 token 预算；`0` = 自动（窗口的 15%，最多 24,000） |
| `CONTEXT_AGENT_TIMEOUT` | `600` | 单轮主 agent 的本地超时（秒） |
| `CONTEXT_COMPACT_TIMEOUT` | `300` | 压缩 agent 的本地超时（秒） |

> 本目录**不建自己的 `.venv`**：Python 环境与其他 demo 共用 `agent_demo\.venv`。
> 不要在 `context_demo` 里执行 `uv init` 或手写 `pyproject.toml`。

退出码：`0` = 所有轮次都正常；`2` = 有轮次失败（异常/超时）；`1` = 启动参数为空。

## 一次实测时间线（窗口 1,800，为了几轮内看到压缩）

```
[会话] 这是新会话：没有任何历史，第一轮结束后开始按轮检查上下文
[主agent] → 开始处理：用两句话说明：为什么上下文快满时要压缩历史？
[上下文] 本轮上下文约 1,300 / 触发线 1,620（1,800 的 90%）= 80%｜实测 1,159 / 估算 1,300

[主agent] → 开始处理：再用两句话说明：压缩有什么代价、怎么降低代价？
[上下文] 本轮上下文约 1,629 / 触发线 1,620 = 101%｜实测 1,338 / 估算 1,629
[压缩agent] → 上下文 1,629 ≥ 触发线 1,620，单独启动压缩 agent（要压 3 条旧消息，约 400 tokens）
[压缩agent] ← 摘要 355 字符（约 302 tokens）
[上下文] ← 已替换会话历史：6 条 / 1,629 → 1 条 / 1,298；审计 workspace\context\compact-01.md

上下文已压缩：第 1 次压缩：6 条 / 1,629 tokens → 1 条 / 1,298 tokens（摘要覆盖 3 条）
  审计：workspace\context\compact-01.md
  原文：workspace\context\transcript-01.md
```

压缩之后进程退出、再启动，横幅会显示：

```
已有历史：1 条 / 约 1,298 tokens（开头是一条压缩摘要）—— 会接着用它
```

再问“你最早记得我问过什么”，主 agent 直接答出了压缩前那条问题的内容——摘要真的在当
记忆用。窗口只有 1,800 时，压缩后的历史里光“系统提示词 + 工具定义”就占约 900 tokens，
所以每次压缩后很快又到线；真实 144k 窗口下这个固定开销占比可以忽略。

## 文件与产物

| 路径 | 作用 |
| --- | --- |
| `workspace/session.db` | `SQLiteSession` 的对话历史；`/reset` 清空的就是它 |
| `workspace/context/compact-NN.md` | 第 N 次压缩的审计：触发时的用量、前后条数、摘要来源、放进上下文的摘要 |
| `workspace/context/transcript-NN.md` | 第 N 次压缩压掉的旧对话原文；`search_archive` 搜的就是这里 |
| `workspace/files/` | 主 agent 的交付文件 |
| `main.py` | agent loop、两个 agent、探针、切分/估算/替换、归档与审计 |
| `config.py` | 读 `openai*` 环境变量（注册表优先），切到兼容网关的 chat_completions 通道 |
| `test_units.py` | 阈值 / 估算 / 切分 / 提示词 / 替换 / 兜底 / 归档检索 / SQLite 往返 |

`workspace/` 已被根 `.gitignore` 忽略；历史、归档、交付物都在里面，删掉 `workspace/`
就等于把这次会话彻底忘掉。

## 已知取舍

* **压缩点在一轮结束之后**：轮内只记录不替换（原因见上）；触发线 90% 的余量就是留给
  轮内最后几步的。要更激进，把 `CONTEXT_TRIGGER_RATIO` 调小，代价是压得更频繁。
* **摘要是模型的转述**：六节模板是硬要求，但仍可能漏细节。补偿手段是归档 +
  `search_archive`；不想让模型自己去翻，也可以把 `MAX_ITEM_CHARS` 调大、让归档更完整。
* **一次压缩不保证“压到很小”**：压完 = 摘要 + 最近几条（窗口的 15%）。要更小就调小
  `CONTEXT_KEEP_RECENT_TOKENS` 或 `CONTEXT_KEEP_RECENT_ITEMS`。
* **成本**：每次压缩多一次模型调用（读一遍要被压掉的历史）；换来的是后续每轮都变短。
  压缩频率完全由触发线决定，正常使用下一天可能都触发不了一次。
* **估算是启发式**：中文按 1 字符 1 token 偏保守，所以可能比真实用量早压一点点；
  精确值仍以网关的 `usage` 为准（日志里的“实测”）。
* **兼容网关可能不报 usage**：这时日志会写“网关未返回用量，按历史估算”，只靠估算工作。
* **历史远大于窗口时**（比如单轮就塞了几十万字）：压缩 agent 也要按自己的预算截断/省略
  最旧的条目（审计和日志里会写省略了多少条），不会分块多轮压缩——真遇到这种量级，
  该先改工具（比如让工具结果落盘、只回摘要），而不是指望压缩兜住。
