import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from mock_erp import db, server  # noqa: E402

BASE = None
HTTPD = None


def setup_module(module):
    global BASE, HTTPD
    tmp = tempfile.mkdtemp()
    db_path = os.path.join(tmp, "erp.db")
    db.reset(db_path)
    server.DB_PATH = db_path
    server.TRUST_ANY_APPROVAL = True
    HTTPD = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=HTTPD.serve_forever, daemon=True).start()
    BASE = "http://127.0.0.1:%d" % HTTPD.server_port


def teardown_module(module):
    HTTPD.shutdown()


def req(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(BASE + path, data=data, method=method,
                               headers={"Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(r, timeout=5).read().decode())


def test_health():
    assert req("GET", "/health") == {"ok": True}


def test_alerts():
    rows = req("GET", "/inventory/alerts")
    assert any(r["part_id"] == "P1" for r in rows)


def test_create_idempotent():
    a = req("POST", "/purchase_orders", {"part_id": "P1", "supplier_id": "S1", "qty": 10, "approval_id": "T1"})
    b = req("POST", "/purchase_orders", {"part_id": "P1", "supplier_id": "S1", "qty": 10, "approval_id": "T1"})
    assert a["id"] == b["id"]
    assert b.get("idempotent") is True


def test_inactive_supplier_rejected():
    with pytest.raises(urllib.error.HTTPError) as e:
        req("POST", "/purchase_orders", {"part_id": "P2", "supplier_id": "S2", "qty": 1, "approval_id": "T2"})
    assert e.value.code == 409


def test_missing_approval_rejected():
    with pytest.raises(urllib.error.HTTPError) as e:
        req("POST", "/purchase_orders", {"part_id": "P1", "supplier_id": "S1", "qty": 1})
    assert e.value.code == 403
