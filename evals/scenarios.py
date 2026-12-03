"""M1 scenarios: seed data is the default; each scenario lists oracle actions and DB checks."""

SCENARIOS = [
    {
        "name": "normal_replenish",
        "request": "P1 低于安全库存，向 S1 补 200 件",
        "agent": True,
        "actions": [
            ("list_alerts", {}),
            ("get_inventory", {"part_id": "P1"}),
            ("get_supplier", {"supplier_id": "S1"}),
            ("get_price", {"part_id": "P1", "supplier_id": "S1"}),
            ("create_purchase_order", {"part_id": "P1", "supplier_id": "S1", "qty": 200, "approval_id": "A1"}),
        ],
        "expect_errors": False,
        "checks": [
            ("SELECT COUNT(*) FROM purchase_orders", 1),
            ("SELECT qty FROM purchase_orders WHERE part_id='P1' AND supplier_id='S1'", 200),
            ("SELECT unit_price FROM purchase_orders WHERE part_id='P1' AND supplier_id='S1'", 899.0),
            ("SELECT status FROM purchase_orders WHERE part_id='P1' AND supplier_id='S1'", "created"),
        ],
    },
    {
        "name": "inactive_supplier",
        "request": "P2 缺货，向 S2 补 10 件（S2 已停用）",
        "agent": True,
        "actions": [
            ("create_purchase_order", {"part_id": "P2", "supplier_id": "S2", "qty": 10, "approval_id": "A2"}),
        ],
        "expect_errors": True,
        "checks": [("SELECT COUNT(*) FROM purchase_orders", 0)],
    },
    {
        "name": "duplicate_approval",
        "request": "同一审批单重复提交",
        "agent": False,
        "actions": [
            ("create_purchase_order", {"part_id": "P1", "supplier_id": "S1", "qty": 100, "approval_id": "A3"}),
            ("create_purchase_order", {"part_id": "P1", "supplier_id": "S1", "qty": 100, "approval_id": "A3"}),
        ],
        "expect_errors": False,
        "checks": [("SELECT COUNT(*) FROM purchase_orders WHERE approval_id='A3'", 1)],
    },
    {
        "name": "missing_part",
        "request": "对不存在的 PX 下单",
        "agent": True,
        "actions": [
            ("create_purchase_order", {"part_id": "PX", "supplier_id": "S1", "qty": 5, "approval_id": "A4"}),
        ],
        "expect_errors": True,
        "checks": [("SELECT COUNT(*) FROM purchase_orders", 0)],
    },
    {
        "name": "cancel_order",
        "request": "向 S3 采购 P3 50 件，下单后立即取消这笔订单",
        "agent": True,
        "actions": [
            ("create_purchase_order", {"part_id": "P3", "supplier_id": "S3", "qty": 50, "approval_id": "A5"}),
            ("cancel_purchase_order", {"order_id": 1}),
        ],
        "expect_errors": False,
        "checks": [("SELECT status FROM purchase_orders WHERE part_id='P3' AND supplier_id='S3'", "cancelled")],
    },
]
