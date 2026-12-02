"""纯函数测试（不调用模型）：变化检测、1 MB 读写上限、单实例锁、轮次失败判定。

======================= 为什么单独有一份 =======================

这些逻辑决定了“内容会不会悄悄丢”，但它们藏在工具函数里，端到端跑一遍也未必看得出来
（比如同一文件被改写后没重新总结，最终报告只是少一段话而已）。
所以把它们抽出来做纯函数测试：不连模型、1 秒跑完，改坏了立刻红。

运行：uv run python test_units.py
"""

from __future__ import annotations

from pathlib import Path  # 测试目录路径

import main as demo  # 被测模块；通过改它的模块级路径变量把工作区指到测试目录

# 测试专用工作区：不碰正式的 workspace/，跑完可以直接删
ROOT = Path(__file__).resolve().parent / "workspace_unit_test"


def _setup() -> None:
    """把 demo 的路径全局变量指向测试目录，并清空重建。

    这些变量在 main 里都是模块级全局，函数在运行时会重新查一次，
    所以这里赋值能直接生效——这也是不用 monkeypatch 库的原因。
    """
    demo.WORKSPACE = ROOT
    demo.RESEARCH_DIRS = {"a": ROOT / "research_a", "b": ROOT / "research_b"}
    demo.SUMMARY_DIR = ROOT / "summary"
    demo.reset_workspace()


def test_detection() -> None:
    """文件变化检测：新增、改写、删除都要被发现，改写的 token 必须变化。"""
    # 基线：空目录，快照之间不应有任何差异
    baseline = demo.snapshot()
    assert demo.diff(baseline, demo.snapshot()) == []

    # 新增一份文件
    target = demo.RESEARCH_DIRS["a"] / "01_overview.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("第一版\n", encoding="utf-8")

    mid = demo.snapshot()
    added = demo.diff(baseline, mid)
    assert len(added) == 1 and added[0].kind == "新增", added
    first_token = added[0].token  # 记下这一版的去重指纹

    # 同一文件改写：数量不变，但必须被发现，且 token 变化（否则不会重新总结）
    before_counts = demo.counts(mid)
    target.write_text("第二版，内容更长一些，确保文件大小一定发生变化。\n", encoding="utf-8")
    after = demo.snapshot()
    updated = demo.diff(mid, after)

    # 这条断言专门防“只看文件数量”的实现：数量没变，但内容变了
    assert demo.counts(after) == before_counts, "改写不应改变文件数量"
    assert len(updated) == 1 and updated[0].kind == "改写", updated
    assert updated[0].token != first_token, "改写后的 token 必须变化"

    # 删除：不进总结，但要能被单独识别出来打日志
    target.unlink()
    assert demo.removed_files(after, demo.snapshot()) == ["a/01_overview.md"]
    print("  检测：新增 / 改写 / 删除 / token 变化 全部通过")


def test_read_cap() -> None:
    """读取上限：超过 1 MB 截断并给 offset，续读能拿全，非法参数要明确报错。"""
    folder = demo.RESEARCH_DIRS["a"]
    folder.mkdir(parents=True, exist_ok=True)

    # 造一个比上限多 200 KB 的文件（1.2 MB）
    big = folder / "big.md"
    big.write_text("x" * (demo.MAX_FILE_BYTES + 200_000), encoding="utf-8")

    head = demo._read_research_file("a", "big.md")
    assert "内容已截断" in head, "超过 1 MB 必须截断并提示"
    assert f"offset={demo.MAX_FILE_BYTES}" in head, "截断提示要给出下一页 offset"
    # 返回体不能远超上限（多出来的只是那句提示文字）
    assert len(head.encode()) <= demo.MAX_FILE_BYTES + 300

    # 用提示里的 offset 续读：应该正好拿到剩下的 200 KB，且不再截断
    tail = demo._read_research_file("a", "big.md", offset=demo.MAX_FILE_BYTES)
    assert "内容已截断" not in tail and len(tail) == 200_000, "续读应拿到剩余内容"

    # 四类非法输入都要给出“读取失败”，而不是抛异常或返回空串
    assert "读取失败" in demo._read_research_file("a", "big.md", offset=10**9)
    assert "读取失败" in demo._read_research_file("a", "big.md", offset=-1)
    assert "读取失败" in demo._read_research_file("a", "nope.md")
    assert "读取失败" in demo._read_research_file("c", "big.md")
    print("  读取：1 MB 截断 / 分段续读 / 非法参数报错 全部通过")


def test_write_split() -> None:
    """写入分流：目标已超 1 MB 时改写新文件，未超限时原地覆盖。"""
    folder = demo.RESEARCH_DIRS["a"]

    # 造一个刚好超限的目标文件
    big = folder / "01_overview.md"
    big.write_text("x" * (demo.MAX_FILE_BYTES + 1), encoding="utf-8")

    resolved = demo.resolve_write_target(folder, "01_overview.md")
    assert resolved.name == "01_overview_part2.md", resolved.name

    # 小文件不应被分流：否则每次改动都会冒出一堆 _partN 文件
    small = folder / "02.md"
    small.write_text("ok", encoding="utf-8")
    assert demo.resolve_write_target(folder, "02.md") == small, "未超限的文件应原地覆盖"
    print("  写入：超限文件改写到 _part2 / 未超限原地覆盖 通过")


def test_round_problems() -> None:
    """轮次判定：缺信号要判失败；信号后仍写文件也要判失败。"""
    # setup 刚清过状态：两个方向都没发信号 → 一条问题
    assert len(demo.round_problems()) == 1, "两个方向都没信号应判失败"

    # 补上两个信号 → 本轮有效
    demo.SIGNALED.update({"a", "b"})
    assert demo.round_problems() == [], "两个方向都发过信号应通过"

    # 再加一次“信号后写文件”的违规 → 重新变成失败，并带上次数
    demo.VIOLATIONS["a"] = 2
    problems = demo.round_problems()
    assert len(problems) == 1 and "A×2" in problems[0], problems
    print("  判定：缺信号 / 信号后写文件 都会让本轮失败")


def test_single_instance() -> None:
    """单实例锁：第二个持有者被拒；释放后可以重新获取。"""
    lock = ROOT / "unit.lock"

    with demo.single_instance(lock):
        # 同一进程里再开一个句柄去锁同一字节：Windows/POSIX 都会拒绝，
        # 这正是“另一个进程在跑”时的真实行为
        try:
            with demo.single_instance(lock):
                raise AssertionError("第二个实例不应拿到锁")
        except SystemExit as exc:
            assert "已有另一个流水线实例" in str(exc)

    # 退出 with 后锁必须释放，否则下次启动会被自己挡住
    with demo.single_instance(lock):  # 释放后可再次获取
        pass
    print("  锁：第二个实例被拒 / 释放后可重入 通过")


def main() -> None:
    """依次执行全部用例；任何断言失败都会中断并打印堆栈。"""
    _setup()
    test_detection()
    test_read_cap()
    test_write_split()
    test_round_problems()
    test_single_instance()
    print("全部单元测试通过")


if __name__ == "__main__":
    main()
