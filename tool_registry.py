"""Single source of truth for agent tools (OpenAI schema + MCP schema + guards)."""

WRITE_STATES = {"EXECUTING", "RECONCILING"}


def _t(description, parameters, side_effect="read", requires_approval=False,
       allowed_states=None, remote=True):
    return {"description": description, "parameters": parameters,
            "side_effect": side_effect, "requires_approval": requires_approval,
            "allowed_states": allowed_states or {"*"}, "remote": remote}


TOOLS = {
    # ---- ERP tools (served over MCP) ----
    "list_alerts": _t("List parts whose projected stock (on-hand + open orders) is below safety stock.",
                      {"type": "object", "properties": {}}),
    "get_inventory": _t("Inventory rows for one part, including on-hand and on-order quantities.",
                        {"type": "object", "properties": {"part_id": {"type": "string"}},
                         "required": ["part_id"]}),
    "get_supplier": _t("Supplier profile: name, status, rating, lead time.",
                       {"type": "object", "properties": {"supplier_id": {"type": "string"}},
                        "required": ["supplier_id"]}),
    "get_price": _t("Unit price for a part from a supplier.",
                    {"type": "object", "properties": {"part_id": {"type": "string"},
                                                      "supplier_id": {"type": "string"}},
                     "required": ["part_id", "supplier_id"]}),
    "list_orders": _t("List purchase orders (id, part, supplier, qty, status).",
                      {"type": "object", "properties": {}}),
    "create_purchase_order": _t("Create a purchase order. Requires an approval_id; the same approval_id never creates a second order.",
                                {"type": "object", "properties": {
                                    "part_id": {"type": "string"}, "supplier_id": {"type": "string"},
                                    "qty": {"type": "integer"}, "approval_id": {"type": "string"}},
                                 "required": ["part_id", "supplier_id", "qty", "approval_id"]},
                                side_effect="write", requires_approval=True, allowed_states=WRITE_STATES),
    "cancel_purchase_order": _t("Cancel a created purchase order. Requires an approved approval_id.",
                                {"type": "object", "properties": {
                                    "order_id": {"type": "integer"}, "approval_id": {"type": "string"}},
                                 "required": ["order_id", "approval_id"]},
                                side_effect="write", requires_approval=True, allowed_states=WRITE_STATES),
    # ---- orchestration tools (local) ----
    "request_approval": _t("Request human approval before a write. Returns an approval_id and pauses the run.",
                           {"type": "object", "properties": {
                               "purpose": {"type": "string"}, "summary": {"type": "string"},
                               "payload": {"type": "object"}}, "required": ["purpose", "summary"]},
                           remote=False),
    "submit_plan": _t("Submit a batch purchase plan for one approval. items: [{part_id,supplier_id,qty,unit_price}]; total_cost must equal sum(qty*unit_price).",
                      {"type": "object", "properties": {
                          "summary": {"type": "string"},
                          "items": {"type": "array", "items": {"type": "object", "properties": {
                              "part_id": {"type": "string"}, "supplier_id": {"type": "string"},
                              "qty": {"type": "integer"}, "unit_price": {"type": "number"}},
                              "required": ["part_id", "supplier_id", "qty", "unit_price"]}},
                          "total_cost": {"type": "number"}},
                       "required": ["summary", "items", "total_cost"]},
                      side_effect="write", remote=False),
    "execute_plan": _t("Execute the approved batch plan. Requires the approval_id returned by submit_plan.",
                       {"type": "object", "properties": {"approval_id": {"type": "string"}},
                        "required": ["approval_id"]},
                       side_effect="write", requires_approval=True, allowed_states=WRITE_STATES, remote=False),
    "remember": _t("Store a fact or preference. scope=session lasts this conversation; scope=global persists across sessions.",
                   {"type": "object", "properties": {
                       "key": {"type": "string"}, "value": {"type": "string"},
                       "scope": {"type": "string", "enum": ["session", "global"]}},
                    "required": ["key", "value"]}, side_effect="write", remote=False),
    "recall": _t("Read stored facts/preferences. Omit key to list all.",
                 {"type": "object", "properties": {"key": {"type": "string"}}}, remote=False),
    "ask_user": _t("Ask the human for missing required information, then pause the run.",
                   {"type": "object", "properties": {"question": {"type": "string"}},
                    "required": ["question"]}, remote=False),
    "finish": _t("Finish with a concise answer.",
                 {"type": "object", "properties": {"answer": {"type": "string"}},
                  "required": ["answer"]}, remote=False),
}


class ToolError(Exception):
    pass


def openai_tools():
    return [{"type": "function", "function": {
        "name": name, "description": spec["description"], "parameters": spec["parameters"]}}
        for name, spec in TOOLS.items()]


def mcp_tools():
    out = []
    for name, spec in TOOLS.items():
        if not spec["remote"]:
            continue
        out.append({"name": name, "description": spec["description"],
                    "annotations": {"readOnlyHint": spec["side_effect"] == "read",
                                    "destructiveHint": name == "cancel_purchase_order"},
                    "inputSchema": spec["parameters"]})
    return out


def guard(name, state, args):
    spec = TOOLS.get(name)
    if not spec:
        raise ToolError("unknown tool: %s" % name)
    if spec["requires_approval"] and not args.get("approval_id"):
        raise ToolError("%s requires an approval_id" % name)
    allowed = spec["allowed_states"]
    if "*" not in allowed and state not in allowed:
        raise ToolError("%s is not allowed in state %s; approval/execution flow required" % (name, state))
    return spec
