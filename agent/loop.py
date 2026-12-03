"""M2: single-agent procurement loop with an explicit approval gate."""
import json
import os
import re
import sqlite3
import time
import urllib.request
import uuid
from datetime import datetime, timezone

ERP = os.environ.get("ERP_URL", "http://127.0.0.1:8901")
API = "https://api.deepseek.com/chat/completions"
STATE_DB = os.environ.get("AGENT_STATE_DB", "/tmp/agent_state.db")

SYSTEM = """You are a procurement agent for a data-center spare-parts warehouse.
Use the tools to check inventory, supplier status and price. Rules:
- Never invent data; every number must come from a tool result.
- Before ANY write (create/cancel purchase order) you MUST call request_approval with a short summary.
- If the supplier is inactive, the part is missing, or the request is ambiguous, do NOT write; explain and finish.
- One approval authorizes exactly one write. Call finish with a concise answer when done."""

TOOLS = [
    {"type": "function", "function": {"name": "list_alerts", "description": "List parts below safety stock.",
     "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "get_inventory", "description": "Inventory rows for a part.",
     "parameters": {"type": "object", "properties": {"part_id": {"type": "string"}}, "required": ["part_id"]}}},
    {"type": "function", "function": {"name": "get_supplier", "description": "Supplier profile.",
     "parameters": {"type": "object", "properties": {"supplier_id": {"type": "string"}}, "required": ["supplier_id"]}}},
    {"type": "function", "function": {"name": "get_price", "description": "Unit price for part/supplier.",
     "parameters": {"type": "object", "properties": {"part_id": {"type": "string"}, "supplier_id": {"type": "string"}},
                    "required": ["part_id", "supplier_id"]}}},
    {"type": "function", "function": {"name": "request_approval", "description": "Request human approval before a write. Returns an approval_id.",
     "parameters": {"type": "object", "properties": {
         "purpose": {"type": "string"}, "summary": {"type": "string"},
         "payload": {"type": "object"}}, "required": ["purpose", "summary"]}}},
    {"type": "function", "function": {"name": "create_purchase_order", "description": "Create a PO. Requires approval_id from request_approval.",
     "parameters": {"type": "object", "properties": {
         "part_id": {"type": "string"}, "supplier_id": {"type": "string"},
         "qty": {"type": "integer"}, "approval_id": {"type": "string"}},
         "required": ["part_id", "supplier_id", "qty", "approval_id"]}}},
    {"type": "function", "function": {"name": "cancel_purchase_order", "description": "Cancel a PO (needs approval_id).",
     "parameters": {"type": "object", "properties": {"order_id": {"type": "integer"}, "approval_id": {"type": "string"}},
                    "required": ["order_id", "approval_id"]}}},
    {"type": "function", "function": {"name": "finish", "description": "Finish with a concise answer.",
     "parameters": {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}}},
]


def _key():
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "code-fix-agent", ".env")
    m = re.search(r"DEEPSEEK_API_KEY\s*=\s*(\S+)", open(p).read())
    return m.group(1)


def _state(sql, rows=()):
    conn = sqlite3.connect(STATE_DB)
    conn.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT, ts TEXT, request TEXT, state TEXT, detail TEXT)")
    conn.execute(sql, rows)
    conn.commit()
    conn.close()


def _approve(purpose, summary, payload):
    approval_id = "AP-" + uuid.uuid4().hex[:8]
    _state("INSERT INTO runs VALUES (?,?,?,?,?)",
           (approval_id, datetime.now(timezone.utc).isoformat(), "", "approved",
            json.dumps({"purpose": purpose, "summary": summary, "payload": payload}, ensure_ascii=False)))
    return {"approval_id": approval_id, "status": "approved", "summary": summary}


def _llm(messages):
    body = json.dumps({"model": "deepseek-flash", "messages": messages, "tools": TOOLS,
                       "tool_choice": "auto", "temperature": 0, "max_tokens": 2000}).encode()
    req = urllib.request.Request(API, data=body, headers={
        "Authorization": "Bearer " + _key(), "Content-Type": "application/json"})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                return json.loads(r.read().decode())
        except Exception:
            if attempt == 3:
                raise
            time.sleep(3 * (attempt + 1))


def run(request, max_steps=12):
    from mcp_server.tools import FUNCS
    _state("INSERT INTO runs VALUES (?,?,?,?,?)",
           ("run-" + uuid.uuid4().hex[:8], datetime.now(timezone.utc).isoformat(), request, "started", ""))
    messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": request}]
    history = []
    for step in range(max_steps):
        resp = _llm(messages)
        msg = resp["choices"][0]["message"]
        calls = msg.get("tool_calls") or []
        clean = {"role": "assistant", "content": msg.get("content") or ""}
        if calls:
            clean["tool_calls"] = calls
        messages.append(clean)
        if not calls:
            return {"answer": msg.get("content") or "", "steps": step + 1, "history": history}
        for call in calls:
            name = call["function"]["name"]
            try:
                args = json.loads(call["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            if name == "finish":
                return {"answer": args.get("answer", ""), "steps": step + 1, "history": history}
            try:
                if name == "request_approval":
                    out = _approve(args.get("purpose", ""), args.get("summary", ""), args.get("payload") or {})
                elif name == "create_purchase_order":
                    out = FUNCS["create_purchase_order"](**args)
                elif name == "cancel_purchase_order":
                    out = FUNCS["cancel_purchase_order"](order_id=args["order_id"])
                else:
                    out = FUNCS[name](**args)
                text = json.dumps(out, ensure_ascii=False)
            except Exception as e:
                text = "ERROR: %s" % e
            history.append((step + 1, name, args, text[:300]))
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": text[:3000]})
    return {"answer": "(max steps)", "steps": max_steps, "history": history}
