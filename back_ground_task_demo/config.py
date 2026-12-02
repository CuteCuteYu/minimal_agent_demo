"""读取本机 openai* 环境变量，并构造一个走兼容网关的模型对象。

与 ``multi_agent_demo/config.py``、``todo_demo/config.py`` 是同一套约定：

* ``OPENAI_API_KEY``  —— 密钥
* ``OPENAI_BASE_URL`` —— 兼容 /v1 网关地址
* ``OPENAI_MODEL``    —— 模型名

Windows 上取值优先级为 **注册表里持久化的设置 > 进程环境变量**：进程环境只是
启动那一刻的快照，刚改过的模型名可能还没同步到当前终端。

这个 demo 有两类会创建 agent 的地方（主 agent + 每个后台任务一个后台任务agent），
所以 ``build_model`` 返回的模型对象会被所有 agent 共用；兼容网关一般只实现
``/chat/completions``，这里把 SDK 默认通道切过去，并关闭 tracing。
"""

from __future__ import annotations

import os  # 读取进程环境变量
import sys  # 判断平台：只有 Windows 才有注册表这一层
from dataclasses import dataclass  # 配置用不可变数据类承载，运行中改不掉

from agents import AsyncOpenAI, OpenAIChatCompletionsModel, set_default_openai_api
from agents import set_default_openai_client, set_tracing_disabled

PREFIX = "openai"  # 参与扫描的环境变量前缀（小写比较，大小写不敏感）

# 缺任何一个都发不出请求，启动时一次性检查、集中报错
_REQUIRED = ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL")

# 注册表两个位置；用户级在前，同名时用户设置覆盖系统设置（setdefault 先写者胜）
_WIN_SCOPES = (
    (r"Environment", True),  # HKEY_CURRENT_USER
    (r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment", False),  # HKEY_LOCAL_MACHINE
)


def _windows_registry_env() -> dict[str, str]:
    """读取 Windows 注册表中持久化的用户级、系统级环境变量。

    读不到（无权限 / 键不存在）就返回空字典：这只是兜底，不该让启动失败。
    """
    if sys.platform != "win32":
        return {}

    import winreg  # 只在 Windows 导入，避免其他平台 import 失败

    found: dict[str, str] = {}
    for path, is_user in _WIN_SCOPES:
        root = winreg.HKEY_CURRENT_USER if is_user else winreg.HKEY_LOCAL_MACHINE
        try:
            with winreg.OpenKey(root, path) as key:
                index = 0
                while True:
                    try:
                        name, value, _ = winreg.EnumValue(key, index)
                    except OSError:
                        break  # 越界即遍历结束
                    index += 1
                    # 只有字符串型（REG_SZ / REG_EXPAND_SZ）才当环境变量；数字型直接跳过
                    if isinstance(value, str):
                        found.setdefault(name, value)
        except OSError:
            continue
    return found


def openai_env() -> dict[str, str]:
    """返回本机所有 openai* 环境变量（键大写）；注册表里的值覆盖进程里的值。"""
    merged = dict(os.environ)
    merged.update(_windows_registry_env())

    # 空值和纯空白一律丢掉，避免出现“读到了但没用”的假配置
    return {
        key.upper(): value.strip()
        for key, value in merged.items()
        if key.lower().startswith(PREFIX) and value and value.strip()
    }


@dataclass(frozen=True)
class OpenAIConfig:
    """三个必填项的不可变载体。"""

    api_key: str
    base_url: str
    model: str

    @classmethod
    def from_env(cls) -> "OpenAIConfig":
        """缺项时用 SystemExit 退出：这是配置错误，不该被业务代码的 except 吞掉。"""
        env = openai_env()

        missing = [name for name in _REQUIRED if name not in env]
        if missing:
            # 只打印变量名，不打印值，避免把密钥写进日志
            raise SystemExit(
                f"缺少环境变量 {', '.join(missing)}；"
                f"当前找到的 openai* 变量：{sorted(env) or '无'}"
            )

        return cls(
            api_key=env["OPENAI_API_KEY"],
            # 去掉结尾 "/"：网关地址带不带 /v1/ 都能拼对
            base_url=env["OPENAI_BASE_URL"].rstrip("/"),
            model=env["OPENAI_MODEL"],
        )

    def describe(self) -> str:
        """脱敏摘要：密钥只留前 6 位 + 后 4 位，足够区分用的是哪把钥匙。"""
        masked = (
            self.api_key[:6] + "***" + self.api_key[-4:]
            if len(self.api_key) > 10
            else "***"
        )
        return f"base_url={self.base_url}  model={self.model}  api_key={masked}"


def build_model(config: OpenAIConfig) -> OpenAIChatCompletionsModel:
    """把 SDK 默认通道指向兼容网关，返回绑定该 client 的模型对象。

    * ``set_default_openai_client``：未显式指定 client 的 agent 都用这个网关
      （``use_for_tracing=False``：这个 client 不该被拿去上报 trace）；
    * ``set_default_openai_api("chat_completions")``：第三方网关通常没有 /responses；
    * ``set_tracing_disabled(True)``：兼容网关没有 OpenAI 的上报端点，关掉避免噪声。
    """
    client = AsyncOpenAI(api_key=config.api_key, base_url=config.base_url)

    set_default_openai_client(client=client, use_for_tracing=False)
    set_default_openai_api("chat_completions")
    set_tracing_disabled(True)

    # 每个 Agent 都显式拿这个 model，保证主 agent / 后台任务agent 走同一条兼容通道
    return OpenAIChatCompletionsModel(model=config.model, openai_client=client)
