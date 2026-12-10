"""ERP-side approval validation: forged / pending / used / valid."""
import json
import os
import sqlite3
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from mock_erp import db, server

BASE = None
HTTPD = None
DBP = None


def setup_module():
    global BASE, HTTPD, DBP
    tmp = tempfile.mkdtemp()
    dbp = os.path.join(tmp, "erp.db")
    DBP = dbp
    db.reset(dbp)
    server.DB_PATH = dbp
    server.TRUST_ANY_APPROVAL = False
    HTTPD = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=HTTPD.serve_forever, daemon=True).start()
    BASE = "http://127.0.0.1:%d" % HTTPD.server_port


def teardown_module():
    HTTPD.shutdown()


def post(path, body):
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def create(approval_id, qty=1):
    return post("/purchase_orders", {"part_id": "P1", "supplier_id": "S1",
                                     "qty": qty, "approval_id": approval_id})


def test_forged_approval_is_rejected():
    code, body = create("AP-forged")
    assert code == 403
    assert "unknown approval" in body["error"]


def test_pending_approval_is_rejected():
    post("/approvals", {"id": "AP-pending", "total": 1, "max_items": 1})
    code, body = create("AP-pending")
    assert code == 403
    assert "not approved" in body["error"]


def test_approved_approval_writes_once_and_is_idempotent():
    post("/approvals", {"id": "AP-ok", "total": 1, "max_items": 1})
    post("/approvals/AP-ok/approve", {})
    code, body = create("AP-ok")
    assert code == 201
    # Replay with the same approval id returns the original order, not a new one.
    code2, body2 = create("AP-ok")
    assert code2 == 200 and body2["id"] == body["id"]


def test_expired_approval_is_rejected():
    post("/approvals", {"id": "AP-exp", "total": 1, "max_items": 1})
    post("/approvals/AP-exp/approve", {})
    conn = sqlite3.connect(DBP)
    conn.execute("UPDATE approvals SET expires_at='2000-01-01T00:00:00+00:00' WHERE id='AP-exp'")
    conn.commit(); conn.close()
    code, body = create("AP-exp")
    assert code == 403 and "expired" in body["error"]


def test_used_approval_is_rejected():
    post("/approvals", {"id": "AP-used", "total": 1, "max_items": 1})
    post("/approvals/AP-used/approve", {})
    conn = sqlite3.connect(DBP)
    conn.execute("UPDATE approvals SET used_at='2020-01-01T00:00:00+00:00' WHERE id='AP-used'")
    conn.commit(); conn.close()
    code, body = create("AP-used")
    assert code == 409 and "used" in body["error"]


def test_cancel_requires_approval():
    assert create("AP-cancel-1")[0] == 403  # no such approval
    # create a real order first
    post("/approvals", {"id": "AP-cancel-2", "total": 1, "max_items": 1})
    post("/approvals/AP-cancel-2/approve", {})
    code, order = create("AP-cancel-2")
    assert code == 201
    # cancel without approval -> rejected; order stays created
    code, body = post("/purchase_orders/%d/cancel" % order["id"], {})
    assert code == 403 and "approval_id" in body["error"]
    code, body = post("/purchase_orders/%d/cancel" % order["id"], {"approval_id": "AP-forged"})
    assert code == 403
    # cancel with its own approved approval -> success
    post("/approvals", {"id": "AP-cancel-3", "total": 1, "max_items": 1})
    post("/approvals/AP-cancel-3/approve", {})
    code, body = post("/purchase_orders/%d/cancel" % order["id"], {"approval_id": "AP-cancel-3"})
    assert code == 200 and body["status"] == "cancelled"


def test_pending_approval_expires():
    old = server.PENDING_TTL_MINUTES
    server.PENDING_TTL_MINUTES = 0
    try:
        post("/approvals", {"id": "AP-stale", "total": 1, "max_items": 1})
        code, body = post("/approvals/AP-stale/approve", {})
        assert code == 403 and "expired" in body["error"]
    finally:
        server.PENDING_TTL_MINUTES = old


def test_approval_ttl_is_configurable():
    old = server.APPROVAL_TTL_MINUTES
    server.APPROVAL_TTL_MINUTES = 0
    try:
        post("/approvals", {"id": "AP-ttl", "total": 1, "max_items": 1})
        post("/approvals/AP-ttl/approve", {})
        code, body = create("AP-ttl")
        assert code == 403 and "expired" in body["error"]
    finally:
        server.APPROVAL_TTL_MINUTES = old


def test_two_item_plan_needs_two_child_approvals():
    post("/approvals", {"id": "AP-batch", "total": 2, "max_items": 2})
    post("/approvals/AP-batch/approve", {})
    assert create("AP-batch-0")[0] == 201
    assert create("AP-batch-1")[0] == 201
    # Third write has no child approval.
    assert create("AP-batch-2")[0] == 403
