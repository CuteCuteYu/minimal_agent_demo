"""从本机环境变量中读取 OpenAI 兼容配置。

======================= 约定 =======================

所有以 ``openai`` 开头的环境变量都会参与扫描（变量名大小写不敏感），
其中真正用到的是以下三个：

* ``OPENAI_API_KEY``  —— 密钥
* ``OPENAI_BASE_URL`` —— 兼容 /v1 网关地址
* ``OPENAI_MODEL``    —— 模型名称

======================= 取值优先级 =======================

Windows 上：**注册表里持久化的用户级 / 系统级设置 > 进程环境变量**。

原因：进程环境只是进程启动那一刻的快照。用户刚用 SetEnvironmentVariable
改完模型名、又直接在旧终端里跑程序，进程里拿到的仍是旧值——
按“读当前计算机的配置”这个需求，应该以注册表为准。

非 Windows 平台没有这种持久化层，直接读进程环境变量。

======================= 与 SDK 的衔接 =======================

Agent 默认走 OpenAI 的 Responses API（``/responses``），而第三方兼容网关
通常只实现 ``/chat/completions``。所以这里除了给出密钥和地址，还要把 SDK 的
默认通道切到 chat_completions，并关闭 tracing（兼容网关没有上报端点）。
"""

from __future__ import annotations

import os  # 读取进程环境变量
import sys  # 判断是否 Windows（决定要不要读注册表）
from dataclasses import dataclass  # 配置用不可变数据类承载，避免运行中被改

from agents import AsyncOpenAI, OpenAIChatCompletionsModel, set_default_openai_api
from agents import set_default_openai_client, set_tracing_disabled

# 扫描环境变量用的前缀（小写比较，所以 OPENAI_/openai_ 都能命中）
PREFIX = "openai"

# 三个必需项：缺任何一个都无法发起请求，启动时一次性检查并集中报错
_REQUIRED = ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL")

# 注册表里的两个位置 + 是否属于“用户级”。
# 用户级放在前面：同名变量时用户设置覆盖系统设置，符合 Windows 的常规语义
# （found.setdefault 只在键不存在时写入，所以先写者胜）。
_WIN_SCOPES = (
    (r"Environment", True),  # HKEY_CURRENT_USER
    (r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment", False),  # HKEY_LOCAL_MACHINE
)


def _windows_registry_env() -> dict[str, str]:
    """读取 Windows 注册表中持久化的用户级、系统级环境变量。

    注册表是“计算机上的配置”的真实来源；进程环境只是它的一份快照。
    用注册表兜底，是为了让“刚改过变量、但当前终端没继承到”的情况也能正常工作。
    """
    if sys.platform != "win32":
        return {}

    import winreg  # 只在 Windows 上导入，避免其他平台 import 失败

    found: dict[str, str] = {}
    for path, is_user in _WIN_SCOPES:
        root = winreg.HKEY_CURRENT_USER if is_user else winreg.HKEY_LOCAL_MACHINE
        try:
            with winreg.OpenKey(root, path) as key:
                index = 0
                while True:
                    try:
                        # EnumValue 在越界时抛 OSError，用它作为遍历结束的信号
                        name, value, _ = winreg.EnumValue(key, index)
                    except OSError:
                        break
                    index += 1
                    # 环境变量通常是 REG_SZ / REG_EXPAND_SZ，都是 str；
                    # 其他类型（如 REG_DWORD）直接跳过，避免把数字塞进 str 字段
                    if isinstance(value, str):
                        found.setdefault(name, value)
        except OSError:
            # 没有权限或键不存在都直接跳过：读不到就退回进程环境，不该因此启动失败
            continue
    return found


def openai_env() -> dict[str, str]:
    """返回本机上所有以 openai 开头的环境变量（键统一为大写）。

    先放进程环境，再用注册表覆盖：这样注册表里的持久化设置优先，
    但注册表里没有的键仍然能拿到进程里的值（比如 CI 里临时注入的变量）。
    """
    merged = dict(os.environ)
    merged.update(_windows_registry_env())  # 计算机上的持久化设置优先

    # 只保留 openai* 前缀的变量；同时丢掉空值和纯空白，
    # 避免出现 api_key="" 这种“读到了但没用”的假配置。
    return {
        key.upper(): value.strip()
        for key, value in merged.items()
        if key.lower().startswith(PREFIX) and value and value.strip()
    }


@dataclass(frozen=True)
class OpenAIConfig:
    """三个必填项的不可变载体：建好之后任何地方都不能偷偷改掉 base_url。"""

    api_key: str
    base_url: str
    model: str

    @classmethod
    def from_env(cls) -> "OpenAIConfig":
        """从环境变量构造配置；缺项时直接退出并列出已找到的 openai* 变量名。"""
        env = openai_env()

        missing = [name for name in _REQUIRED if name not in env]
        if missing:
            # 用 SystemExit 而不是普通异常：这是“配置不合法，程序不该启动”，
            # 不该被业务代码的 except Exception 吞掉后继续跑下去。
            # 只打印变量名，不打印值，避免把密钥写进日志。
            raise SystemExit(
                f"缺少环境变量 {', '.join(missing)}；"
                f"当前找到的 openai* 变量：{sorted(env) or '无'}"
            )

        return cls(
            api_key=env["OPENAI_API_KEY"],
            # 去掉结尾的 "/"：有的网关地址带 /v1/，有的不带，统一后再拼接
            base_url=env["OPENAI_BASE_URL"].rstrip("/"),
            model=env["OPENAI_MODEL"],
        )

    def describe(self) -> str:
        """脱敏后的配置摘要，便于打印。

        密钥只保留前 6 位和后 4 位：足够在日志里区分“用的是哪把钥匙”，
        又不至于泄露。太短的密钥直接整体打码，避免遮了等于没遮。
        """
        masked = self.api_key[:6] + "***" + self.api_key[-4:] if len(self.api_key) > 10 else "***"
        return f"base_url={self.base_url}  model={self.model}  api_key={masked}"


def build_model(config: OpenAIConfig) -> OpenAIChatCompletionsModel:
    """把 SDK 默认通道指向兼容网关，并返回使用该通道的模型对象。

    三行设置缺一不可：

    * ``set_default_openai_client``：让所有未显式指定 client 的 agent 都用这个网关；
      ``use_for_tracing=False`` 是因为这个 client 不该被拿去上报 trace。
    * ``set_default_openai_api("chat_completions")``：走 /chat/completions，
      第三方网关一般没有 /responses 实现。
    * ``set_tracing_disabled(True)``：兼容网关没有 OpenAI 的 tracing 端点，
      不关掉会产生多余请求和告警噪声。
    """
    client = AsyncOpenAI(api_key=config.api_key, base_url=config.base_url)

    # 第三方网关通常只兼容 /chat/completions，因此显式指定 chat_completions 通道。
    set_default_openai_client(client=client, use_for_tracing=False)
    set_default_openai_api("chat_completions")
    # 兼容网关没有 OpenAI 的 tracing 上报端点，关闭追踪可避免多余请求与告警。
    set_tracing_disabled(True)

    # 返回一个绑定了该 client 的模型对象：调用方把它传给每个 Agent 的 model 参数，
    # 保证子 agent（as_tool 嵌套调用的那些）也走同一条兼容通道。
    return OpenAIChatCompletionsModel(model=config.model, openai_client=client)
