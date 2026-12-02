"""function_call_demo：OpenAI Agents SDK 自定义 function call 的最小闭环。

一次 function call，在 SDK 里只有四步：

1. **模型决定调用谁**：模型输出一个 ``function_call``（函数名 + JSON 参数），
   此时 Python 函数一行都还没执行，只是一个「请求」。
2. **SDK 真正执行函数**：SDK 把 JSON 解析成关键字参数，在**本地进程里**调用
   Python 函数——这一次调用不经过网络，就是普通函数调用。
3. **结果回填**：函数的返回值被序列化成字符串，作为 ``function_call_output``
   追加进对话历史再发给模型。
4. **模型给出最终回答**：模型拿到真实数据后组织自然语言结论。

``@function_tool`` 干的事，就是把一个普通函数翻译成第 2 步可用的工具：

* 函数名      → tool 的 ``name``（模型靠它选工具）
* docstring   → tool 的 ``description``（模型靠它判断该不该用）
* 类型注解    → 参数的 JSON Schema（模型靠它生成参数；``Literal`` 会变成 ``enum``）
* 返回值      → 工具结果（dict / list 会被序列化成 JSON 字符串）

运行：

    uv run python main.py                       # 默认问题：北京和上海哪个适合户外跑步
    uv run python main.py "广州和成都呢？"        # 换一个问题
    uv run python main.py --schema              # 只看发给模型的工具定义，不联网、不需要密钥

退出码：0 = 正常；1 = 启动参数有问题；2 = 运行失败（网络 / 网关 / 模型报错）。
"""

from __future__ import annotations

import asyncio  # Runner.run 是异步的，入口用 asyncio.run 跑一次
import json  # --schema 模式打印工具定义
import sys  # 读命令行参数 + 重设控制台编码
from typing import Any, Literal  # Literal 让模型只能在给定取值里选

from agents import Agent, ItemHelpers, Runner, function_tool  # SDK 最小四件套
from agents.items import MessageOutputItem, ToolCallItem, ToolCallOutputItem

from config import OpenAIConfig, build_model  # 环境变量 → 兼容网关模型

# ============================================================
# 一、工具：被模型调用的普通 Python 函数
# ============================================================

# 假数据表：demo 不接真实天气接口，保证结果可复现、也不多花一次网络往返。
# 真实项目里换成 requests / 数据库查询即可——函数内部做什么，SDK 完全不关心。
WEATHER: dict[str, dict[str, Any]] = {
    "北京": {"condition": "晴", "celsius": 24, "humidity": 35},
    "上海": {"condition": "多云", "celsius": 31, "humidity": 72},
    "广州": {"condition": "阵雨", "celsius": 29, "humidity": 85},
    "深圳": {"condition": "阴", "celsius": 30, "humidity": 80},
    "成都": {"condition": "小雨", "celsius": 22, "humidity": 88},
}

# 第二个工具存在的意义：让模型有机会自己决定「要调几个、调哪个」，
# 一次提问里并发两三个 function_call 是常态。
AIR: dict[str, dict[str, Any]] = {
    "北京": {"aqi": 42, "level": "优"},
    "上海": {"aqi": 78, "level": "良"},
    "广州": {"aqi": 55, "level": "良"},
    "深圳": {"aqi": 38, "level": "优"},
    "成都": {"aqi": 96, "level": "良"},
}

SUPPORTED = "、".join(WEATHER)


@function_tool
def get_weather(city: str, unit: Literal["celsius", "fahrenheit"]) -> dict[str, Any]:
    """查询指定城市当前的天气状况。

    Args:
        city: 城市名，目前支持 北京、上海、广州、深圳、成都。
        unit: 温度单位，摄氏度填 celsius，华氏度填 fahrenheit。
    """
    city = city.strip()
    row = WEATHER.get(city)
    if row is None:
        # 抛异常也可以：SDK 默认会把它转成一句通用错误文本回填给模型（见 README），
        # 模型于是只能回答「查询失败」——想保留具体原因就自定义 failure_error_function。
        raise ValueError(f"没有 {city} 的天气数据，支持：{SUPPORTED}")

    celsius = row["celsius"]
    temperature = celsius if unit == "celsius" else round(celsius * 9 / 5 + 32)
    return {
        "city": city,
        "condition": row["condition"],
        "temperature": temperature,
        "unit": unit,
        "humidity": row["humidity"],
    }


@function_tool
def get_air_quality(city: str) -> dict[str, Any]:
    """查询指定城市当前的空气质量（AQI）。

    Args:
        city: 城市名，目前支持 北京、上海、广州、深圳、成都。
    """
    city = city.strip()
    row = AIR.get(city)
    if row is None:
        raise ValueError(f"没有 {city} 的空气质量数据，支持：{SUPPORTED}")
    return {"city": city, "aqi": row["aqi"], "level": row["level"]}


TOOLS = [get_weather, get_air_quality]

# ============================================================
# 二、Agent：把工具交给模型，并说清「什么时候用」
# ============================================================

DEFAULT_QUESTION = "北京和上海今天哪个更适合户外跑步？请用摄氏度，顺便看下空气质量。"

INSTRUCTIONS = (
    "你是一个生活助手。回答前先查数据：天气用 get_weather，空气质量用 get_air_quality；"
    "涉及城市就两样都查，不要凭印象编数字。拿到数据后先给结论，再用一两句话说明依据。"
)


def print_tool_schema() -> None:
    """打印模型实际看到的工具定义：description 来自 docstring，properties 来自类型注解。"""
    for tool in TOOLS:
        print(f"===== {tool.name} =====")
        print(f"description: {tool.description}")
        print("parameters:")
        print(json.dumps(tool.params_json_schema, ensure_ascii=False, indent=2))
        print()


# ============================================================
# 三、运行：看一次 function call 的完整时间线
# ============================================================


def print_timeline(items: list[Any]) -> None:
    """按发生顺序打印每一步，这是 function call 唯一需要看懂的地方。

    最后一条 MessageOutputItem 就是最终回答，留给 ``[结论]`` 打印，这里不重复。
    只给真正打印出来的条目编号：推理条目、空消息这类不打印的项不占号。
    """
    final_index = len(items) - 1 if items and isinstance(items[-1], MessageOutputItem) else -1
    step = 0

    for index, item in enumerate(items):
        if isinstance(item, ToolCallItem):
            call = item.raw_item  # 模型给出的 function_call：名字 + JSON 参数字符串
            step += 1
            print(f"  {step}. 模型 → function_call: {call.name}({call.arguments})")
        elif isinstance(item, ToolCallOutputItem):
            # 本地函数执行完的返回值；模型实际收到的字符串是 str(返回值)（见 README）
            step += 1
            print(f"  {step}. SDK  → tool_output  : {item.output}")
        elif isinstance(item, MessageOutputItem) and index != final_index:
            step += 1
            print(f"  {step}. 模型 → 中间说明    : {ItemHelpers.text_message_output(item)}")


async def ask(question: str) -> tuple[str, int]:
    """跑完一轮问答，返回（最终回答，function_call 次数）。"""
    config = OpenAIConfig.from_env()
    print(f"[配置] {config.describe()}")

    agent = Agent(
        name="生活助手",
        instructions=INSTRUCTIONS,
        tools=TOOLS,  # 交给模型的工具清单，函数本身仍在本进程里执行
        model=build_model(config),
    )

    print(f"[提问] {question}")
    print("[时间线]")
    # max_turns 是「模型 ↔ 工具」往返轮数的上限，防止模型无限调工具
    result = await Runner.run(agent, question, max_turns=8)

    print_timeline(result.new_items)
    calls = sum(isinstance(item, ToolCallItem) for item in result.new_items)
    return result.final_output, calls


def main() -> int:
    # Windows 控制台默认 GBK，中文日志直接 print 会乱码；统一成 UTF-8
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    args = [arg for arg in sys.argv[1:] if arg.strip()]

    # 只看工具定义：不读密钥、不发请求，用来确认「模型到底看到了什么」
    if any(arg in {"--schema", "-s"} for arg in args):
        print_tool_schema()
        return 0

    if any(arg.startswith("-") for arg in args):
        print(f"未知参数：{' '.join(arg for arg in args if arg.startswith('-'))}", file=sys.stderr)
        print("用法：python main.py [问题...] | python main.py --schema", file=sys.stderr)
        return 1

    question = " ".join(args) or DEFAULT_QUESTION

    try:
        answer, calls = asyncio.run(ask(question))
    except KeyboardInterrupt:
        print("\n已中断。")
        return 130
    except Exception as exc:  # 网关 / 密钥 / 模型报错：给一行摘要，不吞堆栈之外的信息
        print(f"\n[失败] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    print(f"\n[结论] {answer}")
    print(f"[统计] 本次共发生 {calls} 次 function_call")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
