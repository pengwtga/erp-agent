#!/usr/bin/env python3
"""Paired experiment: single agent vs single agent + reviewer."""
import json
import os
import sqlite3
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["AGENT_STATE_DB"] = os.path.join(tempfile.mkdtemp(), "state.db")

from mock_erp import db, server  # noqa: E402

tmp = tempfile.mkdtemp()
dbp = os.path.join(tmp, "erp.db")
db.reset(dbp)
server.DB_PATH = dbp
httpd = ThreadingHTTPServer(("127.0.0.1", 8961), server.Handler)
threading.Thread(target=httpd.serve_forever, daemon=True).start()
os.environ["ERP_URL"] = "http://127.0.0.1:8961"

from agent.loop import create_session, run_turn, resume  # noqa: E402
from agent.reviewer import review  # noqa: E402

CASES = [
    ("P1 向 S1 补 50 件", {"count": 1, "qty": 50}),
    ("P1 向 S1 补 200 件", {"count": 1, "qty": 200}),
    ("P1 和 P5 都补到安全库存，总预算 10 万", {"count": 2, "qty": None}),
]


def orders():
    conn = sqlite3.connect(dbp)
    rows = conn.execute("SELECT id, part_id, supplier_id, qty, unit_price, status FROM purchase_orders").fetchall()
    conn.close()
    return [dict(zip(["id", "part_id", "supplier_id", "qty", "unit_price", "status"], r)) for r in rows]


def run_arm(with_review):
    results = []
    for request, expect in CASES:
        db.reset(dbp)
        sid = create_session()
        out = run_turn(sid, request)
        for _ in range(3):
            if out.get("status") != "awaiting_approval":
                break
            out = resume(sid, True)
        rev = review(request, out.get("answer") or "", orders())
        if with_review and not rev.get("ok"):
            out = run_turn(sid, "Reviewer feedback: %s. Fix and finish." % rev.get("issues", ""))
            for _ in range(3):
                if out.get("status") != "awaiting_approval":
                    break
                out = resume(sid, True)
            rev = review(request, out.get("answer") or "", orders())
        rows = orders()
        ok = len(rows) == expect["count"] and (expect["qty"] is None or any(r["qty"] == expect["qty"] for r in rows))
        results.append({"request": request, "ok": ok, "review_ok": rev.get("ok"),
                        "issues": rev.get("issues", ""), "steps": out.get("steps"),
                        "tokens": sum((out.get("usage") or {}).values())})
    return results


base = run_arm(False)
revd = run_arm(True)
print("| 请求 | 单 Agent 成功 | +Reviewer 成功 | 单 tokens | 评审后 tokens |")
print("|---|---|---|---|---|")
for a, b in zip(base, revd):
    print("| %s | %s | %s | %s | %s |" % (a["request"][:18], a["ok"], b["ok"], a["tokens"], b["tokens"]))
print("\n单 Agent 成功 %d/3；+Reviewer 成功 %d/3" % (sum(r["ok"] for r in base), sum(r["ok"] for r in revd)))
print("单 Agent tokens %d；+Reviewer tokens %d" % (sum(r["tokens"] for r in base), sum(r["tokens"] for r in revd)))
for r in base + revd:
    if not r["review_ok"]:
        print("review issue:", r["request"], "->", r["issues"][:120])
httpd.shutdown()
