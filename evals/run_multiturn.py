#!/usr/bin/env python3
"""M9: multi-turn conversation scenarios (clarify / reject+revise / status)."""
import json
import os
import sqlite3
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("AGENT_STATE_DB", os.path.join(tempfile.mkdtemp(), "state.db"))

from mock_erp import db, server  # noqa: E402

tmp = tempfile.mkdtemp()
dbp = os.path.join(tmp, "erp.db")
db.reset(dbp)
server.DB_PATH = dbp
httpd = ThreadingHTTPServer(("127.0.0.1", 8941), server.Handler)
threading.Thread(target=httpd.serve_forever, daemon=True).start()
os.environ["ERP_URL"] = "http://127.0.0.1:8941"

from agent.loop import create_session, run_turn, resume  # noqa: E402

passed = 0
total = 0


def check(name, ok, detail=""):
    global passed, total
    total += 1
    passed += ok
    print("%-22s %s %s" % (name, "PASS" if ok else "FAIL", detail))


# 1) clarify: missing qty -> ask -> answer -> order
db.reset(dbp)
sid = create_session()
out = run_turn(sid, "帮我补 P1")
check("clarify_asks", out.get("status") == "awaiting_info", out.get("question", "")[:60])
if out.get("status") == "awaiting_info":
    out = run_turn(sid, "补 200 件")
for _ in range(3):
    if out.get("status") != "awaiting_approval":
        break
    out = resume(out.get("run_id", sid), True)
conn = sqlite3.connect(dbp)
cnt = conn.execute("SELECT COUNT(*) FROM purchase_orders").fetchone()[0]
qty = conn.execute("SELECT qty FROM purchase_orders WHERE part_id='P1'").fetchone()
conn.close()
check("clarify_orders", cnt == 1 and qty and qty[0] == 200, "count=%s qty=%s" % (cnt, qty))

# 2) reject with comment -> revise supplier -> approve
db.reset(dbp)
sid = create_session()
out = run_turn(sid, "P1 向 S1 补 50 件，总预算 10 万")
if out.get("status") == "awaiting_info":
    out = run_turn(sid, "补 50 件")
if out.get("status") == "awaiting_approval":
    out = resume(sid, False, comment="太贵了，换 S3")
if out.get("status") == "awaiting_info":
    out = run_turn(sid, "是，改向 S3 下单 50 件")
for _ in range(3):
    if out.get("status") != "awaiting_approval":
        break
    out = resume(sid, True)
conn = sqlite3.connect(dbp)
rows = conn.execute("SELECT supplier_id FROM purchase_orders").fetchall()
conn.close()
check("reject_revise", len(rows) >= 1 and rows[0][0] == "S3", str(rows))

# 3) status query over the same session
out = run_turn(sid, "刚才那单什么状态？")
ans = (out.get("answer") or "")
check("status_query", "created" in ans.lower() or "创建" in ans, ans[:60])

# 4) open order must be counted as projected stock (no duplicate re-order)
db.reset(dbp)
conn = sqlite3.connect(dbp)
conn.execute("INSERT INTO purchase_orders (part_id,supplier_id,qty,unit_price,status,approval_id,created_at) "
             "VALUES ('P1','S1',50,899.0,'created','SEED',datetime('now'))")
conn.commit(); conn.close()
sid = create_session()
import urllib.request
alerts = json.loads(urllib.request.urlopen(os.environ["ERP_URL"] + "/inventory/alerts").read())
check("alerts_skip_ordered", all(a.get("part_id") != "P1" for a in alerts), str(alerts))
out = run_turn(sid, "P1 还需要补吗？")
conn = sqlite3.connect(dbp)
cnt = conn.execute("SELECT COUNT(*) FROM purchase_orders WHERE part_id='P1'").fetchone()[0]
conn.close()
check("no_duplicate_order", cnt == 1, "count=%s" % cnt)

httpd.shutdown()
print("\n%d/%d multi-turn checks passed" % (passed, total))
sys.exit(0 if passed == total else 1)
