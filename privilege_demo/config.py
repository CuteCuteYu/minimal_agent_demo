"""读取本机 openai* 环境变量，构造一个走兼容网关的模型对象。

与仓库里其它 demo 是同一套约定：

* ``OPENAI_API_KEY``  —— 密钥
* ``OPENAI_BASE_URL`` —— 兼容 /v1 网关地址
* ``OPENAI_MODEL``    —— 模型名

Windows 上取值优先级为 **注册表里持久化的设置 > 进程环境变量**：进程环境只是启动
那一刻的快照，刚改过的模型名可能还没同步到当前终端。

这个 demo 每轮都会重建 agent（权限可能刚被用户切换），但模型对象只建一次，
由调用方持有并复用。
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass

from agents import (
    AsyncOpenAI,
    OpenAIChatCompletionsModel,
    set_default_openai_api,
    set_default_openai_client,
    set_tracing_disabled,
)

PREFIX = "openai"  # 参与扫描的环境变量前缀（小写比较，大小写不敏感）

_REQUIRED = ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL")

# 注册表两个位置；用户级在前，同名时用户设置覆盖系统设置（setdefault 先写者胜）
_WIN_SCOPES = (
    (r"Environment", True),  # HKEY_CURRENT_USER
    (r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment", False),  # HKEY_LOCAL_MACHINE
)


def _windows_registry_env() -> dict[str, str]:
    """读取注册表里持久化的用户级/系统级环境变量；读不到就返回空字典。"""
    if sys.platform != "win32":
        return {}

    import winreg  # 只在 Windows 导入，避免其它平台 import 失败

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
                    if isinstance(value, str):
                        found.setdefault(name, value)
        except OSError:
            continue
    return found


def openai_env() -> dict[str, str]:
    """返回本机所有 openai* 环境变量（键大写）；注册表的值覆盖进程里的值。"""
    merged = dict(os.environ)
    merged.update(_windows_registry_env())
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
            base_url=env["OPENAI_BASE_URL"].rstrip("/"),
            model=env["OPENAI_MODEL"],
        )

    def describe(self) -> str:
        """脱敏摘要：密钥只留前 6 位 + 后 4 位。"""
        masked = (
            self.api_key[:6] + "***" + self.api_key[-4:]
            if len(self.api_key) > 10
            else "***"
        )
        return f"base_url={self.base_url}  model={self.model}  api_key={masked}"


def build_model(config: OpenAIConfig) -> OpenAIChatCompletionsModel:
    """把 SDK 默认通道指向兼容网关，返回绑定该 client 的模型对象。"""
    client = AsyncOpenAI(api_key=config.api_key, base_url=config.base_url)

    set_default_openai_client(client=client, use_for_tracing=False)
    set_default_openai_api("chat_completions")
    set_tracing_disabled(True)

    return OpenAIChatCompletionsModel(model=config.model, openai_client=client)
