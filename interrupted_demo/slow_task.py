"""一个会持续若干秒、每秒打印一行的慢任务，专门用来演示“执行中被打断”。

用法：

    python slow_task.py            # 默认 120 秒
    python slow_task.py 30         # 只跑 30 秒
    python slow_task.py 30 --label demo

它不写任何重要数据；被 Ctrl+C 或 kill 掉时最多丢掉最后一行日志。
"""

from __future__ import annotations

import argparse
import sys
import time


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="慢任务：每秒输出一行，持续 N 秒")
    parser.add_argument("seconds", nargs="?", type=float, default=120.0, help="持续秒数")
    parser.add_argument("--interval", type=float, default=1.0, help="输出间隔秒数")
    parser.add_argument("--label", default="slow-task", help="日志前缀")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    seconds = max(0.0, args.seconds)
    interval = max(0.1, args.interval)

    print(f"[{args.label}] 开始：持续 {seconds:g} 秒，每 {interval:g} 秒一行", flush=True)
    deadline = time.monotonic() + seconds
    tick = 0
    try:
        while time.monotonic() < deadline:
            tick += 1
            remaining = max(0.0, deadline - time.monotonic())
            print(
                f"[{args.label}] tick {tick:03d}，剩余 {remaining:5.1f} 秒",
                flush=True,
            )
            time.sleep(min(interval, remaining))
    except KeyboardInterrupt:
        print(f"[{args.label}] 收到 Ctrl+C，第 {tick} 个 tick 后退出", flush=True)
        return 130

    print(f"[{args.label}] 完成：共 {tick} 个 tick", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
