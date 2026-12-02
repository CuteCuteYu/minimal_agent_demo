"""一个不会自己退出的常驻任务，用来演示“持续任务在被打断时停止进程”。

用法：

    python service_task.py              # 每 2 秒写一行心跳
    python service_task.py --interval 1

它只往 stdout 写心跳；在 demo 里由 ``start_task`` 启动，日志落在
``workspace/tasks/task-NN.log``。Ctrl+C、``/stop`` 或进程退出时会被结束。
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys
import time


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="常驻任务：定时输出心跳，直到被停止")
    parser.add_argument("--interval", type=float, default=2.0, help="心跳间隔秒数")
    parser.add_argument("--label", default="service", help="日志前缀")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    interval = max(0.2, args.interval)

    print(f"[{args.label}] 启动：每 {interval:g} 秒一次心跳", flush=True)
    beat = 0
    try:
        while True:
            beat += 1
            print(
                f"[{args.label}] heartbeat {beat:04d} {dt.datetime.now():%Y-%m-%d %H:%M:%S}",
                flush=True,
            )
            time.sleep(interval)
    except KeyboardInterrupt:
        print(f"[{args.label}] 收到 Ctrl+C，心跳 {beat} 次后退出", flush=True)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
