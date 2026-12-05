#!/usr/bin/env python3
"""Zero-dependency web UI for the ERP agent."""
import json
import os
import pathlib
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

ERP_PORT = 8901
WEB_PORT = 8080
os.environ.setdefault("ERP_URL", "http://127.0.0.1:%d" % ERP_PORT)
os.environ.setdefault("AGENT_STATE_DB", str(ROOT / "webapp" / "state.db"))

from mock_erp import db, server as erp_server  # noqa: E402
from agent.loop import create_session, run_turn, resume  # noqa: E402

RUNS_DIR = ROOT / "logs" / "runs"


def ensure_erp():
    try:
        urllib.request.urlopen(os.environ["ERP_URL"] + "/health", timeout=1)
        return
    except Exception:
        pass
    dbp = str(ROOT / "webapp" / "erp.db")
    if not os.path.exists(dbp):
        db.reset(dbp)
    erp_server.DB_PATH = dbp
    httpd = ThreadingHTTPServer(("127.0.0.1", ERP_PORT), erp_server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    time.sleep(0.5)


def erp_get(path):
    with urllib.request.urlopen(os.environ["ERP_URL"] + path, timeout=5) as r:
        return json.loads(r.read().decode())


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False), "application/json")

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            return self._send(200, (ROOT / "webapp" / "index.html").read_text(), "text/html; charset=utf-8")
        if self.path.startswith("/api/orders"):
            try:
                return self._json(200, erp_get("/purchase_orders"))
            except Exception as e:
                return self._json(500, {"error": str(e)})
        if self.path.startswith("/api/trace"):
            sid = self.path.split("session=")[-1].split("&")[0]
            events = []
            p = RUNS_DIR / ("%s.jsonl" % sid)
            if p.exists():
                events = [json.loads(l) for l in p.read_text().splitlines() if l.strip()]
            summary = {}
            sp = RUNS_DIR / ("%s.summary.json" % sid)
            if sp.exists():
                summary = json.loads(sp.read_text())
            return self._json(200, {"events": events[-80:], "summary": summary})
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self._json(400, {"error": "invalid json"})
        try:
            if self.path == "/api/chat":
                sid = body.get("session") or create_session()
                out = run_turn(sid, body.get("message", ""))
                return self._json(200, {"session": sid, **_public(out)})
            if self.path == "/api/approve":
                out = resume(body["session"], bool(body.get("approved")), comment=body.get("comment", ""))
                return self._json(200, _public(out))
        except Exception as e:
            return self._json(500, {"error": str(e)})
        return self._json(404, {"error": "not found"})


def _public(out):
    return {
        "status": out.get("status"), "answer": out.get("answer"),
        "question": out.get("question"), "approval_id": out.get("approval_id"),
        "run_id": out.get("run_id"), "steps": out.get("steps"),
        "usage": out.get("usage"), "elapsed_s": out.get("elapsed_s"),
    }


def main():
    ensure_erp()
    print("ERP agent UI: http://127.0.0.1:%d" % WEB_PORT, flush=True)
    ThreadingHTTPServer(("127.0.0.1", WEB_PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
