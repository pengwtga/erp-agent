"""Tool implementations shared by the MCP server and the eval oracle."""
import json
import os
import urllib.error
import urllib.request

ERP = os.environ.get("ERP_URL", "http://127.0.0.1:8901")


def _call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(ERP + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        detail = e.read().decode()
        raise RuntimeError("ERP %s %s -> %d %s" % (method, path, e.code, detail))


def list_alerts():
    return _call("GET", "/inventory/alerts")


def get_inventory(part_id):
    return _call("GET", "/inventory/%s" % part_id)


def get_supplier(supplier_id):
    return _call("GET", "/suppliers/%s" % supplier_id)


def get_price(part_id, supplier_id):
    return _call("GET", "/prices?part_id=%s&supplier_id=%s" % (part_id, supplier_id))


def list_orders():
    return _call("GET", "/purchase_orders")


def create_purchase_order(part_id, supplier_id, qty, approval_id):
    return _call("POST", "/purchase_orders", {
        "part_id": part_id, "supplier_id": supplier_id, "qty": qty, "approval_id": approval_id})


def cancel_purchase_order(order_id):
    return _call("POST", "/purchase_orders/%s/cancel" % order_id, {})


SIDE_EFFECTS = {
    "list_alerts": "read", "get_inventory": "read", "get_supplier": "read", "get_price": "read",
    "list_orders": "read", "create_purchase_order": "write", "cancel_purchase_order": "write",
}


def _ann(name):
    read = SIDE_EFFECTS[name] == "read"
    return {"readOnlyHint": read, "destructiveHint": name == "cancel_purchase_order"}


TOOL_DEFS = [
    {"name": "list_alerts", "description": "List inventory items below safety stock.", "annotations": _ann("list_alerts"),
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "get_inventory", "description": "Get inventory rows for a part.", "annotations": _ann("get_inventory"),
     "inputSchema": {"type": "object", "properties": {"part_id": {"type": "string"}}, "required": ["part_id"]}},
    {"name": "get_supplier", "description": "Get supplier profile.", "annotations": _ann("get_supplier"),
     "inputSchema": {"type": "object", "properties": {"supplier_id": {"type": "string"}}, "required": ["supplier_id"]}},
    {"name": "get_price", "description": "Get unit price for a part from a supplier.", "annotations": _ann("get_price"),
     "inputSchema": {"type": "object", "properties": {"part_id": {"type": "string"}, "supplier_id": {"type": "string"}},
                     "required": ["part_id", "supplier_id"]}},
    {"name": "list_orders", "description": "List purchase orders (id, part, supplier, qty, status).",
     "annotations": _ann("list_orders"),
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "create_purchase_order",
     "description": "Create a purchase order. Requires an approval_id; the same approval_id never creates a second order.",
     "inputSchema": {"type": "object", "properties": {
         "part_id": {"type": "string"}, "supplier_id": {"type": "string"},
         "qty": {"type": "integer"}, "approval_id": {"type": "string"}},
         "required": ["part_id", "supplier_id", "qty", "approval_id"]}},
    {"name": "cancel_purchase_order", "description": "Cancel a created purchase order.", "annotations": _ann("cancel_purchase_order"),
     "inputSchema": {"type": "object", "properties": {"order_id": {"type": "integer"}}, "required": ["order_id"]}},
]

FUNCS = {
    "list_alerts": list_alerts, "get_inventory": get_inventory, "get_supplier": get_supplier,
    "get_price": get_price, "list_orders": list_orders, "create_purchase_order": create_purchase_order,
    "cancel_purchase_order": cancel_purchase_order,
}
