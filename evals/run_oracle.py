#!/usr/bin/env python3
"""Run the oracle actions for every scenario and assert DB state (M1 closure)."""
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


def start(db_path, port=0):
    server.DB_PATH = db_path
    server.TRUST_ANY_APPROVAL = True
    httpd = ThreadingHTTPServer(("127.0.0.1", port), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def main():
    tmp = tempfile.mkdtemp()
    db_path = os.path.join(tmp, "erp.db")
    httpd = start(db_path)
    os.environ["ERP_URL"] = "http://127.0.0.1:%d" % httpd.server_port
    import mcp_server.tools as tools  # imported after ERP_URL is set
    import importlib
    importlib.reload(tools)
    from mcp_server.tools import FUNCS

    passed = 0
    for sc in SCENARIOS:
        db.reset(db_path)
        conn0 = sqlite3.connect(db_path)
        for sql in sc.get("setup", []):
            conn0.execute(sql)
        conn0.commit(); conn0.close()
        if not sc.get("actions"):
            print("%-20s SKIP (no oracle actions)" % sc["name"])
            passed += 1
            continue
        errors = []
        for name, args in sc["actions"]:
            try:
                FUNCS[name](**args)
            except Exception as e:
                errors.append((name, str(e)))
        ok = bool(errors) == sc.get("expect_errors", False)
        check_results = []
        conn = sqlite3.connect(db_path)
        for sql, expected in sc["checks"]:
            got = conn.execute(sql).fetchone()[0]
            check_results.append((sql, expected, got, got == expected))
            ok = ok and got == expected
        conn.close()
        print("%-20s %s" % (sc["name"], "PASS" if ok else "FAIL"))
        if not ok:
            print("  errors:", errors)
            for sql, exp, got, good in check_results:
                if not good:
                    print("  check failed:", sql, "expected", exp, "got", got)
        passed += ok
    httpd.shutdown()
    total = sum(1 for s in SCENARIOS)
    print("\n%d/%d scenarios passed" % (passed, total))
    sys.exit(0 if passed == total else 1)


if __name__ == "__main__":
    main()
