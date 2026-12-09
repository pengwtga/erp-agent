"""Persistence: sessions, state transitions, memory, local approvals, trace."""
import hashlib
import json
import sqlite3
import urllib.request
import uuid
from datetime import datetime, timezone

from agent.config import ERP, STATE_DB, RUNS_DIR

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

def _save_messages(session_id, messages, state):
    conn = _db()
    conn.execute("UPDATE sessions SET messages = ?, state = ? WHERE id = ?",
                 (json.dumps(messages, ensure_ascii=False), state, session_id))
    conn.commit(); conn.close()

def _trace(session_id, event):
    with open(RUNS_DIR / ("%s.jsonl" % session_id), "a") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")

def create_session():
    session_id = "run-" + uuid.uuid4().hex[:8]
    conn = _db()
    conn.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?)",
                 (session_id, datetime.now(timezone.utc).isoformat(), "", "NEW", "", ""))
    conn.commit(); conn.close()
    return session_id
