"""Persistence: runs, local approvals, transitions, memory, trace.

Two different entities used to share one `sessions` table:
  * a run  (conversation + lifecycle state)
  * a local approval mirror (payload needed by execute_plan)
They are now split so `state` has exactly one meaning and each table has one
retention policy. ERP remains the authority for approval status.
"""
import hashlib
import json
import sqlite3
import urllib.request
import uuid
from datetime import datetime, timezone

from agent.config import ERP, STATE_DB, RUNS_DIR


def _db():
    conn = sqlite3.connect(STATE_DB)
    conn.execute("""CREATE TABLE IF NOT EXISTS runs (
        id TEXT PRIMARY KEY, ts TEXT, request TEXT, state TEXT,
        messages TEXT, current_approval_id TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS local_approvals (
        id TEXT PRIMARY KEY, run_id TEXT, purpose TEXT, summary TEXT,
        payload_json TEXT, plan_hash TEXT, status TEXT, created_at TEXT)""")
    conn.execute("CREATE TABLE IF NOT EXISTS transitions (session_id TEXT, ts TEXT, from_state TEXT, to_state TEXT, detail TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS memory (scope TEXT, key TEXT, value TEXT, ts TEXT, PRIMARY KEY (scope, key))")
    return conn


def _state(run_id):
    conn = _db()
    row = conn.execute("SELECT state FROM runs WHERE id = ?", (run_id,)).fetchone()
    conn.close()
    return row[0] if row else "NEW"


def _transition(run_id, to_state, detail=""):
    """Append a transition event and update the run's current state."""
    conn = _db()
    row = conn.execute("SELECT state FROM runs WHERE id = ?", (run_id,)).fetchone()
    from_state = row[0] if row else "NEW"
    conn.execute("INSERT INTO transitions VALUES (?,?,?,?,?)",
                 (run_id, datetime.now(timezone.utc).isoformat(), from_state, to_state, detail))
    conn.execute("UPDATE runs SET state = ? WHERE id = ?", (to_state, run_id))
    conn.commit(); conn.close()


def _set_state(run_id, state):
    conn = _db()
    conn.execute("UPDATE runs SET state = ? WHERE id = ?", (state, run_id))
    conn.commit(); conn.close()


def _save_messages(run_id, messages, state):
    conn = _db()
    conn.execute("UPDATE runs SET messages = ?, state = ? WHERE id = ?",
                 (json.dumps(messages, ensure_ascii=False), state, run_id))
    conn.commit(); conn.close()


def _set_current_approval(run_id, approval_id):
    conn = _db()
    conn.execute("UPDATE runs SET current_approval_id = ? WHERE id = ?", (approval_id, run_id))
    conn.commit(); conn.close()


def _plan_hash(plan):
    """Canonical hash of a plan; approval and execution must agree on it."""
    canonical = json.dumps(plan, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _erp_get(path):
    with urllib.request.urlopen(ERP + path, timeout=5) as r:
        return json.loads(r.read().decode())


def _erp_post(path, body):
    req = urllib.request.Request(ERP + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read().decode())


def _approve(run_id, purpose, summary, payload):
    """Create a local approval mirror AND register the approval in ERP.

    ERP owns the authoritative record (status / expiry / single use). The local
    row exists because execute_plan needs the approved plan payload, which ERP
    does not store in full.
    """
    approval_id = "AP-" + uuid.uuid4().hex[:8]
    payload = payload or {}
    plan = payload.get("plan") or []
    payload["plan_hash"] = _plan_hash(plan) if plan else None
    conn = _db()
    conn.execute("INSERT INTO local_approvals VALUES (?,?,?,?,?,?,?,?)",
                 (approval_id, run_id, purpose, summary,
                  json.dumps(payload, ensure_ascii=False), payload["plan_hash"],
                  "pending", datetime.now(timezone.utc).isoformat()))
    conn.execute("UPDATE runs SET current_approval_id = ? WHERE id = ?", (approval_id, run_id))
    conn.commit(); conn.close()
    try:
        _erp_post("/approvals", {"id": approval_id, "total": payload.get("total") or 0,
                                 "max_items": len(plan) or 1, "plan_hash": payload.get("plan_hash")})
    except Exception as e:
        print("warn: approval registration failed:", e)
    return {"approval_id": approval_id, "status": "pending", "summary": summary}


def _get_approval(approval_id):
    conn = _db()
    row = conn.execute("SELECT id, run_id, purpose, summary, payload_json, plan_hash, status "
                       "FROM local_approvals WHERE id = ?", (approval_id,)).fetchone()
    conn.close()
    if not row:
        return None
    keys = ["id", "run_id", "purpose", "summary", "payload_json", "plan_hash", "status"]
    return dict(zip(keys, row))


def _set_approval_status(approval_id, status):
    conn = _db()
    conn.execute("UPDATE local_approvals SET status = ? WHERE id = ?", (status, approval_id))
    conn.commit(); conn.close()


def _remember(run_id, key, value, scope="session"):
    scope_id = "global" if scope == "global" else run_id
    conn = _db()
    conn.execute("INSERT INTO memory VALUES (?,?,?,?) ON CONFLICT(scope,key) DO UPDATE SET value=excluded.value, ts=excluded.ts",
                 (scope_id, key, value, datetime.now(timezone.utc).isoformat()))
    conn.commit(); conn.close()
    return {"ok": True, "scope": scope, "key": key, "value": value}


def _recall(run_id, key=None):
    conn = _db()
    if key:
        rows = conn.execute("SELECT scope,key,value FROM memory WHERE scope IN (?, 'global') AND key = ?",
                            (run_id, key)).fetchall()
    else:
        rows = conn.execute("SELECT scope,key,value FROM memory WHERE scope IN (?, 'global')",
                            (run_id,)).fetchall()
    conn.close()
    return [{"scope": r[0], "key": r[1], "value": r[2]} for r in rows]


def _global_facts():
    conn = _db()
    rows = conn.execute("SELECT key, value FROM memory WHERE scope = 'global'").fetchall()
    conn.close()
    return ["%s=%s" % (k, v) for k, v in rows]


def _trace(run_id, event):
    with open(RUNS_DIR / ("%s.jsonl" % run_id), "a") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")


def create_session():
    run_id = "run-" + uuid.uuid4().hex[:8]
    conn = _db()
    conn.execute("INSERT INTO runs VALUES (?,?,?,?,?,?)",
                 (run_id, datetime.now(timezone.utc).isoformat(), "", "NEW", "", ""))
    conn.commit(); conn.close()
    return run_id
