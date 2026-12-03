#!/usr/bin/env python3
"""Prove approval resume works across processes (state lives in SQLite)."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def health(port):
    for _ in range(30):
        try:
            urllib.request.urlopen("http://127.0.0.1:%d/health" % port, timeout=1)
            return True
        except Exception:
            time.sleep(0.3)
    return False


def main():
    tmp = tempfile.mkdtemp()
    db = os.path.join(tmp, "erp.db")
    port = 8921
    env = dict(os.environ, PYTHONPATH=ROOT)
    server = subprocess.Popen([sys.executable, "-m", "mock_erp.server", str(port), db], cwd=ROOT, env=env)
    try:
        assert health(port), "ERP did not start"
        env.update(ERP_URL="http://127.0.0.1:%d" % port, AGENT_STATE_DB=os.path.join(tmp, "state.db"))
        run_code = ("import json; from agent.loop import run; "
                    "print('RESULT ' + json.dumps(run('P1 向 S1 补 10 件')))")
        out1 = subprocess.check_output([sys.executable, "-c", run_code], cwd=ROOT, env=env).decode()
        res1 = json.loads(out1.split("RESULT ", 1)[1].strip().splitlines()[-1])
        assert res1["status"] == "awaiting_approval", res1
        print("process 1: awaiting_approval, run_id =", res1["run_id"])
        run_id = res1["run_id"]

        resume_code = ("import json; from agent.loop import resume; "
                       "print('RESULT ' + json.dumps(resume(%r, True)))" % run_id)
        out2 = subprocess.check_output([sys.executable, "-c", resume_code], cwd=ROOT, env=env).decode()
        res2 = json.loads(out2.split("RESULT ", 1)[1].strip().splitlines()[-1])
        print("process 2: status =", res2["status"], "answer =", (res2.get("answer") or "")[:60])

        conn = sqlite3.connect(db)
        count = conn.execute("SELECT COUNT(*) FROM purchase_orders").fetchone()[0]
        conn.close()
        print("orders created:", count)
        print("CROSS-PROCESS RESUME:", "PASS" if count == 1 else "FAIL")
        sys.exit(0 if count == 1 else 1)
    finally:
        server.terminate()


if __name__ == "__main__":
    main()
