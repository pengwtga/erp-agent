#!/usr/bin/env python3
"""Parity: hand-written orchestrator vs LangGraph adapter (same loop)."""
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
DBP = os.path.join(tmp, "erp.db")
db.reset(DBP)
server.DB_PATH = DBP
HTTPD = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
threading.Thread(target=HTTPD.serve_forever, daemon=True).start()
os.environ["ERP_URL"] = "http://127.0.0.1:%d" % HTTPD.server_port

from agent.loop import create_session, resume, run_turn  # noqa: E402
from agent.orchestrator import HandWrittenOrchestrator, LangGraphOrchestrator  # noqa: E402

SCENARIOS = [
    ("normal", "P1 向 S1 补 10 件", True),
    ("quarterly", "把低于安全库存的备件补到安全线，总预算 10 万", True),
    ("reject", "P1 向 S1 补 10 件", False),
]


def orders():
    conn = sqlite3.connect(DBP)
    rows = conn.execute("SELECT part_id,supplier_id,qty,status FROM purchase_orders").fetchall()
    conn.close()
    return rows


def run_hand(message, approve):
    db.reset(DBP)
    sid = create_session()
    out = run_turn(sid, message)
    while out.get("status") == "awaiting_approval":
        out = resume(sid, approve)
    return out, orders()


def run_lg(orch, message, approve):
    db.reset(DBP)
    out = orch.start(message)
    while out.get("status") == "awaiting_approval":
        out = orch.resume(out["session_id"], approve)
    return out, orders()


def main():
    lg = LangGraphOrchestrator()
    hand = HandWrittenOrchestrator()
    print("| scenario | hand orders | lg orders | hand steps/tokens | lg steps/tokens | same |")
    print("|---|---|---|---|---|---|")
    all_same = True
    for name, message, approve in SCENARIOS:
        h_out, h_orders = run_hand(message, approve)
        l_out, l_orders = run_lg(lg, message, approve)
        if h_out.get("status") != l_out.get("status"):
            print("  status:", name, "hand=", h_out.get("status"), "lg=", l_out.get("status"))
        same = h_orders == l_orders
        all_same = all_same and same
        def tok(o):
            return sum((o.get("usage") or {}).values())
        print("| %s | %s | %s | %s/%s | %s/%s | %s |" % (
            name, h_orders, l_orders, h_out.get("steps"), tok(h_out),
            l_out.get("steps"), tok(l_out), same))
    print("PARITY:", "PASS" if all_same else "FAIL")
    HTTPD.shutdown()
    sys.exit(0 if all_same else 1)


if __name__ == "__main__":
    main()
