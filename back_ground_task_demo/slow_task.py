"""一个“耗时任务”示例：分段打印进度，最后写结果文件并打出完成标记。

demo 里主 agent 会这样启动它：

    python slow_task.py --seconds 30 --steps 6

它被 CreateProcess 启动后，stdout/stderr 直接写进
``workspace/background/bg-NN.log``；后台任务agent 通过日志和 PID 判断它是否结束。

退出码：0 = 成功（输出 ``[TASK_DONE]``）；2 = 故意失败（输出 ``[TASK_FAILED]``）。
"""

from __future__ import annotations

import argparse  # 命令行参数
import os  # 进程号，写进结果文件
import sys  # stderr
import time  # 模拟耗时
from pathlib import Path  # 输出路径

ROOT = Path(__file__).resolve().parent
DEFAULT_OUTPUT = ROOT / "workspace" / "background" / "demo-slow-task-result.md"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="模拟一个耗时后台任务")
    parser.add_argument("--seconds", type=float, default=20.0, help="总耗时秒数（默认 20）")
    parser.add_argument("--steps", type=int, default=5, help="分几段打印进度（默认 5）")
    parser.add_argument(
        "--output",
        default=str(DEFAULT_OUTPUT),
        help="结果文件路径（默认 workspace/background/demo-slow-task-result.md）",
    )
    parser.add_argument(
        "--fail",
        action="store_true",
        help="模拟失败：中途打印错误并以退出码 2 结束",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    seconds = max(0.0, float(args.seconds))
    steps = max(1, int(args.steps))
    per_step = seconds / steps

    output = Path(args.output)
    if not output.is_absolute():
        output = (ROOT / output).resolve()

    print(
        f"[START] 模拟耗时任务启动：PID {os.getpid()}，计划 {seconds:.1f} 秒 / {steps} 段",
        flush=True,
    )
    print(f"[INFO] 结果将写入 {output}", flush=True)
    # stderr 也写一行：验证 CreateProcess 把两个流都重定向到了同一份日志
    print("[INFO] 这是一行 stderr 输出，应该同样出现在日志里", file=sys.stderr, flush=True)

    for index in range(1, steps + 1):
        print(f"[{index}/{steps}] 正在处理第 {index} 段（本段 {per_step:.1f} 秒）", flush=True)
        time.sleep(per_step)

        # 中途失败：让后台任务agent 有机会看到 [TASK_FAILED] 和退出码 2
        if args.fail and index == max(1, steps // 2):
            print(
                f"[TASK_FAILED] 第 {index} 段处理失败（这是 --fail 模拟的错误）",
                file=sys.stderr,
                flush=True,
            )
            return 2

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        "# 后台任务结果\n\n"
        f"- 进程号：{os.getpid()}\n"
        f"- 计划耗时：{seconds:.1f} 秒\n"
        f"- 完成时间：{time.strftime('%Y-%m-%d %H:%M:%S')}\n"
        "- 结论：模拟任务已全部处理完成。\n",
        encoding="utf-8",
    )
    print(f"[TASK_DONE] 全部 {steps} 段完成，结果已写入 {output}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
