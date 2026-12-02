"""demo_server.py：一个自带数据的本地 MCP server（stdio 传输）。

它和 agent 是**两个进程**：

    main.py 进程  ── stdin/stdout（每行一条 JSON-RPC）──  demo_server.py 进程

所以 main.py 里没有一行订单查询代码——工具全在这里。想换数据源、换工具，
要么改这个文件，要么在 mcp.json 里换成别的 server，agent 代码都不用动。

单独运行它没有可见输出（它在等 stdin 上的 JSON-RPC 请求）；它的日志走 stderr。
"""

from __future__ import annotations

import os  # server_time 用 pid 证明「工具确实跑在另一个进程里」
from datetime import datetime  # 同上
from typing import Any

from mcp.server.mcpserver import MCPServer

# 假数据：demo 不接数据库，保证结果可复现。
# 真实项目里这里换成 ORM / HTTP 调用即可，对 agent 侧没有任何影响。
ORDERS: dict[str, dict[str, Any]] = {
    "A1001": {
        "customer": "张伟",
        "status": "shipped",
        "placed_at": "2025-11-28",
        "items": [{"name": "机械键盘", "qty": 2, "unit_price": 499.0}],
    },
    "A1002": {
        "customer": "李娜",
        "status": "paid",
        "placed_at": "2025-11-30",
        "items": [{"name": "27 寸显示器", "qty": 1, "unit_price": 1299.0}],
    },
    "A1003": {
        "customer": "王强",
        "status": "shipped",
        "placed_at": "2025-12-01",
        "items": [
            {"name": "无线鼠标", "qty": 3, "unit_price": 129.0},
            {"name": "鼠标垫", "qty": 3, "unit_price": 39.0},
        ],
    },
    "A1004": {
        "customer": "陈静",
        "status": "delivered",
        "placed_at": "2025-11-20",
        "items": [{"name": "降噪耳机", "qty": 1, "unit_price": 899.0}],
    },
}

STATUS_LABELS = {
    "pending": "待付款",
    "paid": "已付款",
    "shipped": "已发货",
    "delivered": "已签收",
}

# log_level="WARNING"：server 进程的日志会转发到 agent 的 stderr，
# INFO 级别会把每次请求都打出来，demo 里没必要。
server = MCPServer(
    name="orders",
    version="1.0.0",
    instructions="演示用的订单数据服务，提供订单查询能力。",
    log_level="WARNING",
)


def _total(order: dict[str, Any]) -> float:
    """订单总价 = 各项数量 × 单价之和。"""
    return round(sum(item["qty"] * item["unit_price"] for item in order["items"]), 2)


def _brief(order_id: str, order: dict[str, Any]) -> dict[str, Any]:
    """列表里只返回摘要字段，避免一次塞给模型太多内容。"""
    return {
        "order_id": order_id,
        "customer": order["customer"],
        "status": order["status"],
        "status_label": STATUS_LABELS.get(order["status"], order["status"]),
        "total": _total(order),
    }


# ============================================================
# 工具：函数名 → 工具名，docstring → 工具描述，
# 类型注解 → 参数 JSON Schema（模型靠这些决定调哪个、怎么填参）
# ============================================================


@server.tool()
def list_orders(status: str = "") -> list[dict[str, Any]]:
    """按状态列出订单，只返回摘要（订单号、客户、状态、总价）。

    Args:
        status: 状态过滤，可选 pending / paid / shipped / delivered，留空表示全部。
    """
    wanted = status.strip()
    if not wanted:
        return [_brief(order_id, order) for order_id, order in ORDERS.items()]

    matched = [
        _brief(order_id, order)
        for order_id, order in ORDERS.items()
        if order["status"] == wanted.lower() or STATUS_LABELS.get(order["status"]) == wanted
    ]
    if not matched:
        raise ValueError(f"没有状态为 {wanted!r} 的订单；可用状态：{', '.join(STATUS_LABELS)}")
    return matched


@server.tool()
def get_order(order_id: str) -> dict[str, Any]:
    """查询单个订单的完整信息，含商品明细与总价。

    Args:
        order_id: 订单号，例如 A1001。
    """
    key = order_id.strip().upper()
    order = ORDERS.get(key)
    if order is None:
        raise ValueError(f"没有订单 {order_id!r}；现有订单：{', '.join(ORDERS)}")

    return {
        **_brief(key, order),
        "placed_at": order["placed_at"],
        "items": order["items"],
    }


@server.tool()
def server_time() -> dict[str, Any]:
    """返回 server 进程当前的本地时间与进程号（用来确认工具跑在独立进程里）。"""
    now = datetime.now().astimezone()
    return {
        "iso": now.isoformat(timespec="seconds"),
        "pid": os.getpid(),
    }


if __name__ == "__main__":
    # 默认 transport="stdio"：从 stdin 读请求、往 stdout 写响应。
    # 注意：这个进程的 stdout 是协议通道，任何 print() 都会破坏协议。
    server.run()
