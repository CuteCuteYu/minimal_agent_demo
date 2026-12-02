"""离线单测（不调用模型）：工具定义、直接执行、以及完整的一轮 function call 回环。

为什么这两段必须在离线测试里锁住：

* **工具定义**错一次（name / description / JSON Schema），模型就调不到、或参数永远填不对。
  这类错误不会抛异常，只会表现为「模型答非所问」，线上很难定位。
* **回填**错一次（``function_call_output`` 没进对话历史），模型拿不到真实数据，
  就会自己编一个答案——看起来一切正常，结果全错。

这两段都不需要真实模型：用一个返回固定 function_call 的假模型，就能把
「模型请求 → SDK 执行 → 结果回填 → 模型再回答」整条链走通，跑一次不到 1 秒。

运行：uv run python test_units.py
"""

from __future__ import annotations

import asyncio  # Runner.run / on_invoke_tool 都是异步的
import json  # 拼 function_call 的参数字符串
import logging  # 调低 SDK 的预期日志级别
import sys  # 重设控制台编码
from typing import Any  # 假模型的方法签名按 SDK 原样标注，用 Any 省掉内部类型

from agents import Agent, ModelResponse, RunConfig, Runner, Usage  # 跑一轮用的全部零件
from agents import set_tracing_disabled  # 单测不上报 trace，避免没有密钥时刷警告
from agents.items import MessageOutputItem, ToolCallItem, ToolCallOutputItem
from agents.models.interface import Model  # 假模型要实现的接口
from agents.tool import ToolContext  # 直接执行工具时要伪造的调用上下文
from openai.types.responses import (  # 假模型要造的两个响应对象
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputText,
)

import main as demo  # 被测模块（同目录，直接 import）


def tool_context(name: str, arguments: dict[str, Any]) -> ToolContext[Any]:
    """造一个最小的工具调用上下文：SDK 会读 tool_name / tool_call_id / tool_arguments。"""
    payload = json.dumps(arguments, ensure_ascii=False)
    return ToolContext(
        context=None,
        tool_name=name,
        tool_call_id=f"call_{name}",
        tool_arguments=payload,
    )


# ============================================================
# 一、工具定义：模型到底看到了什么
# ============================================================


def test_tool_schema() -> None:
    """函数名 → name，docstring → description，类型注解 → JSON Schema。"""
    tool = demo.get_weather

    assert tool.name == "get_weather"
    assert "天气" in tool.description  # docstring 第一段成了工具描述

    schema = tool.params_json_schema
    # Args 段没有堆在 description 里，而是拆进了各参数的 description，模型填参时直接看到
    assert "城市名" in schema["properties"]["city"]["description"]
    assert "celsius" in schema["properties"]["unit"]["description"]
    # strict 模式：两个参数都必须是 required，且不允许出现额外字段
    assert schema["required"] == ["city", "unit"]
    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False
    assert schema["properties"]["city"]["type"] == "string"
    # Literal 变成 enum：模型只能在这两个值里选，不用猜 "C" 还是 "celsius"
    assert schema["properties"]["unit"]["enum"] == ["celsius", "fahrenheit"]

    # 第二个工具同样自动生成，不需要手写任何 schema
    assert demo.get_air_quality.name == "get_air_quality"
    assert demo.get_air_quality.params_json_schema["required"] == ["city"]


# ============================================================
# 二、工具执行：SDK 拿到参数后做了什么
# ============================================================


def test_tool_direct_invoke() -> None:
    """不经模型，直接把 JSON 参数喂给工具：返回值会被序列化成字符串。"""
    out = asyncio.run(
        demo.get_weather.on_invoke_tool(
            tool_context("get_weather", {"city": "北京", "unit": "celsius"}),
            json.dumps({"city": "北京", "unit": "celsius"}),
        )
    )
    data = json.loads(out) if isinstance(out, str) else out  # 两种 SDK 版本都接受
    assert data == {
        "city": "北京",
        "condition": "晴",
        "temperature": 24,
        "unit": "celsius",
        "humidity": 35,
    }

    # 单位换算发生在 Python 里，模型只负责传对参数
    out = asyncio.run(
        demo.get_weather.on_invoke_tool(
            tool_context("get_weather", {"city": "北京", "unit": "fahrenheit"}),
            json.dumps({"city": "北京", "unit": "fahrenheit"}),
        )
    )
    assert (json.loads(out) if isinstance(out, str) else out)["temperature"] == 75  # 24°C = 75.2°F


def test_tool_error_becomes_text() -> None:
    """工具抛异常不会炸掉整个 run：SDK 默认换成一句通用错误文本回填给模型。"""
    out = asyncio.run(
        demo.get_weather.on_invoke_tool(
            tool_context("get_weather", {"city": "火星", "unit": "celsius"}),
            json.dumps({"city": "火星", "unit": "celsius"}),
        )
    )
    # 默认 failure_error_function 只说“出错了”，具体原因（没有火星数据）被吞掉：
    # 想让它回填 ValueError 的原文，要给 @function_tool 传自定义 failure_error_function。
    assert isinstance(out, str)
    assert "error" in out.lower()


# ============================================================
# 三、完整回环：模型 → 工具 → 回填 → 模型
# ============================================================


class FakeModel(Model):
    """假模型：第一次返回一个 function_call，第二次返回最终回答。

    真实模型只是把这两步「想出来」，SDK 的执行链完全一样；
    因此这个假模型足以验证回填是否真的发生了。
    """

    def __init__(self) -> None:
        self.inputs: list[Any] = []  # 每次调用收到的对话历史

    async def get_response(
        self,
        system_instructions: str | None,
        input: Any,
        model_settings: Any,
        tools: list[Any],
        output_schema: Any,
        handoffs: list[Any],
        tracing: Any,
        *,
        previous_response_id: str | None = None,
        conversation_id: str | None = None,
        prompt: Any = None,
    ) -> ModelResponse:
        self.inputs.append(input)

        if len(self.inputs) == 1:  # 第一轮：模型说“我要调用 get_weather”
            return ModelResponse(
                output=[
                    ResponseFunctionToolCall(
                        arguments='{"city": "北京", "unit": "celsius"}',
                        call_id="call_1",
                        name="get_weather",
                        type="function_call",
                    )
                ],
                usage=Usage(),
                response_id="resp_1",
            )

        # 第二轮：模型已经看到工具结果，给出自然语言回答
        return ModelResponse(
            output=[
                ResponseOutputMessage(
                    id="msg_1",
                    content=[
                        ResponseOutputText(
                            text="北京 24°C、晴，适合户外跑步。",
                            type="output_text",
                            annotations=[],
                        )
                    ],
                    role="assistant",
                    status="completed",
                    type="message",
                )
            ],
            usage=Usage(),
            response_id="resp_2",
        )

    async def stream_response(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError("本 demo 只用非流式接口")


def test_runner_roundtrip_offline() -> None:
    """一轮问答里，SDK 应当按顺序产出：function_call → tool_output → 最终回答。"""
    model = FakeModel()
    agent = Agent(name="测试助手", instructions="按需调用工具", tools=[demo.get_weather])

    result = asyncio.run(
        Runner.run(agent, "北京天气如何？", run_config=RunConfig(model=model))
    )

    kinds = [type(item) for item in result.new_items]
    assert kinds == [ToolCallItem, ToolCallOutputItem, MessageOutputItem]

    call = result.new_items[0].raw_item
    assert call.name == "get_weather"
    assert json.loads(call.arguments) == {"city": "北京", "unit": "celsius"}

    # 工具结果被原样回填：ToolCallOutputItem.output 就是函数返回的那个 dict
    tool_output = result.new_items[1].output
    data = json.loads(tool_output) if isinstance(tool_output, str) else tool_output
    assert data["temperature"] == 24

    assert result.final_output == "北京 24°C、晴，适合户外跑步。"

    # 关键断言：第二轮请求的对话历史里确实带上了 function_call_output
    second_turn = model.inputs[1]
    outputs = [
        item
        for item in second_turn
        if isinstance(item, dict) and item.get("type") == "function_call_output"
    ]
    assert len(outputs) == 1
    # 工具返回 dict 时，SDK 用 str(dict)（Python repr）回填，不是 json.dumps；
    # 结构仍可读，所以模型能正确理解——只是别指望这里能 json.loads。
    assert "北京" in outputs[0]["output"] and "24" in outputs[0]["output"]
    assert outputs[0]["call_id"] == "call_1"  # 靠 call_id 把结果对回那次调用

    # 模型调用次数 = 1 次请求工具 + 1 次生成回答；不会无限循环
    assert len(model.inputs) == 2


# ============================================================
# 四、入口
# ============================================================

TESTS = [
    test_tool_schema,
    test_tool_direct_invoke,
    test_tool_error_becomes_text,
    test_runner_roundtrip_offline,
]


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    set_tracing_disabled(True)  # 只跑本地逻辑，不需要上报
    # 关掉 tracing 后，SDK 想给「工具抛异常」记一条 span 却找不到活动 span，
    # 会打一行 "No active span" 的 ERROR 日志；这是预期内的，不是测试失败，调低级别。
    logging.getLogger("openai.agents").setLevel(logging.CRITICAL)

    failures = 0
    for test in TESTS:
        try:
            test()
        except AssertionError as exc:
            failures += 1
            print(f"[FAIL] {test.__name__}: {exc}")
        else:
            print(f"[ok]   {test.__name__}")

    print(f"\n{len(TESTS) - failures}/{len(TESTS)} 通过")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
