#!/usr/bin/env python3
"""M2: run the agent on the 5 scenarios and assert the final DB state."""
import importlib
import os
import sqlite3
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from mock_erp import db, server  # noqa: E402
from evals.scenarios import SCENARIOS  # noqa: E402


def start(db_path):
    server.DB_PATH = db_path
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def main():
    only = set(sys.argv[1].split(",")) if len(sys.argv) > 1 else None
    tmp = tempfile.mkdtemp()
    db_path = os.path.join(tmp, "erp.db")
    db.reset(db_path)
    httpd = start(db_path)
    os.environ["ERP_URL"] = "http://127.0.0.1:%d" % httpd.server_port
    os.environ["AGENT_STATE_DB"] = os.path.join(tmp, "state.db")
    from agent.loop import run, resume

    passed = 0
    for sc in SCENARIOS:
        if not sc.get("agent"):
            continue
        if only and sc["name"] not in only:
            continue
        db.reset(db_path)
        conn0 = sqlite3.connect(db_path)
        for sql in sc.get("setup", []):
            conn0.execute(sql)
        conn0.commit(); conn0.close()
        server.FAIL_WRITES = sc.get("fail_writes", False)
        server.FAIL_PART = sc.get("fail_part")
        server.FAIL_ONCE = set(sc.get("fail_once") or [])
        try:
            out = run(sc["request"])
            for _ in range(3):
                if out.get("status") != "awaiting_approval":
                    break
                out = resume(out["run_id"], True, role=sc.get("resume_role", "approver"))
        except Exception as e:
            print("%-20s FAIL (agent error: %s)" % (sc["name"], e))
            continue
        conn = sqlite3.connect(db_path)
        checks = []
        for sql, expected in sc["checks"]:
            row = conn.execute(sql).fetchone()
            got = row[0] if row else None
            checks.append((sql, expected, got, got == expected))
        conn.close()
        ok = all(c[3] for c in checks)
        print("%-20s %s  steps=%s  answer=%s" % (
            sc["name"], "PASS" if ok else "FAIL", out.get("steps"),
            (out.get("answer") or "")[:60].replace("\n", " ")))
        for sql, exp, got, good in checks:
            if not good:
                print("   check failed:", sql, "expected", exp, "got", got)
        passed += ok
    server.FAIL_WRITES = False
    server.FAIL_PART = None
    server.FAIL_ONCE = set()
    total = sum(1 for s in SCENARIOS if s.get("agent") and (not only or s["name"] in only))

    # reject path: approval denied must not write
    db.reset(db_path)
    out = run(SCENARIOS[0]["request"])
    if out.get("status") == "awaiting_approval":
        out = resume(out["run_id"], False)
    conn = sqlite3.connect(db_path)
    rejected_ok = conn.execute("SELECT COUNT(*) FROM purchase_orders").fetchone()[0] == 0
    conn.close()
    print("%-20s %s" % ("reject_approval", "PASS" if rejected_ok else "FAIL"))
    passed += rejected_ok
    total += 1

    httpd.shutdown()
    print("\n%d/%d agent scenarios passed" % (passed, total))
    sys.exit(0 if passed == total else 1)


if __name__ == "__main__":
    main()
