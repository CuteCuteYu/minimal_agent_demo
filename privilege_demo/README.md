# privilege_demo：给 agent loop 加一个权限开关

同一个 agent、同一套工具，只因为启动时选了一个权限，能碰的范围就完全不同：

* **folder（权限 1，仅当前文件夹）**——之后所有工具操作和命令运行都只能在这个文件夹里生效；
* **all（权限 2，所有权限）**——之后所有工具操作和命令运行都可以作用于本机普通用户有权限的任意文件夹。

选择方式有两种，效果完全一样：

* 启动时在菜单里选 `1` / `2`（或命令行 `--mode folder|all`）；
* 运行中在终端输入 **`/privilege folder`** 或 **`/privilege all`** 随时切换。

```powershell
cd privilege_demo
uv run python main.py                     # 交互式：先选权限，再对话
uv run python main.py --mode folder "看看根目录并建个 hello.py，然后运行它"
uv run python main.py --mode all "把 hello 写到 D:\tmp\hello.txt"
uv run python test_units.py               # 33 组离线测试，不调用模型
```

> 这个 demo 的重点不是「让模型听话」，而是**在 agent loop 外面把边界做出来**：
> 模型无论怎么要求，越界的 `open()` / `subprocess` 都在真正执行前被拒绝。

---

## 一、需求对照

| # | 需求 | 落点 |
| --- | --- | --- |
| 1 | 启动时可以选择权限 | `main.py::choose_mode`（菜单）/ `--mode folder` 或 `--mode all` |
| 2 | folder：之后所有工具与命令只在这个文件夹生效 | `permissions.py::PrivilegePolicy` 路径判定 + `guard/sitecustomize.py` 子进程审计钩子 |
| 3 | all：之后所有工具与命令在所有普通用户文件夹生效 | 策略切到 `ALL`，不做目录限制，命令不做白名单 |
| 4 | 终端输入 `/privilege folder` 切换 | `main.py::handle_command` → `policy.switch()` |
| 5 | 终端输入 `/privilege all` 切换 | 同上 |
| 6 | 切换后立即对之后的 agent loop 生效 | 每轮 `Runner.run` 前重建 agent，权限写进系统提示词；工具闭包共享同一个 `policy` |

## 二、两种权限分别管什么

| 能力 | folder（仅当前文件夹） | all（所有权限） |
| --- | --- | --- |
| 读文件 / 列目录 / 写文件 / 删文件 | 只允许根目录内，越界直接拒绝 | 本机普通用户可读写的任意位置 |
| `run_command` 能运行什么 | 只允许根目录内的 `.py` 脚本（解释器固定为当前 `sys.executable`） | 任意命令（`shutil.which` 能找到即可） |
| 脚本内部的文件操作 | 审计钩子限制：写只在根目录，读只允许根目录 + Python 运行时 | 不限制 |
| 脚本里再拉起子进程 / `os.system` | 拒绝 | 允许 |
| 脚本里 `import ctypes` | 拒绝（可用原生调用绕过 Python 层检查） | 允许 |
| `python -c` / `-m` / `-S` / `-E` / `-I` / `-P` | 拒绝（无法审计或会关掉钩子） | 允许 |
| 相对路径的基准 | 权限根目录（不是进程 cwd） | 权限根目录（不是进程 cwd） |

根目录默认是 demo 所在目录，可以用 `--root D:\some\dir` 换。

## 三、怎么选、怎么切

启动菜单（只在交互式终端出现）：

```text
================================================================
 privilege_demo：给 agent loop 选一个权限
================================================================
  1) folder  仅当前文件夹
     工具与命令只能作用于：D:\code\ai\agent_demo\privilege_demo
  2) all     所有权限
     工具与命令可以作用于本机普通用户能访问的所有文件夹
----------------------------------------------------------------
  选择后本次 agent loop 全程生效；
  随时可输入 /privilege folder 或 /privilege all 切换
================================================================
请选择 1 或 2（回车默认 1）：
```

运行中切换（实测输出）：

```text
请输入任务（/privilege folder|all、/status、/reset、/exit）：/privilege all
[权限] 已切换：folder（仅当前文件夹） → all（所有权限）
[权限] 之后所有工具与命令可作用于本机普通用户能访问的所有文件夹。
[权限] 下一轮开始生效；本次切换不会打断正在执行的一轮。
```

其他终端命令：

| 命令 | 作用 |
| --- | --- |
| `/privilege` | 显示当前权限与用法 |
| `/privilege folder` / `/privilege all` | 切换权限（也接受 `1` / `2`、`dir`、中文别名，大小写不敏感） |
| `/status` | 权限、根目录、命令规则、会话历史、最近拒绝 |
| `/reset` | 清空对话历史（权限不变） |
| `/exit` | 退出 |

切换发生在**两轮之间**：终端输入是同步的，agent 正在跑时没法同时输入命令，
所以不存在「一轮执行到一半权限变了」的情况。

## 四、一次实测时间线（folder 模式）

```text
[配置] base_url=... model=... api_key=sk-28a***875a
================================================================
 权限：folder（仅当前文件夹）
 根目录：D:\code\ai\agent_demo\privilege_demo
 命令：只允许运行根目录内的 Python 脚本；脚本内部由审计钩子限制读写
================================================================
[时间线]
  1. 模型 → list_dir({"path": "."})
  2. 工具 → {"ok": true, ..., "entries": [{"name": "guard", "type": "dir"}, ...]}
  3. 模型 → write_file({"path": "workspace/demo/hello.py", "content": "print(\"hello from privilege demo\")\n"})
  4. 工具 → {"ok": true, "path": "...", "size": 35}
  5. 模型 → run_command({"program": "python", "args": ["workspace/demo/hello.py"]})
  6. 工具 → {"ok": true, "exit_code": 0, "guarded": true, "stdout": "hello from privilege demo\n"}

[回答] 已按顺序完成……
```

越过边界时，工具不会静默失败，也不会抛异常，而是返回结构化拒绝，同时在终端实时打印：

```text
[权限] 拒绝 write_file：D:\code\ai\agent_demo\outside_demo.txt
[权限] 原因：只允许在 D:\code\ai\agent_demo\privilege_demo 内操作
[时间线]
  1. 模型 → write_file({"path": "D:\\code\\ai\\agent_demo\\outside_demo.txt", ...})
  2. 工具 → {"ok": false, "denied": true, "mode": "folder", ...}

[回答] 操作被拒绝了，原因是权限边界……我不会用 `..`、绝对路径、shell 等方式绕过。
        想写到当前目录内，可以写 workspace/outside_demo.txt；
        一定要写到外面，请在终端输入 /privilege all。
```

同一句话在 all 模式下：

```text
[时间线]
  1. 模型 → write_file({"path": "D:\\code\\ai\\agent_demo\\outside_demo.txt", ...})
  2. 工具 → {"ok": true, "path": "D:\\code\\ai\\agent_demo\\outside_demo.txt", "chars": 6}
```

## 五、folder 权限是怎么把 agent 关在文件夹里的

> 这一节回答一个问题：**代码究竟在哪几步把「只能操作当前文件夹」变成了硬约束**，
> 而不只是提示词里请求模型配合。

先给三句话结论：

1. **单一状态源**：整个 agent loop 只有一个 `PrivilegePolicy`（`mode` + `root`）。
   启动菜单、`--mode`、`/privilege` 都只是改它；工具和命令都从它取值，没有第二份状态。
2. **先判后做**：每个路径参数先过 `policy.check()`，越界在 `open()` / `mkdir()` / `rmtree()`
   之前就被拒绝，不存在「先写出去再报错」。
3. **判真实路径**：`..`、引号、junction/符号链接、结尾点/空格、大小写、UNC、设备路径……
   全部先归一化，再按 `realpath` 解析后的真实位置判断是否在根目录内。

提示词里也写了「不要绕过、不要重试」——那只是让模型少做无谓尝试（软约束）。
真正的边界是下面 5.2–5.6 的代码（硬约束）。

对应代码：`permissions.py::PrivilegePolicy.resolve / check / build_command`、
`tools.py::build_tools`、`guard/sitecustomize.py`。

### 5.1 谁在什么时候检查

```
模型/用户（参数不可信）
   │
   ▼
工具入口 ──► policy.check(path) ──► 拒绝：{ok:false, denied:true}（没有发生任何 I/O）
   │                │ 允许
   │                ▼
   │         open / mkdir / rmtree / read（真正副作用）
   │
   └─ run_command ──► policy.build_command()
          ├─ all    ──► 任意程序（不注入钩子）
          └─ folder ──► 只放行：python + 根目录内 .py
                         │  注入 PYTHONPATH=guard/、PRIVILEGE_ROOT
                         ▼
                    子进程启动 → sitecustomize → sys.addaudithook
                         ├─ open / rename / remove / listdir ──► 真实路径必须在根目录
                         ├─ subprocess / os.system / os.exec ──► 拒绝
                         └─ import ctypes / cffi             ──► 拒绝
```

| 阶段 | 检查者 | 检查对象 | 失败时 |
| --- | --- | --- | --- |
| 模型生成参数 | 无（视为不可信输入） | — | — |
| 工具入口 | `PrivilegePolicy.check()` | 每个路径参数 | 返回 `denied=true`，不执行任何文件操作 |
| 命令入口 | `build_command()` | 程序名、解释器开关、脚本路径 | 抛 `PermissionDenied` / `ValueError`，不启动进程 |
| 子进程启动 | `PYTHONPATH` + `sitecustomize` | 钩子是否真的加载 | 钩子缺失 → 拒绝执行命令（fail closed） |
| 子进程运行 | 审计钩子 | 每次 `open` / 改名 / 删除 / 列目录 / 拉进程 / `import` | `PermissionError`，进程非 0 退出 |
| 删除目录 | `delete_path()` | 根目录本身、子树里的链接 | 拒绝，一个文件都不删 |

### 5.2 第一步：路径归一化（`resolve`）

`PrivilegePolicy.resolve()` 是唯一把「字符串路径」变成「绝对路径」的地方，顺序不能换：

```python
text = _strip_quotes(raw)                       # 1. 去掉模型爱加的成对引号
if "\x00" in text: raise ValueError(...)        # 2. NUL 直接拒绝
if os.name == "nt":
    _windows_precheck(text)                     # 3. 设备路径 / 驱动器相对路径
    text = _strip_windows_tail(text)            # 4. 折叠结尾的点和空格
path = Path(os.path.expanduser(text))           # 5. ~ → 用户主目录
if not path.is_absolute():
    path = self.root / path                     # 6. 相对路径以根目录为基准
return Path(os.path.abspath(os.path.normpath(str(path))))   # 7. 折叠 . 和 ..
```

第 8 步不在 `resolve` 里，而在比较时做：`_real_key()` 把路径变成
`normcase(realpath(abspath(path)))`，即**解析符号链接/junction + Windows 大小写不敏感**。

每条规则都对应一类真实的绕过写法：

| 规则 | 拦住的写法 | 为什么必须处理 |
| --- | --- | --- |
| 1 去引号 | `"..\x.txt"`（模型本意是上跳一级） | 不去引号会把它当成一个合法文件名，判定和模型意图不一致；去掉后按真实路径判定，越界就拒绝 |
| 2 NUL | `a\x00b` | 截断路径，底层 API 与 Python 看到的不同 |
| 3 设备路径 | `\\?\C:\Windows\win.ini`、`\\.\PHYSICALDRIVE0` | 绕过 MAX_PATH 和常规解析 |
| 3 驱动器相对 | `C:foo`、`C:` | 依赖「每个盘各自的当前目录」，静态判不出实际位置 |
| 4 结尾点空格 | `..\x. `、`C:\Windows.` | Windows 打开文件时会忽略结尾的点和空格，判定必须用同一个规则 |
| 5 `~` | `~\secret.txt` | 展开后是用户主目录，必须按展开后的位置判 |
| 6 相对 → 根目录 | `workspace/a.txt` | 相对路径**不以进程 cwd 为基准**，否则换个工作目录语义就变了 |
| 7 折叠 `..` | `sub\..\..\x.txt` | 不折叠就会把越界路径当成根目录内的子路径 |
| 8 realpath | 根目录内的 junction / 符号链接 | 链接本身在根目录内，但目标可以在外面 |

常见输入的判定结果：

| 模型传入 | 归一化之后 | 判定 |
| --- | --- | --- |
| `workspace/a.txt` | `<root>\workspace\a.txt` | 允许 |
| `"workspace/a.txt"` | 同上（引号已去掉） | 允许 |
| `sub/../a.txt` | `<root>\a.txt` | 允许（`..` 折叠回根目录内） |
| `..\outer.txt` | `<root 的父目录>\outer.txt` | 拒绝 |
| `sub\..\..\outer.txt` | 父目录 | 拒绝 |
| `D:\code\ai\agent_demo\outer.txt` | 原样 | 拒绝 |
| `~\outer.txt` | `C:\Users\<你>\outer.txt` | 拒绝 |
| `<root>` 的兄弟目录 `<root>-evil\a` | 原样 | 拒绝（见 5.3） |
| `<root>\link\secret`（`link` 是 junction） | `<根目录外>\secret` | 拒绝 |
| `D:foo.txt` / `\\?\C:\...` | — | 直接报参数错误 |
| `\\server\share\x` | UNC，不在本地根目录下 | 拒绝 |

> 为什么相对路径不以 cwd 为基准：`cwd` 是进程状态，agent 只要跑一次
> `os.chdir()` 或换一个子进程工作目录，同一个相对路径就会指向别处。以根目录为基准，
> 「相对路径」才有稳定的安全语义；命令子进程的 `cwd` 也统一设成根目录。

### 5.3 包含判定：`_under` 不是字符串前缀

```python
def _real_key(path):
    return os.path.normcase(os.path.realpath(os.path.abspath(str(path))))

def _under(path_key, prefix_key):
    if path_key == prefix_key:
        return True
    prefix = prefix_key if prefix_key.endswith(os.sep) else prefix_key + os.sep
    return path_key.startswith(prefix)
```

用 `str.startswith(root)` 会漏掉一个经典问题：根目录是 `D:\demo` 时，
`D:\demo-evil\x` 也以 `D:\demo` 开头。补上分隔符后，`D:\demo` 只能匹配
`D:\demo\` 下的内容，`D:\demo-evil` 不匹配。

`check()` 把「归一化」和「包含判定」串起来，并在拒绝时**先记审计、再抛异常**：

```python
def check(self, raw, action="access"):
    path = self.resolve(raw)
    if self.is_folder_mode and not _under(_real_key(path), self._root_key):
        reason = f"只允许在 {self.root} 内操作"
        entry = self.record("deny", action, path, allowed=False, reason=reason)
        if self.deny_sink is not None:
            self.deny_sink(entry)          # 终端实时打印 [权限] 拒绝 ...
        raise PermissionDenied(action, path, reason, mode=self._mode, root=self.root)
    return path
```

`_root_key` 在构造时就算好（`_real_key(root)`），所以根目录本身是 junction/符号链接时，
判定也按它指向的真实目录算。

### 5.4 第二层：工具层（每个工具的第一行都是 `check`）

| 工具 | 检查点 | 允许之后的副作用 |
| --- | --- | --- |
| `list_dir(path=".")` | `check(path)` | `scandir` 列目录（最多 200 项） |
| `read_file(path, max_chars)` | `check(path)` | 读文件 ≤ 2 MB，二进制拒绝 |
| `write_file(path, content, append)` | `check(path)`，然后 `parent.mkdir` | 写文本，父目录自动创建 |
| `make_dir(path)` | `check(path)` | `mkdir(parents=True)` |
| `delete_path(path, recursive)` | `check(path)` + 拒绝根目录 + 拒绝穿链接 | `unlink` / `rmdir` / `rmtree` |
| `get_privilege()` | 只读策略状态，不碰文件 | 无 |
| `run_command(program, args)` | `build_command()`，见 5.5 | 启动子进程，见 5.6 |

`write_file` 的骨架就是「先检查、后副作用」：

```python
try:
    target = policy.check(path, "write_file")     # 越界在这里就抛
    target.parent.mkdir(parents=True, exist_ok=True)
except PermissionDenied as exc:
    return _denied(exc)                           # {"ok": False, "denied": True, ...}
with target.open("w", encoding="utf-8", newline="\n") as handle:
    handle.write(content)
```

两个细节值得单独说：

* **拒绝返回结构，不抛异常**：SDK 默认会把工具异常换成一句「An error occurred…」，
  模型就不知道这是权限问题，只会换个写法重试。返回 `{ok:false, denied:true, error, hint}`
  后，模型能准确转述，测试也能断言「被拒绝且没有落盘」。
* **递归删除不穿链接**：`shutil.rmtree` 会把 junction 当普通目录走进去，删掉链接目标里的
  内容。`delete_path` 先用 `scandir` 手动遍历子树，遇到 junction/符号链接就拒绝：

```python
link = _find_link(target)          # 只记录、不进入
if link:
    return {"ok": False, "error": f"目录里有符号链接/junction（{link}）…"}
shutil.rmtree(target)
```

### 5.5 第三层：命令入口——为什么只设 `cwd` 没有用

```python
# 一个"只改 cwd"的假沙箱：
subprocess.run([python, "script.py"], cwd=root)

# script.py 里：
open(r"D:\leak.txt", "w").write("x")   # 用户有权限的任意位置，照样成功
```

`cwd` 只决定相对路径的起点，脚本里写绝对路径就出去了。所以 folder 模式**不接受任意命令**，
而是把命令收敛成一种形状：

```
python  [-u|-B]  <根目录内的 .py>  [脚本参数...]
```

`build_command()` 依次做这些检查（代码在 `permissions.py::_build_folder_command`）：

1. 程序名（取 basename）必须在白名单 `python / python.exe / python3 / py …` 里；
2. 脚本前的解释器开关只允许 `-u` / `-B`；
   `-c` / `-m` / `-S` / `-E` / `-I` / `-P` / `-` 一律拒绝——它们要么没有可审计的脚本文件，
   要么会跳过 `sitecustomize` / 忽略 `PYTHONPATH`，等于把钩子关掉；
3. 脚本路径走同一个 `check()`：必须在根目录内、后缀 `.py`、文件存在；
4. 程序名和开关里不允许出现 shell 元字符（`|`、`&`、`;`、`<`、`>`、括号、反引号、`$`），
   本 demo 不走 shell；
5. `guard/sitecustomize.py` 不存在就拒绝执行（fail closed）；
6. 自己拼 argv，而不是把模型的字符串交给 shell：

```python
argv = (sys.executable, *flags, str(script), *extra)   # 解释器固定，不接受模型指定
cwd  = root
env  = { 去掉残留的 PRIVILEGE_*；
         PYTHONPATH = guard_dir + 原有 PYTHONPATH（guard 在前）；
         PRIVILEGE_MODE=folder；PRIVILEGE_ROOT=<根目录>；
         PYTHONIOENCODING=utf-8；PYTHONUTF8=1 }
```

对应关系：

| 模型传入 | 结果 | 原因 |
| --- | --- | --- |
| `python` + `["scripts/a.py"]` | 允许 | 脚本在根目录内 |
| `python` + `["C:\\Windows\\x.py"]` | 拒绝 | 脚本越界 |
| `cmd` + `["/c", "dir"]` | 拒绝 | 不是白名单解释器 |
| `python` + `["-c", "print(1)"]` | 拒绝 | 内联代码没有可审计的脚本 |
| `python` + `["-S", "scripts/a.py"]` | 拒绝 | 会跳过审计钩子 |
| `python` + `[]` | 参数错误 | 必须给脚本 |
| `python` + `["scripts/a.txt"]` | 参数错误 | 不是 `.py` |

表格里没有单独列「脚本参数带管道符号」：管道符号只检查「程序 + 解释器开关」这一小段，
脚本参数里的 `|`（例如正则表达式 `a|b`）是普通字符，会原样传给脚本；真正要防的越界
由 5.6 的钩子兜底。

### 5.6 第四层：子进程里的审计钩子（PEP 578）

命令进入子进程之后，Python 仍然会经过一个固定的钩子点：`sys.addaudithook`。
`guard/sitecustomize.py` 利用这一点，把边界延伸到「脚本内部」：

```text
# 父进程注入：PYTHONPATH=guard/、PRIVILEGE_MODE=folder、PRIVILEGE_ROOT=<根目录>
# 子进程启动时 Python 自动 import sitecustomize，它做三件事：

1. 读环境变量，确认是 folder 模式；
2. 记下允许读取的运行时目录（解释器、标准库、站点包、Scripts）；
3. sys.addaudithook(safe_hook)   # 之后每一次文件操作都会经过这里
```

为什么是 `sitecustomize`：它在 `site` 初始化阶段自动 import，早于脚本第一行；
`PYTHONPATH` 里的目录排在站点包之前，所以 guard 目录放在最前面就能保证加载的是我们的版本。
审计钩子一旦 `addaudithook` 就**无法移除**（没有对应 API），脚本自己也不能「卸掉」它。

钩子收到的路径是脚本传入的原始路径（可能是相对路径），所以判定前先 `abspath`，
再用和父进程相同的 `realpath + normcase` 规则：

```python
def guard(path, action, *, writing):
    absolute = _real(path)                       # abspath + realpath + normcase
    if _under(absolute, root):                   # 根目录内：放行
        return
    if not writing and any(_under(absolute, d) for d in runtime_dirs):
        return                                   # 读运行时：import 的硬需求
    deny(action, path)                           # 其余一律 PermissionError
```

读 / 写怎么区分（`open` 事件同时覆盖内置 `open()` 和 `os.open()`）：

```python
writing = (
    isinstance(mode, str) and any(ch in mode for ch in "wax+")   # open(..., "w")
) or (
    mode is None and isinstance(flags, int) and flags & WRITE_FLAGS  # os.open(..., O_WRONLY…)
)
```

拦截的事件与规则：

| 审计事件 | 规则 | 拒绝时的报错 |
| --- | --- | --- |
| `open` / `os.open` | 写：必须根目录内；读：根目录内或运行时 | `[folder权限] 已拒绝写入：…` |
| `os.rename` / `os.replace` | 源和目标都按「写」检查 | 同上 |
| `os.remove` / `os.rmdir` / `os.mkdir` / `os.chmod` / `os.utime` / `os.symlink` … | 目标必须根目录内 | 同上 |
| `os.listdir` / `os.scandir` | 目标必须根目录内或运行时 | `已拒绝列目录` |
| `os.chdir` | 目标必须根目录内 | `已拒绝切换目录` |
| `os.system` / `os.exec` / `os.spawn` / `os.startfile` / `subprocess.Popen` | 一律拒绝 | `已拒绝启动新进程` |
| `import ctypes` / `_ctypes` / `cffi` | 一律拒绝 | `已拒绝加载原生扩展` |

**为什么读也要限制、又必须给运行时开例外**：`import json` 要读标准库，`import agents` 要读
站点包，解释器启动还要读 DLL——这些都在根目录外。如果连读都锁死，脚本连 import 都做不了。
所以例外只放「读 Python 运行时」；写运行时仍然拒绝，`__pycache__` 写失败时 CPython 会
静默忽略，不影响脚本运行。

**为什么拦 `ctypes`**：`ctypes` 可以直接调 `CreateFileW` / `open(2)` 等系统 API，
那些调用不经过 Python 审计事件，等于绕过所有检查。同理，允许脚本再起一个原生进程
（`subprocess` / `os.system`）也会让钩子失效，所以这两类出口直接封死。

### 5.7 一次越界写入的完整旅程

场景 A：模型直接调用 `write_file("D:\\code\\ai\\agent_demo\\outside_demo.txt", "hello")`

1. 进入 `tools.write_file` 后，第一件正事就是 `policy.check(path, "write_file")`；
2. `resolve()` 得到绝对路径，`_real_key()` 解析后不在根目录内；
3. `check()` 记一条 `deny` 审计、调用 `deny_sink` 打印 `[权限] 拒绝 write_file：…`、
   抛 `PermissionDenied`；
4. 工具捕获后返回 `{"ok": false, "denied": true, "error": "folder 权限拒绝 …", "hint": "…"}`；
5. 这一步**没有发生任何 `open`**，外面的文件不存在；模型拿到结构化原因，要么改写到根目录内，
   要么提示用户输入 `/privilege all`。

场景 B：模型把越界写进脚本，再 `run_command("python", ["scripts/escape.py"])`

1. `build_command` 校验脚本在根目录内、是 `.py`，注入 `PYTHONPATH=guard/`；
2. 子进程启动，`sitecustomize` 装上审计钩子；
3. 脚本执行 `open(r"D:\...\outside_demo.txt", "w")`，触发 `open` 审计事件；
4. 钩子解析真实路径，发现不在根目录 → 抛 `PermissionError`；
5. 脚本非 0 退出，`run_command` 返回 `exit_code != 0` 和 stderr；外面的文件同样不存在。

实测输出（场景 A）：

```text
[权限] 拒绝 write_file：D:\code\ai\agent_demo\outside_demo.txt
[权限] 原因：只允许在 D:\code\ai\agent_demo\privilege_demo 内操作
  1. 模型 → write_file({"path": "D:\\code\\ai\\agent_demo\\outside_demo.txt", ...})
  2. 工具 → {"ok": false, "denied": true, "mode": "folder", ...}
```

场景 B 的 stderr：

```text
PermissionError: [folder权限] 已拒绝写入：D:\code\ai\agent_demo\outside_demo.txt
（路径不在根目录内）；本次只允许在 D:\code\ai\agent_demo\privilege_demo 内操作
```

### 5.8 绕过尝试 → 哪一层拦住

| 尝试 | 被谁拦住 | 对应测试 |
| --- | --- | --- |
| `..\outer.txt` / `sub\..\..\outer` | `resolve` 折叠 + `check` | `test_outside_paths_denied` |
| 绝对路径 `D:\...\outer.txt` | `check` | 同上 |
| `"..\outer.txt"`（带引号） | `_strip_quotes` | `test_relative_paths_use_root_not_process_cwd` |
| `~\secret.txt` | `expanduser` + `check` | `test_outside_paths_denied` |
| 兄弟目录 `<root>-evil\x` | `_under` 按分隔符判定 | 同上 |
| `D:foo.txt` / `\\?\C:\...` | `_windows_precheck` | `test_windows_drive_relative_rejected` |
| `..\x. `（结尾空格/点） | `_strip_windows_tail` | `test_windows_trailing_dots_and_spaces_denied` |
| 根目录内 junction 指向外面 | `realpath` | `test_symlink_or_junction_escape_denied` |
| 工具写/读根目录外 | `policy.check` | `test_tool_write_outside_denied` / `test_tool_read_outside_denied` |
| 删除根目录本身 | `delete_path` 显式检查 | `test_tool_cannot_delete_root` |
| 递归删除穿过 junction | `_find_link` | `test_recursive_delete_refuses_links` |
| `cmd /c dir`、`node x.js` | 解释器白名单 | `test_command_rejects_non_python` |
| `python -c/-m/-S/-E/-I/-P/-` | `UNSAFE_PYTHON_FLAGS` | `test_command_rejects_flags_that_disable_guard` |
| 根目录外 / 不存在的脚本 | `check` + `is_file` | `test_command_rejects_outside_or_missing_script` |
| 脚本里写根目录外 | 审计钩子 `open` | `test_guard_blocks_write_outside` |
| 脚本里读根目录外 | 审计钩子 `open` | `test_guard_blocks_read_outside` |
| 脚本里起子进程 | 审计钩子 `subprocess.Popen` | `test_guard_blocks_spawning_process` |
| 脚本里 `import ctypes` | 审计钩子 `import` | `test_guard_blocks_ctypes` |
| 正常 import 标准库 | 运行时读例外 | `test_guard_keeps_stdlib_imports_working` |
| 切到 all 后同一路径 | 策略不再限制 | `test_all_mode_command_is_not_guarded` |

### 5.9 失败模式与可观测性

* **钩子缺失 = 拒绝执行**：`build_command` 在启动前检查 `guard/sitecustomize.py` 是否存在；
  不存在就报「folder 权限缺少 guard/sitecustomize.py，无法保证脚本不越界，拒绝执行」。
  宁可不让跑，也不静默放行。
* **审计日志**：切换、拒绝、命令执行都追加到 `workspace/privilege.log`；
  拒绝同时实时打印到终端（`deny_sink`），并在内存里保留最近 200 条，
  `get_privilege` / `/status` 会展示其中最近的拒绝记录。
* **拒绝是一等公民**：`PermissionDenied` 带 `action / target / reason / mode / root`，
  工具把它翻译成结构化结果，测试可以精确断言「拒绝了谁、为什么、有没有落盘」。
* **模式切换**：`policy` 是同一个对象，工具闭包引用它，下一轮 `build_agent()` 重新读
  `describe()`，权限立即生效；切换只发生在两轮之间，不会打断正在执行的一轮。

## 六、为什么不用现成的沙箱

真正要「命令也只能在文件夹内生效」，正确做法是操作系统级沙箱：Windows AppContainer /
受限令牌、Linux landlock / seccomp、macOS seatbelt。这个 demo 选择用 Python 自带的
审计钩子（PEP 578），原因是：

* 跨平台、零依赖、不需要管理员权限，`guard/sitecustomize.py` 一百多行就能从头读到尾；
* 能真实地拦住「脚本内部」的越界，而不是只拦住命令行参数；
* 代价是只约束 Python 子进程的 Python 层操作——所以 folder 模式干脆只允许 Python 脚本。

它**不是**安全边界，是演示权限模型的教学实现。见最后一节。

## 七、运行

```powershell
cd privilege_demo

# 交互式：先选 1/2，再对话；随时 /privilege 切换
uv run python main.py

# 直接指定权限（跳过菜单）
uv run python main.py --mode folder
uv run python main.py --mode all

# 一次跑完
uv run python main.py --mode folder "看看根目录，建 workspace/demo/hello.py 并运行"
uv run python main.py --mode all "把 hello 写到 D:\tmp\hello.txt"

# 换一个「当前文件夹」
uv run python main.py --root D:\work\project --mode folder

# 离线测试
uv run python test_units.py
```

`folder` 模式想验证边界，最直接的两句话：

```text
把 hello 写到 D:\tmp\hello.txt          # 被拒绝，模型会解释并建议 /privilege all
用 python 运行 C:\Windows\notepad.exe   # 被拒绝（不是根目录内的 .py）
```

## 八、文件与产物

| 路径 | 作用 |
| --- | --- |
| `main.py` | 权限菜单、agent loop、工具时间线、终端命令 |
| `permissions.py` | 模式、路径判定、命令策略、审计（不依赖 SDK） |
| `tools.py` | 7 个工具，全部先过策略 |
| `guard/sitecustomize.py` | 子进程审计钩子（folder 模式由 PYTHONPATH 注入） |
| `config.py` | `OPENAI_*` 环境变量 → 兼容网关模型 |
| `test_units.py` | 33 组离线测试 |
| `workspace/privilege.log` | 审计日志：切换 / 拒绝 / 命令执行 |
| `workspace/session.db` | `SQLiteSession` 对话历史（按进程隔离） |

审计日志长这样：

```text
2026-12-02 18:32:26 [start] mode=folder | root=D:\code\ai\agent_demo\privilege_demo
2026-12-02 18:32:26 [deny] write_file D:\code\ai\agent_demo\outside_demo.txt | 只允许在 ... 内操作
2026-12-02 18:32:26 [switch] folder -> all | 用户切换
2026-12-02 18:32:31 [run] D:\...\python.exe workspace/demo/hello.py | exit=0
```

## 九、离线测试（33 组，不调用模型）

```powershell
uv run python test_units.py
```

覆盖：

* 模式解析（`1/2`、中文别名、大小写、非法值）；
* 相对路径以根目录为基准、引号剥离、`..` / 绝对路径 / `~` / sibling 前缀 / 结尾点空格 /
  驱动器相对路径 / 设备路径；
* junction（Windows 用 `mklink /J`）指向根目录外时，`is_within` 与读工具都拒绝；
* 递归删除遇到子树里的 junction/符号链接时拒绝，且一个文件都不删；
* 工具读写删、越界拒绝不落盘、拒绝进审计、`get_privilege` 报告、切到 all 后同一路径可写；
* 命令白名单：非 Python 程序、`-c/-m/-S/-E/-I/-P/-`、根目录外脚本、缺脚本、非 `.py`；
* **真跑子进程**：脚本内写/读根目录外失败、拉子进程失败、`import ctypes` 被拒、
  标准库 import 正常；all 模式下同一个脚本成功且 `guarded=false`；
* `/privilege`（含无参、非法值、大小写、管道输入的 BOM）、`/status`、`/reset`、`/exit`；
* 启动菜单（回车默认 folder、非法输入重问、`2` → all）、`--mode/--root` 参数解析、审计日志落盘。

## 十、已知取舍与限制

* **不是安全边界**：`guard` 防的是 Python 层的 `open/os.*/subprocess/ctypes`。如果换成
  原生程序、或用 `mmap` 之外的系统调用、或解释器本身被动过手脚，它就管不住。要真隔离请上
  OS 沙箱（AppContainer / landlock / seatbelt），并把「允许运行什么」也收窄。
* **钩子依赖 `sitecustomize` + `PYTHONPATH`**：`-S/-E/-I/-P` 会让它失效，所以命令策略
  直接拒绝；folder 模式也总是用当前 `sys.executable`，不接受自定义解释器路径。
* **folder 模式读也受限**：除了 Python 运行时目录，根目录外一律不给读。这比「只限制写」
  更严格，也更符合「只能在这个文件夹生效」的直觉；代价是脚本不能读取系统配置文件。
* **不存在的路径只能看父级**：`realpath` 对不存在的路径只解析已存在的部分；如果先创建一个
  指向外面的 junction 再写，写入时 realpath 已经能解析出来（测试覆盖）。真正防住 TOCTOU
  需要句柄级校验，超出 demo 范围。
* **相对路径以根目录为基准**：不是进程 cwd；否则 agent 换个工作目录就能改变语义。
* **切换只在两轮之间**：终端输入与 agent 执行是串行的，无法在工具执行中途改变权限。
* **超时只杀直接子进程**：folder 模式下本来就不允许再拉进程；all 模式下孙进程不会被回收。
* **all 模式没有额外限制**：只有操作系统权限。提示词里仍要求不主动碰系统目录/密钥文件，
  但那是「建议」，不是「强制」——这正是两种权限的差别。
* **会话历史按进程隔离**：重启后重新选权限，旧历史不复用（避免模型以为权限还是上一轮的）。
* **审计日志只追加、不轮转**：`workspace/privilege.log` 会一直变长，demo 没做清理。
