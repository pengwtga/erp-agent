#!/usr/bin/env python3
"""Run one task and verify the explicit state transitions."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["ERP_URL"] = "http://127.0.0.1:8933"
os.environ["AGENT_STATE_DB"] = os.path.join(tempfile.mkdtemp(), "state.db")
os.environ["PYTHONPATH"] = ROOT

from mock_erp import db, server  # noqa: E402

tmp = tempfile.mkdtemp()
dbp = os.path.join(tmp, "erp.db")
db.reset(dbp)
server.DB_PATH = dbp
httpd = ThreadingHTTPServer(("127.0.0.1", 8933), server.Handler)
threading.Thread(target=httpd.serve_forever, daemon=True).start()

from agent.loop import run, resume  # noqa: E402

out = run("P1 向 S1 补 10 件，P5 向 S1 补 15 件，总预算 10 万")
for _ in range(3):
    if out.get("status") != "awaiting_approval":
        break
    out = resume(out["run_id"], True)

conn = sqlite3.connect(os.environ["AGENT_STATE_DB"])
rows = conn.execute("SELECT from_state, to_state FROM transitions ORDER BY rowid").fetchall()
conn.close()
httpd.shutdown()

seq = [r[1] for r in rows]
print("transitions:", " -> ".join(["NEW"] + seq))
need = ["REQUESTED", "PLANNED", "AWAITING_APPROVAL", "EXECUTING", "RECONCILING", "DONE"]
ok = all(s in seq for s in need)
print("STATE MACHINE:", "PASS" if ok else "FAIL", "| final status:", out.get("status"))
sys.exit(0 if ok else 1)
