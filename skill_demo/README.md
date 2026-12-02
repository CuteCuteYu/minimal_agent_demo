# skill_demo

用 **OpenAI Agents SDK** 写一个「技能（Skill）」的最小闭环：

> 用户只在 `.agents/skills/<技能名>/SKILL.md` 写一个 Markdown 文件，
> 不改 Python，agent 下次启动就能发现它，并在任务匹配时按里面的步骤执行。

技能 = YAML frontmatter（`name` + `description`）+ Markdown 正文。
`description` 决定「什么时候用」，正文决定「怎么用」。

## 一次对话里技能到底怎么生效

```
启动
  .agents/skills/*/SKILL.md
        │  ① 扫描：只读 frontmatter 里的 name + description
        ▼
system prompt 里的技能目录（正文不在里面）
        │  ② 用户提问，模型判断任务和哪个 description 匹配
        ▼
load_skill("release-notes")          ← SDK 在本进程执行
        │  ③ 返回 SKILL.md 正文 + references/ 文件清单
        ▼
模型按正文执行
        │  正文说「先读 references/template.md」
        ▼
read_skill_resource("release-notes", "references/template.md")
        │  ④ 只读需要的那一个文件
        ▼
最终回答
```

三级加载的好处：

* 技能再多，启动时也只占「名字 + 描述」那几行上下文；
* 正文只在模型决定用这个技能时才进上下文；
* `references/`、`scripts/` 里的细节，用到才读。

技能写错时，只有它自己不可用：加载器把错误收进报告，agent 仍能启动、仍能回答别的问题。

## 运行

```powershell
cd skill_demo

uv run python main.py --check          # 只检查技能加载：不联网、不需要密钥
uv run python main.py                  # 默认问题：整理 1.4.0 发布说明
uv run python main.py "把这段讨论整理成会议纪要：……"   # 换一个问题
uv run python main.py --skills-dir PATH --check       # 检查另一个技能目录
uv run python test_units.py            # 16 组离线单测，不调用模型，约 1 秒
```

需要 `OPENAI_API_KEY` / `OPENAI_BASE_URL` / `OPENAI_MODEL` 三个环境变量。
取法与其它 demo 一致（见 `config.py`：Windows 注册表里的持久化值优先于进程环境变量）。
模型通道不同：本 demo 显式走 Responses API，而不是 Chat Completions（见下节）。
依赖只有 `openai-agents` 和 `pyyaml`，都已经写在仓库根目录的 `pyproject.toml` / `uv.lock` 里。

`--check` 是最该先用的命令：它把「模型到底能看到哪些技能、哪些技能坏了、坏在哪」
一次性打印出来，不花 token。

退出码：

| 退出码 | 含义 |
| --- | --- |
| 0 | 正常 |
| 1 | 命令行参数 / `OPENAI_*` 配置有问题 |
| 2 | 调用模型失败（网络、网关、密钥、模型报错） |
| 3 | `--check` 发现技能加载错误 |
| 130 | Ctrl+C 中断 |

## 模型通道：Responses API

和其它 demo 不同，skill_demo 显式走 Responses API：`OpenAIResponsesModel` +
`set_default_openai_api("responses")`。原因是本机网关的 Responses 实现有两个坑，
`config.py` 里已经处理：

* `https://api.wokey.ai/responses` 返回 200，但 output 为空；
* `https://api.wokey.ai/v1/responses` 才正常，所以 base_url 末尾不是 `/v1` 时会自动补上。

切换后实测：普通 function tool（`load_skill` / `read_skill_resource`）调用正常；
但 `ShellTool` 的 `shell` 工具仍会被网关静默忽略（响应里 `tools: null`、output 为空），
所以本 demo 没有采用参考代码里的 `ShellTool` 路线。

## 目录

```
skill_demo\
├─ .agents\
│  └─ skills\                         ← 用户唯一需要关心的目录
│     ├─ release-notes\
│     │  ├─ SKILL.md
│     │  └─ references\template.md
│     └─ meeting-notes\
│        └─ SKILL.md
├─ main.py                            ← Agent + 两个工具 + 时间线打印
├─ skills.py                          ← 发现 / 解析 / 校验 / 错误分级（不 import agents）
├─ config.py                         ← OPENAI_* → 兼容网关模型对象
├─ test_units.py                      ← 16 组离线单测
├─ run.log                            ← 本机一次真实运行输出（已被 .gitignore 忽略）
└─ README.md
```

## 加一个技能（用户唯一要做的事）

1. 新建文件夹 `.agents/skills\my-skill\`；
2. 在里面写 `SKILL.md`，开头必须是 YAML frontmatter，`name` 和 `description` 必填：

```markdown
---
name: my-skill
description: 这个技能做什么、什么时候用。写清楚触发场景，模型靠这句话决定用不用它。
---

# 标题

## 步骤

1. ……
2. ……

## 约束

- ……
```

3. 运行 `uv run python main.py --check` 确认加载成功；
4. 重新启动 agent（本 demo 只在启动时扫描一次，不做热加载）。

写法与 Anthropic 的 skill-creator 建议一致：frontmatter 只有元数据，正文保持精简，
细节拆到 `references/`。几条实用规则：

* `name` 建议和文件夹名一致；不一致只是警告，仍会加载，但按目录名/技能名查找时容易困惑。
* 正文控制在 500 行内；细节放 `references/`，并在正文里写一句「先读哪个文件」。
* 技能正文里提到的文件，用相对技能目录的路径写，例如 `references/template.md`；
  模型会用 `read_skill_resource` 读取，不要假设内容。
* 只写「做什么、怎么做、输出什么格式」，不要写「你可以随意发挥」这类空话。

## `SKILL.md` 具体是怎么解析的

解析全部在 [skills.py](skills.py) 里，不依赖 `agents`，所以可以离线单测。
整体是「先发现、再读取、再切 frontmatter、再校验」四段，任何一段失败都只影响当前技能。

### 1. 发现：哪些目录算技能

`SkillLibrary.load(root)` 只遍历技能根目录的**直接子目录**：

* 根目录里的普通文件（README、散落的 `.md`）直接忽略；
* 子目录里必须有 `SKILL.md`，没有就记一条 `error` 并跳过；
* 目录里只有小写 `skill.md` 时，错误信息会明确点名（Windows 文件系统不区分大小写，
  Linux 上会因大小写找不到文件）；
* 空目录会额外提示「目录是空的」；
* 不会递归到 `.agents/skills/a/b/SKILL.md`：技能只认一层。

### 2. 读取：字节和编码

```python
raw = skill_file.read_bytes()          # 超过 128 KB 直接报错
text = raw.decode("utf-8-sig")         # 自动去掉 BOM
```

* `128 KB` 是硬上限，超过就跳过，提示把细节拆到 `references/`；
* 用 `utf-8-sig` 解码，所以 Windows 记事本存的 BOM 不会破坏第一行 `---`；
* 解码失败会报「第 N 个字节坏了」，而不是笼统的「读取失败」；
* CRLF 不用特殊处理，后面的正则同时接受 `\r\n` 和 `\n`。

### 3. 切 frontmatter：正文和元数据分界

用一条非贪婪正则找「第一行 `---`」到「第一个单独成行的 `---`」：

```python
_FRONTMATTER_RE = re.compile(
    r"\A---[ \t]*\r?\n(?P<yaml>.*?)(?:\r?\n)?---[ \t]*(?:\r?\n|\Z)",
    re.DOTALL,
)
```

* `\A` 要求 `---` 必须是文件最开头；前面有空行会单独报错；
* 结束分隔符必须是单独一行，正文里出现的 `---` 不会被误当成结束；
* 分隔线之间的内容交给 YAML，分隔线之后的全部是 `body`；
* `body` 只去掉开头的空行，正文内部的格式原样保留；
* 没有闭合、没有 frontmatter、第一行不是 `---`，会得到三条不同的错误信息。

### 4. YAML：只取需要的字段

用 `yaml.safe_load` 解析分隔线之间的块，而不是自己写半吊子解析器：

* 空块 → `frontmatter 是空的`；
* 解析结果不是 `key: value` 映射 → 报类型错误；
* YAML 语法错误 → 带行号（`mark.line + 2`，因为前面还有一行 `---`）；
* 只读取 `name` 和 `description`，多余字段忽略，方便以后扩展；
* `description` 支持 `>` / `>-` 这类折叠写法，解析后统一把连续空白压成一个空格，
  保证系统提示里一行一个技能。

### 5. 字段校验：什么算可用

| 字段 | 规则 | 不满足时 |
| --- | --- | --- |
| `name` | 必填字符串；去首尾空白；≤ 64 字符；不能含空白、`/`、`\`；不能是 `.` / `..` | `error`，技能跳过 |
| `description` | 必填字符串；折叠空白后不能为空；超过 1024 字符 | 空 → `error`；超长 → `warning`，系统提示里截断 |
| `body` | 可以为空；超过 500 行 | 空 → `warning`；超长 → `warning` |
| `name` vs 目录名 | 建议一致（不区分大小写） | 不一致 → `warning`，仍然加载 |

`name` 与目录名不一致时仍然加载，查找时先按 `name`，再按目录名兜底；
但建议改成一致，否则两个名字混用容易困惑。

### 6. 去重和入库

```python
Skill(
    name="release-notes",
    description="把零散的 commit…",
    body="# 发布说明生成\n…",
    folder=Path(".../.agents/skills/release-notes"),
    skill_file=Path(".../release-notes/SKILL.md"),
    resources=("references/template.md",),
)
```

* 技能名按 `casefold()` 查重，不区分大小写；
* 目录名排序后依次加载，**先加载的保留**，后加载的重名技能记 `error` 并跳过；
* `error` 的技能不会进技能库，但其他技能继续加载；
* `warning` 的技能照常进库。

### 7. 资源索引：正文之外的文件

* 启动时只做索引：`rglob("*")` 收集技能目录下除 `SKILL.md` 外的所有文件，
  存成 `references/template.md` 这种 POSIX 相对路径；
* 文件内容不读，直到模型调用 `read_skill_resource`；
* 读取时再次做安全检查：拒绝绝对路径、盘符路径、`..`、指向目录外的符号链接；
  单文件上限 512 KB，必须能按 UTF-8 解码，单次回填上限 6 万字符。

所以「解析」的产出不是一个字符串，而是 `Skill` 对象 + `SkillIssue` 列表：
系统提示只用 `name` / `description`，正文和资源等模型主动调工具时才进入上下文。

## 触发机制是怎么做的

先给结论：**这个 demo 没有用关键词、正则或向量检索来路由技能。**
代码负责准备一张“路由表”并把工具交给模型；匹配动作由模型做语义判断。

### 1. 代码侧：把 description 变成路由表

`build_instructions()` 拼出的 system prompt 长这样：

```markdown
## 可用技能
- meeting-notes：把口语化的会议记录、聊天记录或零散笔记整理成结构化会议纪要……
- release-notes：把零散的 commit、改动清单、PR 列表整理成面向最终用户的发布说明……

## 加载失败的技能（不可用）
- broken-skill：缺少必填字段 description；……

## 使用规则
1. 用户的任务和某个技能的描述对得上时，先调用 load_skill 读取完整说明，再按说明执行。
   技能名只是索引，不能替代正文——不要凭名字猜流程。
2. 正文里提到 references/ 等附带文件时，用 read_skill_resource 读取后再用。
3. 没有匹配的技能就直接回答，不要为了用技能而用技能。
4. 技能加载失败时，把失败原因如实转告用户；不要假装它可用。
```

关键点：

* 这里只有**名字 + 描述**，没有正文。正文在 `load_skill` 返回之前不占上下文；
* 加载失败的技能单独列出来，模型知道它们存在但不可用，不会假装能用；
* 使用规则明确要求「先 load 再执行」，防止模型凭技能名猜流程。

### 2. 模型侧：语义匹配，不是代码匹配

一轮对话的触发路径：

```text
用户问题
   │
   ▼
system prompt 里的技能目录
   │  模型把任务和每个 description 做语义比较
   ├── 都不匹配 ──────────────→ 直接回答
   └── 匹配某个技能
           │
           ▼
   load_skill("技能名")        ← 模型输出的 function_call
           │
           ▼
   返回 SKILL.md 正文 + 资源清单
           │
           ▼
   按正文执行；需要模板再 read_skill_resource(...)
```

所以：

* **触发发生在 `load_skill` 被调用之前**，由模型决定，代码不预先判断；
* 一个任务可以触发多个技能，模型可以多次调用 `load_skill`；
* 没有匹配时不会强行触发，规则里明确写了「不要为了用技能而用技能」；
* `description` 是唯一的语义路由信息，`name` 只是工具参数里的主键。

### 3. 工具侧：只允许读真实存在的技能

`load_skill` 收到名字后做三层查找：

1. 按 `name` 精确匹配（忽略大小写和首尾空白）；
2. 再按目录名匹配，容忍用户把目录名当技能名；
3. 都找不到 → 返回 `[没有这个技能]` + 可用技能列表。

如果技能存在但加载失败，返回 `[技能加载失败]` + 具体原因 + 修复建议，
而不是抛异常。这样模型只能拿到真实文件的内容，不能凭空编造一个技能正文；
即使模型调错名字，也能根据返回值自我纠正。

### 4. 为什么不用代码做关键词触发

* 用户说法太散：同义词、口语、英文名、否定句（“这次不用发布说明”）都能让关键词表失效；
* 技能描述本来就是自然语言，模型做语义比较比维护一张关键词表更稳；
* 代码只保留必须由代码保证的边界：只能加载已发现的技能、路径不能越界、
  失败必须可见、正文不能提前泄漏进 prompt。

代价是触发质量取决于 `description`。写描述时按「做什么 + 什么时候用」来写，
把用户可能说的词、场景和同义词都放进去；如果两个技能描述高度重叠，
模型可能选错——这时改描述，而不是改代码。

### 5. 怎么验证触发

* `--check` 只验证解析，不验证触发；它不会调用模型。
* 跑一轮真实问题，看 `[时间线]` 里有没有 `load_skill`：
  * 没出现 → 描述和任务不匹配，改 `description`；
  * 出现但返回 `[技能加载失败]` → 看启动报告里的 `[技能错误]`；
  * 出现 `[没有这个技能]` → 模型传错了名字，返回值里会列出可用技能。
* 默认问题里包含“发布说明”，而 `release-notes` 的描述里明确列了
  “发布说明”“更新日志”“changelog”等说法，所以能稳定触发。

本 demo 每次启动只扫描一次技能目录，修改 `SKILL.md` 后需要重新启动进程，没有热加载。

## 技能从哪个目录找

默认从**脚本所在目录**和它的**上一级目录**里找 `.agents/skills`，先找到的先用：

* `skill_demo\.agents\skills` —— 放在 demo 里面（本仓库的放法）；
* `agent_demo\.agents\skills` —— 放在仓库根目录，和 `skill_demo` 同级。

只向上看一级是刻意的：再往上会走到用户主目录，把全局技能目录误当成项目技能。
技能放在更深的位置时，用 `--skills-dir` 显式指定。启动时第一行 `[技能] 根目录：……`
就是本次实际使用的目录。

## 错误处理

技能是用户手写的文件，出错是常态。这里的原则是：**加载期不抛异常，错误要能原样给用户和模型看**。

| 场景 | 级别 | 表现 |
| --- | --- | --- |
| 技能根目录不存在（默认路径） | 警告 | agent 正常启动，提示怎么创建 |
| `--skills-dir` 指向的目录不存在 | 错误 | 报告路径错误；`--check` 退出码 3 |
| 子目录里没有 `SKILL.md` | 错误 | 跳过该技能；若只有小写 `skill.md`，提示文件名大小写 |
| 文件不是 UTF-8 / 读不了 / 超过 128 KB | 错误 | 跳过该技能，给出具体原因 |
| 开头没有 frontmatter / 没闭合 / YAML 语法错 | 错误 | 跳过；YAML 错误带行号 |
| frontmatter 为空或不是 `key: value` | 错误 | 跳过 |
| 缺 `name` / `description` / 类型不对 / name 非法 | 错误 | 跳过，并说明该补哪个字段 |
| 两个技能重名（不区分大小写） | 错误 | 先加载的保留，后加载的跳过 |
| `name` 与文件夹名不一致 | 警告 | 仍然加载；按目录名也能找到 |
| `description` 超过 1024 字符 / 正文超过 500 行 / 正文为空 | 警告 | 仍然加载，建议拆分或补正文 |
| `read_skill_resource` 路径越界、绝对路径、`..` | 工具内拒绝 | 返回「读取失败」，不抛异常、不读目录外文件 |
| 资源文件不存在 / 不是 UTF-8 / 超过 512 KB | 工具内拒绝 | 返回原因和现有文件清单 |
| 工具里出现意料之外的异常 | SDK 兜底 | 自定义 `failure_error_function` 回填异常类型 + 原因，模型能转告用户 |

这些错误会在三个地方出现，保证不会「静默失效」：

1. 启动时打印 `[技能错误]` / `[技能警告]`；
2. 写进 system prompt 的「加载失败的技能」一节，模型知道哪些技能不可用；
3. 模型真的调用坏技能时，`load_skill` 返回 `[技能加载失败]` 和修复建议，而不是抛异常。

`test_units.py` 覆盖了上表所有分支，包括「一个坏技能不影响好技能」和「正文不能泄漏进 system prompt」。

## 关于网上那段 `SandboxAgent + Skills` 参考代码

结论：**这段写法在当前的 SDK（PyPI 最新 0.26.2，也就是本仓库安装的版本）上不能原样运行**，
参数名和导入路径都对不上；而且本机没有它需要的 sandbox 运行时。实测差异：

| 参考代码 | 0.26.2 的实际情况 |
| --- | --- |
| `from agents import SandboxAgent, SandboxRunConfig` | `ImportError`；实际在 `agents.sandbox` 里 |
| `LocalDirLazySkillSource(path=Path("./.agents/skills"))` | 参数是 `source=`，且要 `LocalDir(src=...)` |
| `Skills(sources=[skill_source])` | 没有 `sources`；实际是 `Skills(lazy_from=...)`，`skills_path` 决定沙箱内落点（默认 `.agents`） |
| `Capabilities([Shell(), Skills(...)])` | `Capabilities` 只有 `default()`；能力列表直接传给 `SandboxAgent(capabilities=[...])` |
| `SandboxRunConfig()` | 必须提供 `client=` 或 `session=`，否则源码直接抛 `ValueError` |

官方文档里 0.26.2 的正确形态是：

```python
source = LocalDirLazySkillSource(source=LocalDir(src=Path(".agents/skills")))
capability = Skills(lazy_from=source)     # skills_path 默认 ".agents"
agent = SandboxAgent(..., capabilities=[Shell(), capability])
result = await Runner.run(agent, prompt, run_config=SandboxRunConfig(client=...))
```

但这条路在本机走不通，而且和本 demo 的目标不完全一致：

* sandbox 在 0.26.2 里还是 beta，必须先有 sandbox client；
* `UnixLocalSandboxClient` 只在非 Windows 平台导出；`DockerSandboxClient` 还需要
  额外的 Docker SDK，本机没有 Docker CLI；远程 sandbox 要账号和密钥；
* sandbox 的 `Skills` 是「把技能挂进沙箱，让模型用 shell 自己打开 `SKILL.md`」，
  不是本例这种「本地工具按需返回正文」，依赖和信任边界都更重；
* 它的本地源解析比较宽松：缺 `name` 用目录名、缺 `description` 用
  "No description provided." 兜底，不会像本 demo 一样明确报错——和「加载错误要可见」的要求相反。

所以这里保留了**不依赖 sandbox 的本地加载器**，但目录和文件格式与参考代码一致：
`.agents/skills/<名字>/SKILL.md`。以后如果要迁到 sandbox，同一批 `SKILL.md` 可以直接复用，
本加载器的校验和 `--check` 还可以当迁移前的静态检查。

参考：

* [Sandbox Agents Quickstart](https://openai.github.io/openai-agents-python/sandbox_agents/)
* [Skills 能力参考](https://openai.github.io/openai-agents-python/zh/ref/sandbox/capabilities/skills/)
* [指南：LocalDirLazySkillSource 的 source 指宿主机目录](https://github.com/openai/openai-agents-python/blob/64cd5dfc/docs/zh/sandbox/guide.md)

## 关于 `ShellTool + environment.skills` 的写法

结论：这段的字段名和 0.26.2 是对得上的，但**仍然不能直接运行**，而且不适合本 demo 的目标。

1. **构造就失败**：`ShellTool with local environment requires an executor.`
   `type: "local"` 必须同时提供一个自己实现的 `executor` 回调；SDK 不自带本地 shell
   执行器（不会帮你起 PowerShell / bash）。
2. **切到 Responses API 之后，网关仍然不支持它**：我们已经把本 demo 切到了
   `/v1/responses`，普通 function tool 正常；但带 `shell` 工具的请求虽然返回 200，
   响应里却是 `tools: null`、output 为空，模型根本没有机会调用 shell。
   网关只完整支持 function tool。
3. **`skills` 不是「自动加载 SKILL.md」**：它只是把 `name` / `description` / `path`
   作为元数据随 `environment` 发给模型，SDK 本地既不读正文，也不校验 frontmatter；
   模型还得自己用 shell 去 `cat` 文件。这和「放一个 SKILL.md 就自动加载、加载失败要可见」
   的要求正好相反。

所以这个写法没有采用。当前实现把同一个 `.agents/skills` 目录用两个 **function tool**
（`load_skill` / `read_skill_resource`）暴露给模型，走已经切好的 Responses API，
并且保留了完整的解析、校验和错误处理。

如果以后确实要走 `ShellTool`，还需要：网关/模型真正支持 shell tool（不只是接受请求），
外加自己实现的本地 `executor`；`SKILL.md` 的读取、索引和校验仍然得自己补。

## 文件说明

| 文件 | 作用 |
| --- | --- |
| `skills.py` | 核心：扫描技能目录、解析 frontmatter、校验字段、错误分级、资源读取与路径防护 |
| `main.py` | 把技能目录写进 system prompt，注册 `load_skill` / `read_skill_resource`，打印工具调用时间线 |
| `config.py` | 与其它 demo 相同的环境变量 → 兼容网关的 Responses API 模型（自动补 `/v1`） |
| `test_units.py` | 离线单测：正常加载、BOM/CRLF、各种坏 frontmatter、重名、越界读取、工具接线、prompt 不泄漏正文 |
| `run.log` | 一次真实运行的完整输出（含 `[时间线]`），用于对照 |
