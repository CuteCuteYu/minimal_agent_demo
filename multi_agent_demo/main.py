"""三 agent 并发流水线示例（生产者 / 轮询监工 / 汇总）。

======================= 整体结构 =======================

    研究 A ──写文件──> workspace/research_a/*  ─┐
                                               ├─> 监工每秒轮询文件变化
    研究 B ──写文件──> workspace/research_b/*  ─┘        │
                                                       ├─ 有变化 → 读新增/改写 → 增量总结 → workspace/summary/
                                    结束信号（asyncio.Queue）┤
                                                       └─ 两个信号都收到 → 汇总 summary/ → 总体结果

三个角色分工：

* 研究 A / 研究 B：两个独立的 LLM agent，用 asyncio.gather 同时启动，
  各自只能写自己方向的文件夹，互不干扰；
* 监工（第三个 agent）：不自己计时的“死循环”，由一个 Python 协程每秒轮询文件变化，
  发现变化后才调用 LLM 做增量总结；收到两边的结束信号后，再读回自己文件夹里的全部笔记，
  输出总体结果。

======================= 四条硬性语义 =======================

1. **结束信号只是运行时事件**：走 asyncio.Queue 直接投递给监工，不落任何文件。
   研究文件夹里只有研究成果，没有 _DONE 之类的标记文件。
2. **研究是否结束只看信号**：不看文件数量、不看份数、也不看 Runner.run 是否返回。
   没发信号就判失败（退出码 2），绝不假装成功。
3. **信号发出后不接受写入**：写入会被拒绝并记录了违规，本轮判定失败，
   由调用方整体重开一轮——不会出现“信号之后写的内容静默消失”。
4. **单文件 1 MB 上限**：读超限时截断并给出 offset 续读；写之前若目标文件已超限，
   改用 xxx_part2.md 新文件；同一时间只允许一个进程使用 workspace（文件锁）。

======================= 文件布局 =======================

    workspace/
    ├─ research_a/   研究员 A 专属目录
    ├─ research_b/   研究员 B 专属目录
    └─ summary/      监工专属目录（批次笔记 + overall_report.md）

运行：uv run python main.py
"""

from __future__ import annotations

import asyncio  # 并发调度：gather 同时跑两个研究 agent，create_task 跑轮询协程
import contextlib  # 单实例锁用 contextmanager；释放锁时用 suppress 吞掉无关异常
import hashlib  # 文件内容摘要，用于判断“同一份文件是否被改写”
import os  # 判断平台（os.name）、取进程号写进锁文件
import shutil  # 每轮开始时整体删除 workspace
import sys  # 重设标准输出编码，避免 Windows 控制台 GBK 报错
import time  # 计时：T0 起点 + stamp() 时间戳；也用于锁文件里的启动时间
from dataclasses import dataclass, field  # 三个数据类：信号、文件变化、运行统计
from pathlib import Path  # 所有路径都用 Path，避免手工拼字符串
from typing import Any  # 模型对象类型标注用 Any，避免依赖 SDK 内部类型

from agents import Agent, Runner, function_tool  # OpenAI Agents SDK 的三个核心入口

from config import OpenAIConfig, build_model  # 本项目的配置加载 + 兼容网关模型构造

# ============================================================
# 一、路径与常量
# ============================================================

# 项目根目录：用 __file__ 反推，保证从任何工作目录启动都能定位到同一份 workspace
PROJECT_ROOT = Path(__file__).resolve().parent

# 三方共用的工作区根目录，每轮开始时会被整体删除重建
WORKSPACE = PROJECT_ROOT / "workspace"

# 单实例锁文件：必须放在 workspace 之外，否则 reset_workspace 删除目录时
# 会连带删掉被本进程锁住的文件（Windows 上会直接失败）
LOCK_FILE = PROJECT_ROOT / ".run.lock"

# 两个研究方向各自的专属文件夹：键 "a"/"b" 是内部标识，同时出现在日志与文件路径里
RESEARCH_DIRS = {"a": WORKSPACE / "research_a", "b": WORKSPACE / "research_b"}

# 第三个 agent（监工）的专属文件夹：它只往这里写，不碰研究员的目录
SUMMARY_DIR = WORKSPACE / "summary"

# 轮询周期：需求要求“每一秒钟触发”，这里是唯一的时间来源
POLL_INTERVAL = 1.0

# 单次 agent 运行超时：网关卡住时不会让整条流水线永久挂起。
# 超时后会抛 RuntimeError，被上层当作失败处理（而不是静默继续）。
AGENT_TIMEOUT = 180.0

# 单文件大小上限（1 MB）：读工具、写工具、指纹计算三处共用同一个值，避免三处口径不一致
MAX_FILE_BYTES = 1_000_000

# 一轮失败后最多跑几轮（含首次）：整轮重开的成本很高，所以只给一次机会
MAX_ROUNDS = 2

# 两个研究方向的固定标识，用元组保证顺序稳定（日志与遍历都依赖这个顺序）
SIDES = ("a", "b")

# 快照类型别名：{方向: {文件名: (大小, mtime_ns, 内容摘要)}}
# 单独起别名，是因为这个嵌套字典在 snapshot/diff/removed_files/counts 里反复出现
Shot = dict[str, dict[str, tuple[int, int, str]]]

# 两个方向的研究主题：会写进各自的 instructions 里
TOPICS = {
    "a": "uv（Astral 出品的 Python 包与项目管理器）",
    "b": "OpenAI Agents SDK（轻量多 agent 编排框架）",
}

# 建议产出的文件（只是建议，agent 可以多写、可以改写）：
# 结构是 (文件名, 该写什么)，会拼进研究员 instructions 的第 2 步
PLAN = {
    "a": [
        ("01_overview.md", "它是什么、由谁开发"),
        ("02_highlights.md", "3 条以上关键能力"),
        ("03_usage.md", "常用命令与配置文件"),
    ],
    "b": [
        ("01_overview.md", "它是什么、解决什么问题"),
        ("02_concepts.md", "核心概念"),
        ("03_usage.md", "最小用法"),
    ],
}

# 演示用的本地“知识库”，避免依赖真实检索服务。
# 用 dict 而不是查模型，是为了让“事实”可复现：同样的输入永远得到同样的要点，
# 也避免模型自由发挥导致每轮结果差异过大。
FACTS: dict[str, list[str]] = {
    "uv": [
        "uv 是用 Rust 写的 Python 包与项目管理器，由 Astral 开发。",
        "它比 pip 快一个数量级，并能统一管理虚拟环境、依赖锁定与 Python 版本。",
        "uv 提供 uv init / add / sync / run / lock 等命令，配置文件为 pyproject.toml 与 uv.lock。",
    ],
    "openai agents sdk": [
        "OpenAI Agents SDK 是轻量的多 agent 编排框架，核心概念是 Agent、Tool、Handoff、Guardrail。",
        "Agent.as_tool() 可以把一个 agent 包装成另一个 agent 可调用的工具，形成层级协作。",
        "Runner.run / run_streamed 负责执行循环，支持流式事件观察每一步工具调用。",
    ],
}

# 全局计时起点：所有日志前缀 [t=xx.xs] 都相对它计算
T0 = time.perf_counter()

# 已发出结束信号的方向（"a"/"b"）。
# 注意：这是进程内状态，用来做快速判断；真正的信号本身走 asyncio.Queue。
SIGNALED: set[str] = set()

# 结束信号之后仍试图写文件的次数：{方向: 次数}。
# 它让“拒写”不再只是返回一句错误，而是能被调用方看见并触发整轮重开。
VIOLATIONS: dict[str, int] = {}


def stamp() -> str:
    """返回形如 [t=  3.2s] 的时间前缀，让并发三方的日志能按时间对齐。"""
    return f"[t={time.perf_counter() - T0:5.1f}s]"


# ============================================================
# 二、数据类
# ============================================================


@dataclass(frozen=True)
class DoneSignal:
    """结束信号：纯运行时对象，不落盘。

    frozen=True 是为了防止信号在投递途中被意外修改——一旦信号内容可变，
    监工看到的内容与研究员发出的内容可能不一致，排查问题时非常麻烦。
    """

    side: str  # 哪个方向结束（"a"/"b"）
    summary: str  # 一句话说明本方向产出了什么，给监工做参考
    at: float  # 发出时刻（相对 T0 的秒数），便于日志对齐


@dataclass(frozen=True)
class Change:
    """一次文件变化（新增或改写）。

    token 里带内容指纹：同一份文件被改写后 token 会变，
    这样“已总结集合”才能分辨出“同一路径的新版本”，不会因为文件名没变就跳过。
    """

    side: str  # 方向
    name: str  # 文件名
    size: int  # 文件大小（字节）
    mtime_ns: int  # 修改时间（纳秒）
    digest: str  # 内容摘要（小文件才有，大文件为空串）
    kind: str  # "新增" / "改写"

    @property
    def token(self) -> str:
        """去重指纹：路径 + 大小 + mtime + 内容摘要，四者任一变化都算新版本。"""
        return f"{self.side}/{self.name}#{self.size}:{self.mtime_ns}:{self.digest}"


@dataclass
class Stats:
    """监工这一轮的处理统计，由消费者协程维护、主流程读取。"""

    summarized: set[str] = field(default_factory=set)  # 已成功总结的 Change.token
    batches: int = 0  # 已处理的批次数（同时用于 batch_XX.md 的编号）


# ============================================================
# 三、单实例锁
# ============================================================


@contextlib.contextmanager
def single_instance(lock_path: Path = LOCK_FILE):
    """同一时间只允许一个流水线进程，避免两个进程共用 workspace 互相覆盖。

    用操作系统的字节范围锁（Windows 的 msvcrt.locking / POSIX 的 flock），
    而不是“锁文件存在即占用”的土办法：进程崩溃时锁由内核自动释放，
    不会留下需要人工删除的死锁文件。

    用法：
        with single_instance():
            asyncio.run(run())
    """
    # 先确保文件存在：后面用 r+b 打开，文件不存在会直接抛 FileNotFoundError
    lock_path.touch(exist_ok=True)

    # r+b 而不是 a+b：a 模式写入永远追加到末尾，没法原地写 pid 信息
    handle = open(lock_path, "r+b")
    try:
        try:
            if os.name == "nt":
                import msvcrt

                # 字节范围锁从当前文件指针开始，所以必须先 seek(0)；
                # LK_NBLCK = 非阻塞加锁，被占用时立刻抛 OSError 而不是等待
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                # LOCK_NB = 非阻塞；被占用时同样立刻失败
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            # 拿不到锁说明已有实例在跑。这里抛 SystemExit 而不是普通异常：
            # 它代表“程序主动拒绝启动”，不该被上层的 except Exception 吞掉后继续跑。
            raise SystemExit(
                f"已有另一个流水线实例在运行（{lock_path.name} 被占用），本进程退出，避免 workspace 被覆盖。"
            ) from None

        # 拿到锁之后再写 pid 与启动时间，方便事后确认“当时是谁占着”
        handle.seek(0)
        handle.truncate()
        handle.write(f"pid={os.getpid()} start={time.strftime('%Y-%m-%d %H:%M:%S')}\n".encode())
        handle.flush()

        yield  # 把控制权交给 with 块里的业务代码

    finally:
        # 无论正常结束、异常、还是 Ctrl+C，都要解锁并关闭句柄。
        # suppress(OSError)：解锁本身失败（比如句柄已被系统回收）不该掩盖真正的业务异常。
        with contextlib.suppress(OSError):
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


# ============================================================
# 四、通用工具
# ============================================================


async def run_agent(agent: Agent, prompt: str, max_turns: int, timeout: float = AGENT_TIMEOUT):
    """给单次 agent 运行加超时：网关卡住时不会让整条流水线永久等待。

    Runner.run 本身没有超时参数，一旦网关不返回，整个 await 会一直挂着，
    外层队列、轮询协程全都卡死。用 asyncio.wait_for 包一层，
    超时后取消该协程并抛出可识别的错误。
    """
    try:
        return await asyncio.wait_for(
            Runner.run(agent, prompt, max_turns=max_turns), timeout=timeout
        )
    except asyncio.TimeoutError as exc:
        # 转成 RuntimeError 并带上 agent 名字，方便从上层日志里一眼看出是谁超时
        raise RuntimeError(f"agent「{agent.name}」超时（>{timeout:.0f}s）") from exc


def _fingerprint(path: Path) -> tuple[int, int, str]:
    """文件指纹：大小 + mtime + 内容摘要。

    只比大小和 mtime 会漏掉“同长度、同时间片内改写”的情况（Windows 的时间精度
    让两次写入可能拿到完全相同的 mtime），所以小文件再算一个 blake2b 8 字节摘要。

    大文件（> 1 MB）不算摘要：每秒把所有大文件整份读一遍，IO 成本会失控，
    这种情况下退回“只看大小和时间”，并在 README 里写明这是已知取舍。
    """
    stat = path.stat()
    digest = ""
    if stat.st_size <= MAX_FILE_BYTES:
        digest = hashlib.blake2b(path.read_bytes(), digest_size=8).hexdigest()
    return stat.st_size, stat.st_mtime_ns, digest


def resolve_write_target(folder: Path, filename: str) -> Path:
    """决定这次写入落到哪个文件。

    同一个文件被反复写入时可能越写越大：目标若已超过 1 MB，改用新文件
    （xxx_part2.md、xxx_part3.md …），保证不再往超大文件上追加内容，
    同时也让监工把它当成“新增文件”重新总结。

    返回的是实际要写的路径——可能与请求的文件名不同，调用方要把真实名字回给模型。
    """
    # Path(filename).name 取最后一段：既拿到纯文件名，也顺手挡掉 ../ 之类的路径穿越
    target = folder / Path(filename).name

    if target.exists() and target.stat().st_size > MAX_FILE_BYTES:
        stem, suffix = target.stem, target.suffix
        index = 2
        # 从 _part2 开始找第一个不存在的编号；用海象运算符把赋值和判断合成一行
        while (candidate := target.with_name(f"{stem}_part{index}{suffix}")).exists():
            index += 1
        return candidate

    return target


# ============================================================
# 五、研究侧：工具与 agent
# ============================================================


@function_tool
def look_facts(topic: str) -> str:
    """查询本地知识库中某个主题的事实要点。

    Args:
        topic: 主题名称，例如 "uv" 或 "openai agents sdk"。
    """
    key = topic.strip().lower()

    # 先精确匹配；模型给的主题通常会带修饰语（如“uv 这个工具”），
    # 精确匹配失败再退化成双向子串匹配，避免因为一个“的”字就查不到。
    facts = FACTS.get(key)
    if facts is None:
        for name, items in FACTS.items():
            if name in key or key in name:
                facts = items
                break

    if not facts:
        # 查不到就明确告诉模型“没有”，而不是返回空串让它自由发挥
        return f"知识库中没有关于 {topic!r} 的记录。"

    # 统一成 Markdown 列表，模型更容易照着抄成文件内容
    return "\n".join(f"- {item}" for item in facts)


def research_tools(side: str, signals: asyncio.Queue) -> list[Any]:
    """某个研究方向的工具集：写本方向文件夹 + 发结束信号。

    side 通过闭包绑定，所以两个研究 agent 各拿一套工具，
    即使模型写错参数也跨不到对方目录去。
    """
    folder = RESEARCH_DIRS[side]
    label = f"研究{side.upper()}"

    # 模型会在一轮里并行发起多个工具调用（例如同时写 3 个文件，或写文件后紧接着发信号）。
    # 同一把锁把写入与信号串行化，保证“信号一定发生在所有在途写入之后”；
    # 同时让每份文件之间隔开 1.1 秒，轮询才能逐个发现变化而不是一次抓到全部。
    lock = asyncio.Lock()

    async def write_file(filename: str, content: str) -> str:
        """把一份研究结果写入本方向的专属文件夹；同一文件可以多次写入覆盖。

        Args:
            filename: 文件名，例如 "01_overview.md"。
            content: 文件内容，Markdown 正文。
        """
        async with lock:  # 与 signal_done 共用一把锁，保证写入先于信号完成
            if side in SIGNALED:
                # 走到这里说明：信号已经发出，之后还有写入。
                # 这些内容监工永远看不到，所以不能静默忽略——
                # 记一次违规，让 round_problems() 判本轮失败，由调用方重开一轮。
                VIOLATIONS[side] = VIOLATIONS.get(side, 0) + 1
                print(f"  {stamp()} [{label}] ✗ 拒绝写入 {filename}：结束信号已发出（记为违规）")
                return (
                    "写入被拒绝：本方向已经发送过结束信号，之后的写入无法被监工看到。"
                    "本轮研究会被判定失败并整体重开，请不要在信号之后写文件。"
                )

            folder.mkdir(parents=True, exist_ok=True)

            # 目标文件若已超过 1 MB，这里会返回一个 _partN 的新路径
            target = resolve_write_target(folder, filename)
            if target.name != Path(filename).name:
                print(f"  {stamp()} [{label}] 目标文件已超过 1 MB，改写新文件 {target.name}")

            # 先看是否已存在，只影响日志措辞（“写入” vs “更新”）
            existed = target.exists()
            target.write_text(content.strip() + "\n", encoding="utf-8")
            print(f"  {stamp()} [{label}] {'更新' if existed else '写入'} {target.name}")

            # 模拟单份研究的写作耗时：文件已经落盘，但工具还没返回，
            # 这样轮询能在两次写入之间看到“文件数只多了一个”的中间状态。
            await asyncio.sleep(1.1)

        # 注意：return 放在锁外，但 target/existed 是闭包变量，值仍然有效
        return f"已{'更新' if existed else '写入'} research_{side}/{target.name}"

    async def signal_done(summary: str) -> str:
        """本方向研究全部结束后调用，向监工 agent 发送结束信号。

        结束信号是运行时事件（投递到监工的队列），不产生任何文件。

        Args:
            summary: 一句话说明本方向产出了什么。
        """
        async with lock:  # 等所有在途写入完成后再发信号
            # put_nowait：队列无界，不会阻塞；用同步版本避免“已置位 SIGNALED 但信号没进队列”
            # 的中间态——那样主流程会以为结束了，而监工永远收不到信号。
            signals.put_nowait(
                DoneSignal(side=side, summary=summary.strip(), at=time.perf_counter() - T0)
            )
            SIGNALED.add(side)
            print(f"  {stamp()} [{label}] → 结束信号已投递给监工：{summary.strip()[:44]}")
        return "结束信号已发送给监工 agent"

    # 工具名用 name_override 固定成英文：模型对英文工具名更稳定，
    # 而内部函数名保持中文语义无妨（外部看不到）。
    return [
        look_facts,
        function_tool(write_file, name_override="write_research_file"),
        function_tool(signal_done, name_override="signal_research_done"),
    ]


def build_researcher(side: str, model: Any, signals: asyncio.Queue) -> Agent:
    """构造某个方向的研究员 agent。

    instructions 是本项目最关键的“协议约定”，它必须让模型明白三件事：
    1. 只能写自己目录（工具已经限定，不靠模型自觉）；
    2. 写文件 ≠ 结束，结束只能由信号表示；
    3. 信号之后不许再写（写了会被拒绝并导致整轮重开）。
    """
    # 把 PLAN 里“文件名 + 要写什么”渲染成缩进列表，直接嵌进 instructions
    files = "\n".join(f"  - {name}：写{desc}" for name, desc in PLAN[side])

    return Agent(
        name=f"研究员{side.upper()}",
        model=model,
        instructions=(
            f"你是研究方向 {side.upper()} 的研究员，主题是 {TOPICS[side]}。\n"
            "流程：\n"
            "1. 调用 look_facts 查询主题事实；\n"
            "2. 用 write_research_file 把结果写成若干份文件，只写工具给出的事实，不要编造。"
            "份数不限，建议按下面的拆分来写；同一份文件可以先写、后面再改写补充：\n"
            f"{files}\n"
            "3. 认为本方向调研完成时，必须调用 signal_research_done 发送结束信号。\n"
            "注意：写文件不等于结束，只有发出了结束信号，本方向才算结束；"
            "信号发出后不能再写文件（会被拒绝并导致本轮重开）。不要用回复代替信号。\n"
            "写完后只回复一句“本方向完成”。"
        ),
        tools=research_tools(side, signals),
    )


# ============================================================
# 六、监工侧：工具与 agent
# ============================================================


def _read_research_file(side: str, filename: str, offset: int = 0) -> str:
    """读取某个研究方向上的一份文件内容，单次最多 1 MB。

    文件超过 1 MB 时返回前 1 MB 并提示后续 offset，不会整份塞进上下文。

    Args:
        side: 研究方向，"a" 或 "b"。
        filename: 文件名，例如 "01_overview.md"。
        offset: 起始字节偏移，默认 0；超大文件用它分段读取。
    """
    # 方向名做一次规整：模型可能传 "A" 或 " a "
    folder = RESEARCH_DIRS.get(side.strip().lower())
    if folder is None:
        return f"读取失败：未知研究方向 {side!r}，只能是 a 或 b。"

    path = folder / Path(filename).name
    if not path.exists():
        return f"读取失败：文件不存在 research_{side.strip().lower()}/{path.name}"

    size = path.stat().st_size

    # offset 的两类非法输入要分别报清楚，否则模型会盲目重试
    if offset < 0:
        return f"读取失败：offset 不能为负数（当前 {offset}）。"
    if offset and offset >= size:
        # 注意 `offset and ...`：offset=0 时即使文件为空也允许读（返回空串）
        return f"读取失败：offset {offset} 超出文件大小 {size} 字节。"

    # 用二进制方式按字节定位读取：文本模式的 seek 只接受“字符偏移”，
    # 遇到中文（UTF-8 多字节）会算错位置，分页必然错乱。
    with path.open("rb") as handle:
        handle.seek(offset)
        chunk = handle.read(MAX_FILE_BYTES)

    # 按字节截断可能切在多字节字符中间，errors="replace" 保证解码不抛异常
    text = chunk.decode("utf-8", errors="replace")
    end = offset + len(chunk)
    if end < size:
        # 明确告诉模型“还有多少、下一步怎么读”，它才会继续取而不是当读完了
        text += (
            f"\n\n[内容已截断：文件共 {size} 字节，本次返回 {offset}-{end} 字节，"
            f"超过单次 1 MB 上限。继续读取请用 offset={end}]"
        )
    return text


# 先写成普通函数再包成工具：普通函数便于单元测试直接调用（不需要构造 ToolContext）
read_research_file = function_tool(_read_research_file, name_override="read_research_file")


@function_tool
def write_summary_note(filename: str, content: str) -> str:
    """把提炼结果写入监工自己的专属文件夹 summary/。

    Args:
        filename: 文件名，例如 "batch_01.md"。
        content: 笔记正文。
    """
    SUMMARY_DIR.mkdir(parents=True, exist_ok=True)
    # 同样用 .name 只取文件名，防止模型写出 summary/../../xxx 这种路径
    target = SUMMARY_DIR / Path(filename).name
    target.write_text(content.strip() + "\n", encoding="utf-8")
    print(f"  {stamp()} [监工] 写入 summary/{target.name}")
    return f"已写入 summary/{target.name}"


@function_tool
def list_summary_notes() -> str:
    """列出监工专属文件夹中的所有笔记文件名。"""
    if not SUMMARY_DIR.exists():
        return "（空文件夹）"
    # 排序是为了让每次列出的顺序一致，模型不至于因为顺序变化重复读取
    names = sorted(p.name for p in SUMMARY_DIR.glob("*.md"))
    return "\n".join(names) if names else "（空文件夹）"


@function_tool
def read_all_summary_notes() -> str:
    """读取监工专属文件夹中所有笔记的完整内容。"""
    if not SUMMARY_DIR.exists():
        return "（空文件夹）"
    # 每份笔记加一级标题再拼接，模型才能分清“这段话来自哪个文件”
    blocks = [
        f"## {p.name}\n{p.read_text(encoding='utf-8').strip()}"
        for p in sorted(SUMMARY_DIR.glob("*.md"))
    ]
    return "\n\n".join(blocks) if blocks else "（空文件夹）"


def build_supervisor(model: Any) -> Agent:
    """构造监工 agent：它有两种工作模式，都写在 instructions 里。

    模式一（增量）：收到“新增/更新文件”清单 → 逐个读取 → 写一份 batch_XX.md；
    模式二（收尾）：收到“全部结束”通知 → 读回自己文件夹的全部笔记 → 写总体结果。

    两种模式共用同一个 agent 实例，靠调用方传入的 prompt 切换——
    这样监工对“自己写过哪些笔记”有连贯的认知，不必为两种模式各维护一个 agent。
    """
    return Agent(
        name="监工",
        model=model,
        instructions=(
            "你是监工 agent，负责把两个方向的研究产出增量提炼进自己的专属文件夹。\n"
            "收到“新增/更新文件”清单时：逐个调用 read_research_file 读取，"
            "然后用 write_summary_note 写一份笔记，每份文件 1 句话，只写文件里有的内容；"
            "若工具返回“内容已截断”，就读到哪写到哪，并在笔记里注明该文件不完整。\n"
            "收到“全部结束”通知时：先 list_summary_notes 看清单，再 read_all_summary_notes "
            "读全部笔记，然后写一份不超过 300 字的总体结果，用 write_summary_note 存成 "
            "overall_report.md，最后把这份总体结果原样作为最终答案输出。"
        ),
        # 工具顺序不影响能力，但列在前面的更容易被模型优先想到
        tools=[read_research_file, write_summary_note, list_summary_notes, read_all_summary_notes],
    )


# ============================================================
# 七、轮询与消费（监工的“死循环”）
# ============================================================


def snapshot() -> Shot:
    """每个方向的文件指纹：{文件名: (大小, mtime_ns, 摘要)}。

    统计所有普通文件，不限扩展名——研究 agent 若写了 .txt 或没有扩展名的文件，
    只统计 *.md 会让这些内容永远进不了总结。
    跳过隐藏文件（. 开头），避免把编辑器/系统产生的临时文件当成研究成果。
    """
    result: Shot = {}
    for side in SIDES:
        folder = RESEARCH_DIRS[side]
        if not folder.exists():
            result[side] = {}
            continue
        result[side] = {
            p.name: _fingerprint(p)
            for p in sorted(folder.iterdir())
            if p.is_file() and not p.name.startswith(".")
        }
    return result


def diff(prev: Shot, cur: Shot) -> list[Change]:
    """对比两次快照，返回新增与改写的文件（删除的文件另行处理）。"""
    changes: list[Change] = []
    for side in SIDES:
        before, after = prev.get(side, {}), cur.get(side, {})
        for name, fingerprint in after.items():
            size, mtime, digest = fingerprint
            if name not in before:
                changes.append(Change(side, name, size, mtime, digest, "新增"))
            elif before[name] != fingerprint:
                # 名字在、指纹变了 = 改写。只比名字会漏掉“同一文件被补充内容”
                changes.append(Change(side, name, size, mtime, digest, "改写"))
    return changes


def removed_files(prev: Shot, cur: Shot) -> list[str]:
    """返回被删除的文件（"方向/文件名"）。删除不进入总结，只打日志提示。"""
    return [
        f"{side}/{name}"
        for side in SIDES
        for name in prev.get(side, {})
        if name not in cur.get(side, {})
    ]


def counts(shot: Shot) -> dict[str, int]:
    """把快照压成 {方向: 文件数}，仅用于日志展示。"""
    return {side: len(shot.get(side, {})) for side in SIDES}


async def watch(signals: asyncio.Queue, changes: asyncio.Queue, baseline: Shot) -> None:
    """监工的死循环：每秒看一次文件变化，同时接收研究 agent 的结束信号。

    这个循环是确定性的 Python 代码，不交给 LLM 计时——让模型自己维持
    “每秒一次”必然漏拍，而它只该负责“发现变化之后怎么做”。

    baseline 由调用方在启动任何 agent 之前取好：
    如果本协程自己取首帧，任务调度延迟可能让最早写下的文件落进基线，
    之后 diff 永远看不到它，那份内容就再也进不了总结。

    终止条件：两个方向的信号都收到。收完信号后还要再看一眼文件变化
    （同一次循环里先收信号、后拍快照），保证信号之前写的内容不会漏。
    """
    seen = baseline
    received: set[str] = set()
    print(f"{stamp()} [监工] 开始每秒轮询，初始文件数 {counts(seen)}")

    while True:
        await asyncio.sleep(POLL_INTERVAL)

        # 1) 先收结束信号（研究是否结束的唯一依据）
        #    用 while + empty() 把这一拍内到达的信号全部排空，避免积压到下一拍
        while not signals.empty():
            sig: DoneSignal = signals.get_nowait()
            received.add(sig.side)
            print(f"{stamp()} [监工] ← 收到研究 {sig.side.upper()} 的结束信号：{sig.summary}")

        # 2) 再拍快照比指纹：新增/改写都会被 diff 发现
        current = snapshot()
        delta = diff(seen, current)
        gone = removed_files(seen, current)
        if delta:
            kinds = [c.kind for c in delta]
            print(
                f"{stamp()} [监工] 文件变化：总数 {counts(seen)} → {counts(current)}"
                f"（新增 {kinds.count('新增')}，改写 {kinds.count('改写')}）"
            )
            # 只投递“变化”，不在这里做总结：总结要 3~5 秒，会阻塞轮询漏掉新变化
            changes.put_nowait(delta)
        if gone:
            print(f"{stamp()} [监工] 注意：{len(gone)} 个文件已消失，不计入总结：{gone}")
        if delta or gone:
            seen = current

        # 3) 两个方向都发过信号才收工；None 是给消费者的终止哨兵
        if len(received) == len(SIDES):
            print(f"{stamp()} [监工] 两个方向的结束信号都到齐，停止轮询")
            changes.put_nowait(None)
            return


async def consume(changes: asyncio.Queue, supervisor: Agent, stats: Stats) -> None:
    """串行处理变化批次：只总结“尚未总结过的版本”，失败可重试。

    为什么单独一个协程：一次总结要几秒，如果在轮询循环里 await 总结，
    这几秒内到达的变化就没人看。队列把“发现变化”和“处理变化”解耦，
    代价是总结会略滞后于文件落盘。
    """
    while True:
        batch = await changes.get()

        # None 是轮询协程投递的终止哨兵：队列 FIFO，所以它一定排在所有批次之后
        if batch is None:
            return

        # 按 token 去重：token 含内容指纹，所以“同一文件的新版本”不会被误判为已处理
        pending = [c for c in batch if c.token not in stats.summarized]
        if not pending:
            continue

        stats.batches += 1
        lines = "\n".join(f"- 研究方向 {c.side.upper()}：{c.name}（{c.kind}）" for c in pending)

        # 文件名由这里指定（batch_XX.md），不让模型自由发挥：
        # 序号可控，才能保证“第几批”和“第几个文件”对应得上。
        prompt = (
            f"新增/更新了 {len(pending)} 份研究文件：\n{lines}\n\n"
            f"请逐个用 read_research_file 读取，然后用 write_summary_note 写入 "
            f"batch_{stats.batches:02d}.md，内容对应上述文件的要点，每份一句。"
        )
        print(f"{stamp()} [监工] 处理第 {stats.batches} 批（{len(pending)} 份文件）")

        # 最多尝试两次：单次网关抖动不该让整轮作废，但一直失败必须暴露出来
        for attempt in (1, 2):
            try:
                result = await run_agent(supervisor, prompt, max_turns=2 * len(pending) + 4)
            except Exception as exc:
                if attempt == 2:
                    # 不静默跳过：内容没进总结就必须让整轮失败，
                    # 否则最终报告会缺一块而没人知道。
                    raise RuntimeError(f"第 {stats.batches} 批总结失败，内容会缺失：{exc}") from exc
                print(f"{stamp()} [监工] 第 {stats.batches} 批失败，重试一次：{exc}")
                continue

            # 只有成功之后才记入“已总结”。如果先记后跑，失败重试时这批会被跳过，
            # 内容就永久丢失了。
            stats.summarized.update(c.token for c in pending)
            print(f"{stamp()} [监工] 第 {stats.batches} 批完成：{str(result.final_output)[:50]}")
            break


# ============================================================
# 八、轮次判定与主流程
# ============================================================


def round_problems() -> list[str]:
    """本轮是否有效：两个方向都必须发过信号，且信号之后没有再试图写文件。

    返回空列表表示本轮有效；否则每个元素是一条失败原因，供上层打印并决定重开。
    """
    problems: list[str] = []

    missing = [side.upper() for side in SIDES if side not in SIGNALED]
    if missing:
        problems.append(f"研究 {', '.join(missing)} 没有发送结束信号")

    if VIOLATIONS:
        detail = ", ".join(f"{side.upper()}×{n}" for side, n in sorted(VIOLATIONS.items()))
        problems.append(f"结束信号后仍试图写文件（{detail}），那部分内容监工看不到")

    return problems


def reset_workspace() -> None:
    """清空并重建 workspace，同时重置本轮的进程内状态。

    必须先删再建：上一轮的产出如果残留，监工可能把旧文件当成新变化，
    或者研究员读到上一轮的笔记——这类“脏状态”问题极难排查。
    """
    shutil.rmtree(WORKSPACE, ignore_errors=True)
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    SIGNALED.clear()
    VIOLATIONS.clear()


def show_tree() -> None:
    """打印工作区结构：跑完一眼就能确认三个角色分别产出了什么。"""
    print("\n=== 工作区 ===")
    for folder in (RESEARCH_DIRS["a"], RESEARCH_DIRS["b"], SUMMARY_DIR):
        rel = folder.relative_to(WORKSPACE)  # 只显示相对路径，避免刷屏
        if not folder.exists():
            print(f"--- {rel}/：不存在 ---")
            continue
        files = sorted(folder.iterdir())
        print(f"--- {rel}/（{len(files)} 个文件）---")
        for path in files:
            # 文件名左对齐 20 列、大小右对齐 5 列，输出能对齐成表
            print(f"    {path.name:<20} {path.stat().st_size:>5} 字节")


async def run_round(model: Any, supervisor: Agent) -> tuple[bool, str]:
    """跑完整的一轮：两个研究 agent 并发 → 监工增量总结 → 总体汇总。

    返回 (是否成功, 失败原因)。它不自己抛异常也不自己重试，
    把“要不要重开”的决定权交给调用方（run）。
    """
    reset_workspace()

    # 两条队列各司其职：
    #   signals：研究 → 监工 的结束信号（跨角色）
    #   changes：监工内部，轮询协程 → 消费协程（同角色内解耦）
    signals: asyncio.Queue = asyncio.Queue()
    changes: asyncio.Queue = asyncio.Queue()
    stats = Stats()

    # 关键顺序：先取基线，再启动任何 agent。
    # 反过来（先启动再取基线）会让调度期间写下的文件落进基线，永远不被总结。
    baseline = snapshot()
    watcher = asyncio.create_task(watch(signals, changes, baseline))
    consumer = asyncio.create_task(consume(changes, supervisor, stats))
    tasks = (watcher, consumer)

    print(f"{stamp()} 两个研究 agent 同时启动（方向 A / 方向 B）")
    try:
        # gather 并发：两个方向真正同时开始，而不是先后串行
        await asyncio.gather(
            run_agent(build_researcher("a", model, signals), "请开始研究。", 20, timeout=300),
            run_agent(build_researcher("b", model, signals), "请开始研究。", 20, timeout=300),
        )
    except BaseException:
        # 包括 CancelledError / KeyboardInterrupt：先把两个后台协程取消，再原样抛
        for task in tasks:
            task.cancel()
        raise

    # 研究 agent 的 run 返回 ≠ 结束：必须已经发出结束信号，且信号之后没再写文件
    problems = round_problems()
    if problems:
        for task in tasks:
            task.cancel()
        return False, "；".join(problems)

    # 两个信号到齐后，轮询协程会投递 None，消费协程处理完已排队的批次就退出。
    # 这里要等它们都结束，否则最后几批可能没进总结就开始做总体汇总。
    try:
        await asyncio.gather(watcher, consumer)
    finally:
        # 任一协程抛异常时，另一个可能还在跑，统一取消避免“任务被销毁”警告
        for task in tasks:
            if not task.done():
                task.cancel()
    print(f"{stamp()} 监工共处理 {stats.batches} 批增量更新")

    # 收尾模式：监工读回自己文件夹里的全部笔记，拼出总体结果
    print(f"\n{stamp()} [监工] 收到结束信号，开始汇总专属文件夹中的全部内容")
    final = await run_agent(
        supervisor,
        "两个方向都已结束。请汇总你专属文件夹中的全部笔记，输出总体结果，并保存为 overall_report.md。",
        8,
    )

    print("\n=== 总体结果 ===")
    print(final.final_output)

    # 校验模型确实把结果落盘了：没写出来只警告，不判失败——
    # 总体结果已经在终端输出，不算数据丢失，但要让用户知道文件是缺的。
    report = SUMMARY_DIR / "overall_report.md"
    if report.exists():
        print(f"\n{stamp()} 总体结果已保存：summary/overall_report.md（{report.stat().st_size} 字节）")
    else:
        print(f"\n{stamp()} 警告：监工没有写出 overall_report.md，总体结果只存在于终端输出")

    show_tree()
    return True, ""


async def run() -> None:
    """入口：读配置 → 建模型 → 最多跑 MAX_ROUNDS 轮 → 全失败则退出码 2。

    这里的重试是“整轮重来”（清空 workspace、两个方向都重跑），而不是只补失败的那部分：
    信号一旦被监工收到，那一轮的时序就已经乱了，局部补写只会产出时序错乱的总结。
    """
    config = OpenAIConfig.from_env()
    print(f"{stamp()} 配置：{config.describe()}")
    model = build_model(config)
    supervisor = build_supervisor(model)

    for attempt in range(1, MAX_ROUNDS + 1):
        if attempt > 1:
            print(f"\n{stamp()} 重开第 {attempt} 轮（上一轮的产出全部作废，工作区清空重建）")

        ok, reason = await run_round(model, supervisor)
        if ok:
            return
        print(f"{stamp()} 第 {attempt} 轮失败：{reason}")

    # 走到这里说明每一轮都失败了：明确失败退出，不输出任何“总体结果”
    print(f"{stamp()} 连续 {MAX_ROUNDS} 轮失败，放弃（不产出总体结果）")
    raise SystemExit(2)


def main() -> None:
    """进程入口：处理控制台编码，然后持锁运行。"""
    # Windows 控制台默认可能是 GBK，输出中文/特殊符号会抛 UnicodeEncodeError。
    # errors="replace" 保证即使有无法编码的字符也不会让程序崩掉。
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    # 持锁运行：同一份 workspace 同时只允许一个进程，避免产物互相覆盖
    with single_instance():
        asyncio.run(run())


if __name__ == "__main__":
    main()
