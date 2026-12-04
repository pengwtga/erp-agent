#!/usr/bin/env python3
"""M10: session/global memory scenarios."""
import os
import sqlite3
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
STATE = os.path.join(tempfile.mkdtemp(), "state.db")
os.environ["AGENT_STATE_DB"] = STATE

from mock_erp import db, server  # noqa: E402

tmp = tempfile.mkdtemp()
dbp = os.path.join(tmp, "erp.db")
db.reset(dbp)
server.DB_PATH = dbp
httpd = ThreadingHTTPServer(("127.0.0.1", 8951), server.Handler)
threading.Thread(target=httpd.serve_forever, daemon=True).start()
os.environ["ERP_URL"] = "http://127.0.0.1:8951"

from agent.loop import create_session, run_turn, resume  # noqa: E402

passed = total = 0


def check(name, ok, detail=""):
    global passed, total
    total += 1; passed += ok
    print("%-22s %s %s" % (name, "PASS" if ok else "FAIL", detail))


# 1) remember a global preference
sid = create_session()
out = run_turn(sid, "记住：以后 P1 默认找 S3，这是长期偏好")
conn = sqlite3.connect(STATE)
mem = conn.execute("SELECT key,value FROM memory WHERE scope='global'").fetchall()
conn.close()
check("remember_global", any("S3" in v for _, v in mem), str(mem))

# 2) new session uses the preference
db.reset(dbp)
sid2 = create_session()
out = run_turn(sid2, "P1 补 50 件，按我的默认供应商")
for _ in range(3):
    if out.get("status") != "awaiting_approval":
        break
    out = resume(sid2, True)
conn = sqlite3.connect(dbp)
rows = conn.execute("SELECT supplier_id FROM purchase_orders").fetchall()
conn.close()
check("preference_used", len(rows) == 1 and rows[0][0] == "S3", str(rows))

# 3) recall in the same session
out = run_turn(sid2, "我之前设过什么偏好？")
ans = (out.get("answer") or "")
check("recall_answer", "S3" in ans, ans[:60])

httpd.shutdown()
print("\n%d/%d memory checks passed" % (passed, total))
sys.exit(0 if passed == total else 1)
