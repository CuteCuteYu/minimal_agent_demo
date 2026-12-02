"""统一的时间线日志：主循环、后台任务、监控 agent 共用一套前缀。

单独抽一个模块，是因为这个 demo 至少有三个会同时写日志的角色：

* 主 agent / 编排层（main.py）；
* 后台任务管理器（background.py）；
* 每个后台任务各自的监控 agent（background.py 里创建）。

如果各自实现一份 ``print``，时间戳起点不同，读日志时对不上“谁先谁后”。
``T0`` 在进程启动时固定，所有 ``[t=xx.xs]`` 都相对它。
"""

from __future__ import annotations

import time  # 单调时钟：不受系统时间调整影响

T0 = time.monotonic()


def stamp() -> str:
    """统一的日志时间戳前缀。"""
    return f"[t={time.monotonic() - T0:6.1f}s]"


def log(role: str, message: str) -> None:
    """带角色名的时间线日志；flush 保证被管道/IDE 捕获时也能实时看到。"""
    print(f"{stamp()} [{role}] {message}", flush=True)
