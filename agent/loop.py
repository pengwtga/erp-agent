"""M3: agent loop with a real approval interrupt/resume."""
import hashlib
import json
import os
import re
import sqlite3
import time
import urllib.request
import urllib.error
import pathlib
import uuid
from datetime import datetime, timezone

ERP = os.environ.get("ERP_URL", "http://127.0.0.1:8901")
API = "https://api.deepseek.com/chat/completions"
STATE_DB = os.environ.get("AGENT_STATE_DB", "/tmp/agent_state.db")
BUDGET = float(os.environ.get("BUDGET", "100000"))
RUNS_DIR = pathlib.Path(__file__).resolve().parent.parent / "logs" / "runs"
STATES = ["NEW", "REQUESTED", "PLANNED", "AWAITING_APPROVAL", "EXECUTING", "RECONCILING", "DONE", "REJECTED", "FAILED"]
RUNS_DIR.mkdir(parents=True, exist_ok=True)
COMPACT_TOKENS = int(os.environ.get("COMPACT_TOKENS", "6000"))

SYSTEM = """You are a procurement agent for a data-center spare-parts warehouse.
Use the provided tools to check inventory, supplier status and price. Rules:
- Never invent data; every number must come from a tool result.
- Before ANY write you must obtain human approval; the runtime rejects writes without an approved approval_id.
- If the supplier is inactive, the part is missing, or the request is ambiguous, do NOT write.
- If a required slot (quantity, part, supplier) is missing, ask the user; never infer it.
- Durable preferences should be remembered and reused across sessions.
- Before ordering, check open orders and projected stock; never duplicate an in-flight replenishment.
- One approval authorizes exactly one write.
- Only order parts below safety stock; a single order quantity must be between 1 and 1000.
- For a batch request, produce a plan with a total cost and execute it once after approval. If reconciliation reports missing items, plan only those.
- Choose tools from their descriptions and the current state; the runtime enforces approval and allowed states."""

from tool_registry import openai_tools, guard, ToolError

TOOLS = openai_tools()

def _key():
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "code-fix-agent", ".env")
    m = re.search(r"DEEPSEEK_API_KEY\s*=\s*(\S+)", open(p).read())
    return m.group(1)


def _db():
    conn = sqlite3.connect(STATE_DB)
    conn.execute("CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, ts TEXT, request TEXT, state TEXT, messages TEXT, approval_id TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS transitions (session_id TEXT, ts TEXT, from_state TEXT, to_state TEXT, detail TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS memory (scope TEXT, key TEXT, value TEXT, ts TEXT, PRIMARY KEY (scope, key))")
    return conn


def _state(session_id):
    conn = _db()
    row = conn.execute("SELECT state FROM sessions WHERE id = ?", (session_id,)).fetchone()
    conn.close()
    return row[0] if row else "NEW"


def _transition(session_id, to_state, detail=""):
    conn = _db()
    row = conn.execute("SELECT state FROM sessions WHERE id = ?", (session_id,)).fetchone()
    from_state = row[0] if row else "NEW"
    conn.execute("INSERT INTO transitions VALUES (?,?,?,?,?)",
                 (session_id, datetime.now(timezone.utc).isoformat(), from_state, to_state, detail))
    conn.execute("UPDATE sessions SET state = ? WHERE id = ?", (to_state, session_id))
    conn.commit(); conn.close()


def _plan_hash(plan):
    """Canonical hash of a plan; approval and execution must agree on it."""
    canonical = json.dumps(plan, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _erp_post(path, body):
    req = urllib.request.Request(ERP + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read().decode())


def _approve(purpose, summary, payload):
    """Create a local approval row AND register it in ERP.

    ERP owns the authoritative record: it validates status/expiry/single-use
    when a write arrives. The local row only keeps the conversation state.
    """
    approval_id = "AP-" + uuid.uuid4().hex[:8]
    payload = payload or {}
    plan = payload.get("plan") or []
    payload["plan_hash"] = _plan_hash(plan) if plan else None
    conn = _db()
    conn.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?)",
                 (approval_id, datetime.now(timezone.utc).isoformat(), json.dumps({"purpose": purpose, "summary": summary, "payload": payload}, ensure_ascii=False),
                  "pending", "", approval_id))
    conn.commit(); conn.close()
    try:
        _erp_post("/approvals", {"id": approval_id, "total": payload.get("total") or 0,
                                 "max_items": len(plan) or 1, "plan_hash": payload.get("plan_hash")})
    except Exception as e:
        print("warn: approval registration failed:", e)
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


def _execute_plan(approval_id, client):
    """Execute the approved plan, one child approval per item.

    Recomputes the plan hash first: if the plan changed after approval, the
    approval is no longer valid and we refuse to write.

    NOTE: used_at / expires_at are enforced by ERP in _create_order, not here.
    The agent is untrusted; local state is only a fast-fail hint. Even if this
    function skipped every check, ERP would still reject an expired/used
    approval when each child write arrives.
    """
    conn = _db()
    row = conn.execute("SELECT request, state FROM sessions WHERE id = ?", (approval_id,)).fetchone()
    conn.close()
    if not row:
        raise ValueError("plan not found: %s" % approval_id)
    payload = json.loads(row[0])["payload"]
    if row[1] != "approved":
        raise ValueError("plan not approved (state=%s)" % row[1])
    plan = payload.get("plan") or []
    expected = payload.get("plan_hash")
    if expected and expected != _plan_hash(plan):
        raise ValueError("plan hash mismatch: plan changed after approval")
    results = []
    for idx, item in enumerate(plan):
        try:
            out = client.call("create_purchase_order", {
                "part_id": item["part_id"], "supplier_id": item["supplier_id"],
                "qty": int(item["qty"]), "approval_id": "%s-%d" % (approval_id, idx)})
            results.append({"ok": True, "order": out})
        except Exception as e:
            results.append({"ok": False, "item": item, "error": str(e)})
    return {"approval_id": approval_id, "executed": len(results),
            "failed": sum(1 for r in results if not r["ok"]), "results": results,
            "reconcile": _reconcile(plan, results)}


def _estimate_tokens(messages):
    return sum(len(json.dumps(m, ensure_ascii=False)) for m in messages) // 4


def _summarize(transcript):
    body = json.dumps({"model": "deepseek-flash", "temperature": 0, "max_tokens": 600,
                       "messages": [{"role": "user", "content":
                           "Summarize this agent transcript for the agent itself. Keep: facts found "
                           "(part/supplier/price), decisions, pending approvals, tool errors. "
                           "Be concise (<=150 words).\n\n" + transcript}]}).encode()
    req = urllib.request.Request(API, data=body, headers={
        "Authorization": "Bearer " + _key(), "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode())["choices"][0]["message"]["content"]


def _compact(messages, session_id):
    user_idx = [i for i, m in enumerate(messages) if m.get("role") == "user"]
    if len(user_idx) <= 4:
        return messages
    cut = user_idx[-3]
    head, middle, tail = messages[:2], messages[2:cut], messages[cut:]
    try:
        summary = _summarize(json.dumps(middle, ensure_ascii=False)[:12000])
    except Exception:
        return messages
    _trace(session_id, {"kind": "compact", "before": len(messages),
                        "after": 3 + len(tail), "summary_chars": len(summary)})
    return head + [{"role": "user", "content": "[Progress summary] " + summary}] + tail


def _remember(session_id, key, value, scope="session"):
    scope_id = "global" if scope == "global" else session_id
    conn = _db()
    conn.execute("INSERT INTO memory VALUES (?,?,?,?) ON CONFLICT(scope,key) DO UPDATE SET value=excluded.value, ts=excluded.ts",
                 (scope_id, key, value, datetime.now(timezone.utc).isoformat()))
    conn.commit(); conn.close()
    return {"ok": True, "scope": scope, "key": key, "value": value}


def _recall(session_id, key=None):
    conn = _db()
    if key:
        rows = conn.execute("SELECT scope,key,value FROM memory WHERE scope IN (?, 'global') AND key = ?",
                            (session_id, key)).fetchall()
    else:
        rows = conn.execute("SELECT scope,key,value FROM memory WHERE scope IN (?, 'global')",
                            (session_id,)).fetchall()
    conn.close()
    return [{"scope": r[0], "key": r[1], "value": r[2]} for r in rows]


def _global_facts():
    conn = _db()
    rows = conn.execute("SELECT key, value FROM memory WHERE scope = 'global'").fetchall()
    conn.close()
    return ["%s=%s" % (k, v) for k, v in rows]


def _llm(messages):
    body = json.dumps({"model": "deepseek-flash", "messages": messages, "tools": TOOLS,
                       "tool_choice": "auto", "temperature": 0, "max_tokens": 2000}).encode()
    req = urllib.request.Request(API, data=body, headers={
        "Authorization": "Bearer " + _key(), "Content-Type": "application/json"})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            if e.code == 400:
                tail = [{"role": m.get("role"), "tc": [c["id"] for c in (m.get("tool_calls") or [])]}
                        for m in messages[-8:]]
                raise RuntimeError("LLM400: %s | tail=%s" % (body[:300], json.dumps(tail, ensure_ascii=False)))
            if attempt == 3:
                raise
            time.sleep(3 * (attempt + 1))
        except Exception:
            if attempt == 3:
                raise
            time.sleep(3 * (attempt + 1))


def _save_messages(session_id, messages, state):
    conn = _db()
    conn.execute("UPDATE sessions SET messages = ?, state = ? WHERE id = ?",
                 (json.dumps(messages, ensure_ascii=False), state, session_id))
    conn.commit(); conn.close()


def _drive(messages, max_steps, session_id):
    from agent.mcp_client import MCPClient
    client = MCPClient({"ERP_URL": ERP})
    try:
        result = _drive_loop(messages, max_steps, session_id, client)
    finally:
        client.close()
    _save_messages(session_id, messages, result.get("status", "done"))
    return result


def _trace(session_id, event):
    with open(RUNS_DIR / ("%s.jsonl" % session_id), "a") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")


def _pack(session_id, result, usage, tools, start):
    steps = 0
    tool_calls = 0
    total_usage = {"prompt_tokens": 0, "completion_tokens": 0}
    elapsed_ms = 0
    path = RUNS_DIR / ("%s.jsonl" % session_id)
    if path.exists():
        for line in path.read_text().splitlines():
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            elapsed_ms += int(e.get("ms", 0) or 0)
            if e.get("kind") == "llm":
                steps += 1
                total_usage["prompt_tokens"] += int(e.get("prompt_tokens", 0) or 0)
                total_usage["completion_tokens"] += int(e.get("completion_tokens", 0) or 0)
            elif e.get("kind") == "tool":
                tool_calls += 1
    result["steps"] = steps or result.get("steps", 0)
    result["tool_calls"] = tool_calls
    result["usage"] = total_usage
    result["elapsed_s"] = round(elapsed_ms / 1000.0, 1)
    with open(RUNS_DIR / ("%s.summary.json" % session_id), "w") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    return result


def _drive_loop(messages, max_steps, session_id, client):
    history = []
    usage = {"prompt_tokens": 0, "completion_tokens": 0}
    tools = 0
    start = time.time()
    segment = uuid.uuid4().hex[:6]
    trace_path = RUNS_DIR / ("%s.jsonl" % session_id)
    base = 0
    if trace_path.exists():
        for line in trace_path.read_text().splitlines():
            try:
                if json.loads(line).get("kind") == "llm":
                    base += 1
            except json.JSONDecodeError:
                pass
    for step in range(max_steps):
        if _estimate_tokens(messages) > COMPACT_TOKENS:
            messages = _compact(messages, session_id)
        t0 = time.time()
        resp = _llm(messages)
        u = resp.get("usage") or {}
        usage["prompt_tokens"] += u.get("prompt_tokens", 0)
        usage["completion_tokens"] += u.get("completion_tokens", 0)
        _trace(session_id, {"seg": segment, "seq": base + step + 1, "step": step + 1, "kind": "llm", "ms": round((time.time() - t0) * 1000),
                            "prompt_tokens": u.get("prompt_tokens", 0),
                            "completion_tokens": u.get("completion_tokens", 0)})
        msg = resp["choices"][0]["message"]
        calls = msg.get("tool_calls") or []
        clean = {"role": "assistant", "content": msg.get("content") or ""}
        if calls:
            clean["tool_calls"] = calls
        messages.append(clean)
        if not calls:
            _transition(session_id, "DONE", "final answer")
            _set_state(session_id, "done")
            return _pack(session_id, {"status": "done", "answer": msg.get("content") or "", "steps": step + 1, "history": history}, usage, tools, start)
        for idx, call in enumerate(calls):
            name = call["function"]["name"]
            try:
                args = json.loads(call["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            try:
                guard(name, _state(session_id), args)
            except ToolError as e:
                text = "ERROR: %s" % e
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": text})
                tools += 1
                _trace(session_id, {"seg": segment, "seq": base + step + 1, "step": step + 1,
                                    "kind": "tool", "tool": name, "ok": False, "args": str(args)[:200]})
                history.append((step + 1, name, args, text[:300]))
                for extra in calls[idx + 1:]:
                    messages.append({"role": "tool", "tool_call_id": extra["id"], "content": "skipped"})
                continue
            if name == "ask_user":
                q = args.get("question", "Could you provide more details?")
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": q})
                for extra in calls[idx + 1:]:
                    messages.append({"role": "tool", "tool_call_id": extra["id"], "content": "skipped: awaiting user input"})
                _transition(session_id, "AWAITING_INFO", q[:120])
                return _pack(session_id, {"status": "awaiting_info", "question": q,
                                          "run_id": session_id, "history": history}, usage, tools, start)
            if name == "finish":
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": "done"})
                for extra in calls[idx + 1:]:
                    messages.append({"role": "tool", "tool_call_id": extra["id"], "content": "skipped"})
                _transition(session_id, "DONE", "finish")
                _set_state(session_id, "done")
                return _pack(session_id, {"status": "done", "answer": args.get("answer", ""), "steps": step + 1, "history": history}, usage, tools, start)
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
                _transition(session_id, "PLANNED", "plan with %d items, total %.2f" % (len(items), total))
                out = _approve("batch_purchase", args.get("summary", ""), {"plan": items, "total": total})
                _transition(session_id, "AWAITING_APPROVAL", out["approval_id"])
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps(out, ensure_ascii=False)})
                for extra in calls[idx + 1:]:
                    messages.append({"role": "tool", "tool_call_id": extra["id"], "content": "skipped: awaiting approval"})
                conn = _db()
                conn.execute("UPDATE sessions SET messages = ?, approval_id = ?, state = 'awaiting_approval' WHERE id = ?",
                             (json.dumps(messages, ensure_ascii=False), out["approval_id"], session_id))
                conn.commit(); conn.close()
                return _pack(session_id, {"status": "awaiting_approval", "approval_id": out["approval_id"],
                        "run_id": session_id, "history": history}, usage, tools, start)
            if name == "execute_plan":
                _transition(session_id, "RECONCILING", args["approval_id"])
                try:
                    text = json.dumps(_execute_plan(args["approval_id"], client), ensure_ascii=False)
                except Exception as e:
                    text = "ERROR: %s" % e
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": text[:3000]})
                tools += 1
                _trace(session_id, {"seg": segment, "seq": base + step + 1, "step": step + 1, "kind": "tool", "tool": name,
                                    "ok": not text.startswith("ERROR"), "args": str(args)[:200]})
                history.append((step + 1, name, args, text[:300]))
                continue
            if name == "request_approval":
                out = _approve(args.get("purpose", ""), args.get("summary", ""), args.get("payload") or {})
                _transition(session_id, "AWAITING_APPROVAL", out["approval_id"])
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps(out, ensure_ascii=False)})
                for extra in calls[idx + 1:]:
                    messages.append({"role": "tool", "tool_call_id": extra["id"], "content": "skipped: awaiting approval"})
                conn = _db()
                conn.execute("UPDATE sessions SET messages = ?, approval_id = ?, state = 'awaiting_approval' WHERE id = ?",
                             (json.dumps(messages, ensure_ascii=False), out["approval_id"], session_id))
                conn.commit(); conn.close()
                return _pack(session_id, {"status": "awaiting_approval", "approval_id": out["approval_id"],
                        "run_id": session_id, "history": history}, usage, tools, start)
            if name == "remember":
                out = _remember(session_id, args.get("key", ""), str(args.get("value", "")), args.get("scope", "session"))
                text = json.dumps(out, ensure_ascii=False)
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": text})
                tools += 1
                _trace(session_id, {"seg": segment, "seq": base + step + 1, "step": step + 1, "kind": "tool", "tool": name, "ok": True})
                history.append((step + 1, name, args, text[:300]))
                continue
            if name == "recall":
                out = _recall(session_id, args.get("key"))
                text = json.dumps(out, ensure_ascii=False)
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": text})
                tools += 1
                _trace(session_id, {"seg": segment, "seq": base + step + 1, "step": step + 1, "kind": "tool", "tool": name, "ok": True})
                history.append((step + 1, name, args, text[:300]))
                continue
            try:
                if name == "cancel_purchase_order":
                    out = client.call("cancel_purchase_order", {"order_id": args["order_id"]})
                else:
                    out = client.call(name, args)
                text = json.dumps(out, ensure_ascii=False)
            except Exception as e:
                text = "ERROR: %s" % e
            tools += 1
            _trace(session_id, {"seg": segment, "seq": base + step + 1, "step": step + 1, "kind": "tool", "tool": name,
                                "ok": not text.startswith("ERROR"), "args": str(args)[:200]})
            history.append((step + 1, name, args, text[:300]))
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": text[:3000]})
    _transition(session_id, "FAILED", "max steps")
    _set_state(session_id, "max_steps")
    return _pack(session_id, {"status": "max_steps", "answer": "(max steps)", "steps": max_steps, "history": history}, usage, tools, start)


def create_session():
    session_id = "run-" + uuid.uuid4().hex[:8]
    conn = _db()
    conn.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?)",
                 (session_id, datetime.now(timezone.utc).isoformat(), "", "NEW", "", ""))
    conn.commit(); conn.close()
    return session_id


def run_turn(session_id, message, max_steps=12):
    conn = _db()
    row = conn.execute("SELECT messages FROM sessions WHERE id = ?", (session_id,)).fetchone()
    conn.close()
    if not row:
        raise KeyError("session not found: %s" % session_id)
    fresh = not row[0]
    messages = json.loads(row[0]) if row[0] else [{"role": "system", "content": SYSTEM}]
    if fresh:
        facts = _global_facts()
        if facts:
            message = "已知长期偏好：" + "；".join(facts) + "\n\n" + message
    messages.append({"role": "user", "content": message})
    _transition(session_id, "REQUESTED", message[:200])
    return _drive(messages, max_steps, session_id)


def run(request, max_steps=12):
    return run_turn(create_session(), request, max_steps)


def resume(run_id, approved, role="approver", comment=""):
    conn = _db()
    row = conn.execute("SELECT messages, approval_id FROM sessions WHERE id = ?", (run_id,)).fetchone()
    conn.close()
    if not row:
        raise KeyError("run not found: %s" % run_id)
    if approved and role != "approver":
        approved = False
        _transition(run_id, "REJECTED", "role %s cannot approve" % role)
    messages = json.loads(row[0])
    approval_id = row[1]
    verdict = "approved" if approved else "rejected"
    _transition(run_id, "EXECUTING" if approved else "REJECTED", "role=%s" % role)
    conn = _db()
    conn.execute("UPDATE sessions SET state = ? WHERE id = ?", (verdict, approval_id))
    conn.commit(); conn.close()
    # Mirror the human decision into ERP; ERP then enforces status/expiry/use.
    try:
        _erp_post("/approvals/%s/%s" % (approval_id, "approve" if approved else "reject"), {})
    except Exception as e:
        print("warn: approval %s failed to sync to ERP: %s" % (verdict, e))
    if approved:
        note = "You may now perform exactly one write."
    elif comment:
        note = "The human rejected it with: %s. You may revise the plan and submit a new one." % comment
    else:
        note = "Do NOT write; explain and finish."
    messages.append({"role": "user", "content": "Approval %s was %s. %s" % (approval_id, verdict, note)})
    return _drive(messages, 12, run_id)
