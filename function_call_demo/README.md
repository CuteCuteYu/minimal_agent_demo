# function_call_demo

用 **OpenAI Agents SDK** 写一个自定义 function call 的最小示例：两个普通 Python 函数交给模型，
由模型自己决定「调不调、调哪个、参数填什么、调几次」，SDK 在本地执行后把结果回填，
模型再拿着真实数据回答。

整个 demo 只有「一个工具文件 + 一个 agent + 一次 `Runner.run`」：没有会话、没有文件读写、
没有多 agent 协作——把 function call 本身单独拎出来看清楚。

## 一次 function call 到底发生了什么

```
用户提问：北京和上海今天哪个更适合户外跑步？
   │
   │  ① 模型只输出一个「调用请求」，此时 Python 一行都还没跑：
   │     function_call   name=get_weather   arguments={"city":"北京","unit":"celsius"}
   ▼
 ② SDK 把 JSON 解析成关键字参数，在【本进程】里调用
    get_weather(city="北京", unit="celsius")
   │
   │  函数返回值被转成字符串
   ▼
 ③ function_call_output  {"city":"北京","condition":"晴","temperature":24,...}
    追加进对话历史
   │
   ▼
 ④ 带着工具结果再请求一次模型 → 自然语言结论
```

一句话记住：**模型不执行代码，它只负责说「请调用 get_weather，参数是这些」；
真正执行的是 SDK，在你自己的进程里。** 所以工具可以读数据库、调内网接口、改本地文件，
模型看到的永远只是返回的那段文本。

## 运行

```powershell
cd function_call_demo

uv run python main.py                  # 默认问题：北京 vs 上海，谁更适合跑步
uv run python main.py "广州和成都呢？"   # 换一个任意问题（中文不用引号也行，会被拼起来）
uv run python main.py --schema         # 只看发给模型的工具定义；不联网、不需要密钥
uv run python test_units.py            # 4 组离线测试，不调用模型，约 1 秒
```

需要 `OPENAI_API_KEY` / `OPENAI_BASE_URL` / `OPENAI_MODEL` 三个变量（注册表中的持久化值优先于
进程环境变量，取法见 `config.py`，与其它 demo 完全一致）。

`--schema` 是最该先用的命令：它打印出来的就是模型看到的全部信息——工具名、描述、
参数 JSON Schema。工具「调不到 / 参数填不对」时，第一时间看这里，而不是怀疑模型。

## 文件

| 文件 | 作用 |
| --- | --- |
| `main.py` | 两个工具 + 一个 agent + 时间线打印，全文两百来行，重点看 `@function_tool` 和 `print_timeline` |
| `config.py` | `OPENAI_*` 环境变量 → 兼容网关模型对象，与 `todo_demo` / `history_demo` 同一套 |
| `test_units.py` | 离线测试：工具定义、直接执行、异常回填、完整回环（用假模型，不联网） |
| `run.log` | 本机一次真实运行的完整输出（含 `[时间线]`）；`*.log` 已在 `.gitignore` 里，不会提交 |

## 映射表：`@function_tool` 到底做了什么

```python
@function_tool
def get_weather(city: str, unit: Literal["celsius", "fahrenheit"]) -> dict:
    """查询指定城市当前的天气状况。      # ← 工具描述

    Args:
        city: 城市名，目前支持 北京、上海……  # ← 参数描述
        unit: 温度单位，摄氏度填 celsius……
    """
```

| Python 里写的 | 模型看到的 |
| --- | --- |
| 函数名 `get_weather` | tool 的 `name` |
| docstring 第一段 | tool 的 `description`（模型靠它判断**要不要用**） |
| `Args:` 里的每一行 | 对应参数的 `description`（模型靠它判断**填什么**） |
| 类型注解 `str` | `"type": "string"` |
| `Literal["celsius","fahrenheit"]` | `"enum": ["celsius","fahrenheit"]`（不用猜大小写） |
| 参数有没有默认值 | `required` 列表（strict 模式下一律 required） |

所以「模型不肯调工具」「参数老是填错」，九成是这张表里有东西没写清楚，而不是模型不行。

## 时间线：怎么确认真的发生了

`main.py` 把 SDK 产出的每条记录按顺序打印出来（`run.log` 是真实输出）：

```
[时间线]
  1. 模型 → function_call: get_weather({"city":"北京","unit":"celsius"})
  2. 模型 → function_call: get_weather({"city":"上海","unit":"celsius"})
  3. 模型 → function_call: get_air_quality({"city":"北京"})
  4. 模型 → function_call: get_air_quality({"city":"上海"})
  5. SDK  → tool_output  : {'city': '北京', 'condition': '晴', 'temperature': 24, ...}
  6. SDK  → tool_output  : {'city': '上海', 'condition': '多云', 'temperature': 31, ...}
  7. SDK  → tool_output  : {'city': '北京', 'aqi': 42, 'level': '优'}
  8. SDK  → tool_output  : {'city': '上海', 'aqi': 78, 'level': '良'}
```

注意两点：

* **一次提问可以触发多次调用**：模型在同一轮里就发出了 4 个 `function_call`（并行请求），
  不是「调一次问一次」；调几次完全由模型根据问题决定；
* 打印顺序是 SDK 的产出顺序，`function_call` 在前、`tool_output` 在后——
  这就是第 2、3 步在时间上的证据。

三种记录分别对应：

| 记录 | 含义 | 关键字段 |
| --- | --- | --- |
| `ToolCallItem` | 模型要求调用工具 | `raw_item.name` / `raw_item.arguments`（JSON 字符串） |
| `ToolCallOutputItem` | 本地函数执行完的返回值 | `output`（函数返回的原对象） |
| `MessageOutputItem` | 模型的一段文字（中间说明或最终回答） | 用 `ItemHelpers.text_message_output()` 取文本 |

## 换成自己的工具

```python
@function_tool
def get_stock_price(symbol: str) -> dict[str, Any]:
    """查询 A 股最新价。

    Args:
        symbol: 股票代码，例如 600519。
    """
    return {"symbol": symbol, "price": 1688.0, "currency": "CNY"}


TOOLS.append(get_stock_price)   # 加进交给 agent 的清单即可
```

不用写 schema、不用写 JSON、不用改 agent 的提示词结构——写清 docstring 和类型注解就够了。

## 五个容易踩的坑

1. **返回值不是 JSON**：工具返回 `dict` 时，SDK 用 `str(返回值)` 回填（Python repr，单引号），
   不是 `json.dumps`。结构仍可读，所以模型一般能懂；要规范 JSON 就自己
   `return json.dumps(obj, ensure_ascii=False)`。本 demo 保留 `dict`，因为这是最省事的写法。
2. **工具异常会被吞**：默认 `default_tool_error_function` 只回填一句
   `An error occurred while running the tool.`，具体原因（比如「没有火星的天气数据」）模型看不到，
   它只能回你「查询失败」。要保留原因，给 `@function_tool` 传自定义 `failure_error_function`。
3. **参数说明别省**：`Args:` 不写，参数就没有 `description`，模型只能靠参数名猜；
   枚举值不用 `Literal` 约束，模型就会自由发挥。`--schema` 能立刻看出少了什么。
4. **默认值在 strict 模式下仍是 required**：带默认值的参数会进 `required`，只是多一个
   `"default"` 字段提示模型。真要「可选」就设 `strict_mode=False`，或干脆让模型每次显式填。
5. **一定要有 `max_turns`**：模型可能反复调工具。本例 `max_turns=8`，
   超了 SDK 抛 `MaxTurnsExceeded`，不会无限烧 token。

## 和其它 demo 的关系

这个 demo 只演示「工具调用」这一层，所以刻意去掉了会话、记忆、文件产出：

* 要上下文记忆 → `history_demo`
* 要多 agent 协作 → `multi_agent_demo`
* 要任务拆解 + 自检重做 → `todo_demo`
* 要长会话压缩 → `context_demo`
* 要后台长任务 → `back_ground_task_demo`

其它 demo 里的工具（读写文件、跑脚本、搜索）用的都是这里同一套 `@function_tool`，
看懂这个两百来行的版本，再看它们会快很多。
