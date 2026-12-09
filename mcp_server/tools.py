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


def cancel_purchase_order(order_id, approval_id):
    return _call("POST", "/purchase_orders/%s/cancel" % order_id, {"approval_id": approval_id})


from tool_registry import mcp_tools

TOOL_DEFS = mcp_tools()

FUNCS = {
    "list_alerts": list_alerts, "get_inventory": get_inventory, "get_supplier": get_supplier,
    "get_price": get_price, "list_orders": list_orders, "create_purchase_order": create_purchase_order,
    "cancel_purchase_order": cancel_purchase_order,
}
