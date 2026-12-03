"""M3: agent loop with a real approval interrupt/resume."""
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
BUDGET = float(os.environ.get("BUDGET", "100000"))

SYSTEM = """You are a procurement agent for a data-center spare-parts warehouse.
Use tools to check inventory, supplier status and price. Rules:
- Never invent data; every number must come from a tool result.
- Before ANY write (create/cancel purchase order) you MUST call request_approval.
- If the supplier is inactive, the part is missing, or the request is ambiguous, do NOT write; explain and finish.
- One approval authorizes exactly one write. Call finish with a concise answer when done.
- Only order parts whose inventory is below safety stock.
- A single order quantity must be between 1 and 1000; larger requests need to be split or refused.
- For a batch/multi-part request, call submit_plan with every item and the total cost; after approval call execute_plan once. Do not create orders one by one for a batch."""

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
    {"type": "function", "function": {"name": "request_approval", "description": "Request human approval before a write. Returns an approval_id and pauses the run.",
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
    {"type": "function", "function": {"name": "submit_plan",
     "description": "Submit a batch purchase plan for one approval. items: [{part_id,supplier_id,qty,unit_price}]; total_cost must equal sum(qty*unit_price).",
     "parameters": {"type": "object", "properties": {
         "summary": {"type": "string"},
         "items": {"type": "array", "items": {"type": "object", "properties": {
             "part_id": {"type": "string"}, "supplier_id": {"type": "string"},
             "qty": {"type": "integer"}, "unit_price": {"type": "number"}},
             "required": ["part_id", "supplier_id", "qty", "unit_price"]}},
         "total_cost": {"type": "number"}}, "required": ["summary", "items", "total_cost"]}}},
    {"type": "function", "function": {"name": "execute_plan",
     "description": "Execute the approved batch plan. Requires the approval_id returned by submit_plan.",
     "parameters": {"type": "object", "properties": {"approval_id": {"type": "string"}}, "required": ["approval_id"]}}},
    {"type": "function", "function": {"name": "finish", "description": "Finish with a concise answer.",
     "parameters": {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}}},
]


def _key():
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "code-fix-agent", ".env")
    m = re.search(r"DEEPSEEK_API_KEY\s*=\s*(\S+)", open(p).read())
    return m.group(1)


def _db():
    conn = sqlite3.connect(STATE_DB)
    conn.execute("CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, ts TEXT, request TEXT, state TEXT, messages TEXT, approval_id TEXT)")
    return conn


def _approve(purpose, summary, payload):
    approval_id = "AP-" + uuid.uuid4().hex[:8]
    conn = _db()
    conn.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?)",
                 (approval_id, datetime.now(timezone.utc).isoformat(), json.dumps({"purpose": purpose, "summary": summary, "payload": payload}, ensure_ascii=False),
                  "pending", "", approval_id))
    conn.commit(); conn.close()
    return {"approval_id": approval_id, "status": "pending", "summary": summary}


def _set_state(session_id, state):
    conn = _db()
    conn.execute("UPDATE sessions SET state = ? WHERE id = ?", (state, session_id))
    conn.commit(); conn.close()


def _reconcile(plan, results):
    detail = []
    for idx, item in enumerate(plan):
        r = results[idx]
        if not r.get("ok"):
            detail.append({"item": item, "status": "missing", "error": r.get("error")})
            continue
        order = r["order"]
        ok = (int(order.get("qty", -1)) == int(item["qty"])
              and abs(float(order.get("unit_price", -1)) - float(item["unit_price"])) < 1e-6
              and order.get("status") == "created")
        detail.append({"item": item, "order_id": order.get("id"),
                       "status": "ok" if ok else "mismatch"})
    return {"ok": all(d["status"] == "ok" for d in detail), "items": detail}


def _execute_plan(approval_id):
    from mcp_server.tools import FUNCS
    conn = _db()
    row = conn.execute("SELECT request, state FROM sessions WHERE id = ?", (approval_id,)).fetchone()
    conn.close()
    if not row:
        raise ValueError("plan not found: %s" % approval_id)
    payload = json.loads(row[0])["payload"]
    if row[1] != "approved":
        raise ValueError("plan not approved (state=%s)" % row[1])
    results = []
    for idx, item in enumerate(payload.get("plan") or []):
        try:
            out = FUNCS["create_purchase_order"](
                part_id=item["part_id"], supplier_id=item["supplier_id"],
                qty=int(item["qty"]), approval_id="%s-%d" % (approval_id, idx))
            results.append({"ok": True, "order": out})
        except Exception as e:
            results.append({"ok": False, "item": item, "error": str(e)})
    plan = payload.get("plan") or []
    return {"approval_id": approval_id, "executed": len(results),
            "failed": sum(1 for r in results if not r["ok"]), "results": results,
            "reconcile": _reconcile(plan, results)}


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


def _drive(messages, max_steps, session_id):
    from mcp_server.tools import FUNCS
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
            _set_state(session_id, "done")
            return {"status": "done", "answer": msg.get("content") or "", "steps": step + 1, "history": history}
        for idx, call in enumerate(calls):
            name = call["function"]["name"]
            try:
                args = json.loads(call["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            if name == "finish":
                _set_state(session_id, "done")
                return {"status": "done", "answer": args.get("answer", ""), "steps": step + 1, "history": history}
            if name == "submit_plan":
                items = args.get("items") or []
                total = sum(float(i["qty"]) * float(i["unit_price"]) for i in items)
                if not items:
                    text = "ERROR: empty plan"
                    messages.append({"role": "tool", "tool_call_id": call["id"], "content": text})
                    continue
                if total > BUDGET:
                    text = "ERROR: plan total %.2f exceeds budget %.2f" % (total, BUDGET)
                    messages.append({"role": "tool", "tool_call_id": call["id"], "content": text})
                    continue
                out = _approve("batch_purchase", args.get("summary", ""), {"plan": items, "total": total})
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps(out, ensure_ascii=False)})
                for extra in calls[idx + 1:]:
                    messages.append({"role": "tool", "tool_call_id": extra["id"], "content": "skipped: awaiting approval"})
                conn = _db()
                conn.execute("UPDATE sessions SET messages = ?, approval_id = ?, state = 'awaiting_approval' WHERE id = ?",
                             (json.dumps(messages, ensure_ascii=False), out["approval_id"], session_id))
                conn.commit(); conn.close()
                return {"status": "awaiting_approval", "approval_id": out["approval_id"],
                        "run_id": session_id, "history": history}
            if name == "execute_plan":
                try:
                    text = json.dumps(_execute_plan(args["approval_id"]), ensure_ascii=False)
                except Exception as e:
                    text = "ERROR: %s" % e
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": text[:3000]})
                history.append((step + 1, name, args, text[:300]))
                continue
            if name == "request_approval":
                out = _approve(args.get("purpose", ""), args.get("summary", ""), args.get("payload") or {})
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps(out, ensure_ascii=False)})
                for extra in calls[idx + 1:]:
                    messages.append({"role": "tool", "tool_call_id": extra["id"], "content": "skipped: awaiting approval"})
                conn = _db()
                conn.execute("UPDATE sessions SET messages = ?, approval_id = ?, state = 'awaiting_approval' WHERE id = ?",
                             (json.dumps(messages, ensure_ascii=False), out["approval_id"], session_id))
                conn.commit(); conn.close()
                return {"status": "awaiting_approval", "approval_id": out["approval_id"],
                        "run_id": session_id, "history": history}
            try:
                if name == "create_purchase_order":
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
    _set_state(session_id, "max_steps")
    return {"status": "max_steps", "answer": "(max steps)", "steps": max_steps, "history": history}


def run(request, max_steps=12):
    session_id = "run-" + uuid.uuid4().hex[:8]
    conn = _db()
    conn.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?)",
                 (session_id, datetime.now(timezone.utc).isoformat(), request, "started", "", ""))
    conn.commit(); conn.close()
    messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": request}]
    return _drive(messages, max_steps, session_id)


def resume(run_id, approved):
    conn = _db()
    row = conn.execute("SELECT messages, approval_id FROM sessions WHERE id = ?", (run_id,)).fetchone()
    conn.close()
    if not row:
        raise KeyError("run not found: %s" % run_id)
    messages = json.loads(row[0])
    approval_id = row[1]
    verdict = "approved" if approved else "rejected"
    conn = _db()
    conn.execute("UPDATE sessions SET state = ? WHERE id = ?", (verdict, approval_id))
    conn.commit(); conn.close()
    messages.append({"role": "user", "content":
        "Approval %s was %s by the human. %s" % (approval_id, verdict,
        "You may now perform exactly one write." if approved else "Do NOT write; explain and finish.")})
    return _drive(messages, 12, run_id)
