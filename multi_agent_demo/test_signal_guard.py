"""验证失败路径：研究 agent 不发结束信号 → 本轮判失败 → 自动重开一轮 → 仍失败则退出码 2。

======================= 为什么需要这个测试 =======================

“结束只看信号”这条语义最容易被悄悄破坏：只要某处把 ``Runner.run`` 的返回
当成结束，程序就会在模型漏调工具时继续往下跑，产出一份缺内容却看起来成功的报告。
这种 bug 不会抛异常，只会让结果变差，所以必须用端到端测试钉住。

做法：把 ``demo.build_researcher`` 换成一个“什么都不做”的假研究员，
其余流程（轮询、队列、判定、重开、退出码）完全走真实代码。

运行：uv run python test_signal_guard.py
"""

from __future__ import annotations

import asyncio  # 直接调用 demo.run() 这个协程
import contextlib  # 临时重定向 stdout，把整轮日志抓进内存做断言
import io  # 内存里的“假终端”
from pathlib import Path  # 定位测试专用目录

import main as demo  # 被测模块；直接改它的模块级变量来注入测试用路径与假研究员
from agents import Agent


def fake_researcher(side: str, model, signals) -> Agent:
    """假研究员：不调用任何工具，因此既不会写文件，也不会发结束信号。

    它的签名必须与 ``main.build_researcher`` 一致，才能无缝替换。
    ``signals`` 参数故意不用——这正是测试要复现的“漏发信号”场景。
    """
    return Agent(
        name=f"假研究员{side.upper()}",
        model=model,
        instructions="不要调用任何工具，直接回复“完成”。",
    )


def main() -> None:
    # ---- 1. 把工作区指到测试专用目录，避免污染正式 workspace ----
    root = Path(__file__).resolve().parent / "workspace_guard_test"
    demo.WORKSPACE = root
    demo.RESEARCH_DIRS = {"a": root / "research_a", "b": root / "research_b"}
    demo.SUMMARY_DIR = root / "summary"

    # 只跑两轮：验证“失败 → 重开 → 再失败 → 放弃”的完整链路，同时控制耗时
    demo.MAX_ROUNDS = 2

    # 注入假研究员（模块级函数在 run_round 里是运行时查全局，所以能生效）
    demo.build_researcher = fake_researcher

    # ---- 2. 跑真实的主流程，把输出抓进内存 ----
    output = io.StringIO()
    code = None
    with contextlib.redirect_stdout(output):
        try:
            asyncio.run(demo.run())
        except SystemExit as exc:
            # 预期在这里收到退出码；run() 用 SystemExit 表示“整轮彻底失败”
            code = exc.code
    log = output.getvalue()

    # ---- 3. 断言：失败必须被判出来，且不能假装产出结果 ----
    assert code == 2, f"预期退出码 2，实际 {code}"
    assert log.count("第 1 轮失败") == 1, "第一轮应判失败"
    assert "重开第 2 轮" in log, "第一轮失败后应重开一轮"
    assert log.count("第 2 轮失败") == 1, "第二轮也应判失败"
    # 最关键的一条：失败时绝不能打印总体结果——那意味着“假成功”
    assert "=== 总体结果 ===" not in log, "失败时不应产出总体结果"

    print("测试通过：缺信号 → 判失败 → 重开一轮 → 再失败 → 退出码 2，且没有产出总体结果")


if __name__ == "__main__":
    main()
