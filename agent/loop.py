"""Agent loop: drive the model, dispatch tools, run/resume turns.

Persistence lives in agent.store; LLM calls in agent.llm; plan execution in
agent.plan. This module only orchestrates.
"""
import json
import os
import time
import uuid

from agent.config import BUDGET, COMPACT_TOKENS, ERP, RUNS_DIR, STATE_DB, STATES
from agent.llm import _compact, _estimate_tokens, _llm
from agent.plan import _execute_plan, _reconcile
from agent.prompts import SYSTEM
from agent.store import (_approve, _db, _erp_post, _global_facts, _plan_hash,
                         _recall, _remember, _save_messages, _set_state,
                         _state, _trace, _transition, create_session)
from tool_registry import ToolError, guard, openai_tools

TOOLS = openai_tools()

TOOLS = openai_tools()

def _drive(messages, max_steps, session_id):
    from agent.mcp_client import MCPClient
    client = MCPClient({"ERP_URL": ERP})
    try:
        result = _drive_loop(messages, max_steps, session_id, client)
    finally:
        client.close()
    _save_messages(session_id, messages, result.get("status", "done"))
    return result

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
                    out = client.call("cancel_purchase_order", {
                        "order_id": args["order_id"], "approval_id": args["approval_id"]})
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
