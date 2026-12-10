"""Dependency-free mock ERP HTTP server (stdlib only)."""
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

try:
    from . import db
except ImportError:  # allow `python mock_erp/server.py`
    import db

DB_PATH = "erp.db"
FAIL_WRITES = False
FAIL_PART = None
FAIL_ONCE = set()
# Test/oracle escape hatch: when True, any non-empty approval_id is accepted.
TRUST_ANY_APPROVAL = False
# Approval windows (minutes). Pending approvals expire too, so stale requests
# cannot be approved days later.
PENDING_TTL_MINUTES = int(os.environ.get("PENDING_TTL_MINUTES", "1440"))
APPROVAL_TTL_MINUTES = int(os.environ.get("APPROVAL_TTL_MINUTES", "15"))


def now():
    return datetime.now(timezone.utc).isoformat()


def _plus_minutes(minutes):
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()


def _expired(value):
    if not value:
        return False
    try:
        return datetime.fromisoformat(value) < datetime.now(timezone.utc)
    except ValueError:
        return True


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _conn(self):
        return db.connect(DB_PATH)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        conn = self._conn()
        try:
            if u.path == "/health":
                return self._send(200, {"ok": True})
            if u.path == "/inventory/alerts":
                rows = conn.execute(
                    "SELECT i.part_id, SUM(i.qty) AS qty, COALESCE(o.open_qty, 0) AS on_order, "
                    "       SUM(i.qty) + COALESCE(o.open_qty, 0) AS projected, "
                    "       p.safety_stock, p.name "
                    "FROM inventory i "
                    "JOIN parts p ON p.id = i.part_id "
                    "LEFT JOIN (SELECT part_id, SUM(qty) AS open_qty FROM purchase_orders "
                    "           WHERE status = 'created' GROUP BY part_id) o ON o.part_id = i.part_id "
                    "GROUP BY i.part_id "
                    "HAVING SUM(i.qty) + COALESCE(o.open_qty, 0) < p.safety_stock "
                    "ORDER BY i.part_id").fetchall()
                return self._send(200, [dict(r) for r in rows])
            if u.path.startswith("/inventory/"):
                pid = u.path.split("/")[2]
                rows = conn.execute(
                    "SELECT i.part_id, i.supplier_id, i.qty, p.safety_stock, "
                    "       (SELECT COALESCE(SUM(qty), 0) FROM purchase_orders "
                    "        WHERE part_id = i.part_id AND status = 'created') AS on_order "
                    "FROM inventory i JOIN parts p ON p.id = i.part_id WHERE i.part_id = ?",
                    (pid,)).fetchall()
                if not rows:
                    return self._send(404, {"error": "inventory not found"})
                return self._send(200, [dict(r) for r in rows])
            if u.path.startswith("/suppliers/"):
                sid = u.path.split("/")[2]
                row = conn.execute("SELECT * FROM suppliers WHERE id = ?", (sid,)).fetchone()
                return self._send(200, dict(row)) if row else self._send(404, {"error": "supplier not found"})
            if u.path.startswith("/parts/"):
                pid = u.path.split("/")[2]
                row = conn.execute("SELECT * FROM parts WHERE id = ?", (pid,)).fetchone()
                return self._send(200, dict(row)) if row else self._send(404, {"error": "part not found"})
            if u.path == "/prices":
                pid = (q.get("part_id") or [""])[0]
                sid = (q.get("supplier_id") or [""])[0]
                row = conn.execute("SELECT * FROM prices WHERE part_id = ? AND supplier_id = ?",
                                   (pid, sid)).fetchone()
                return self._send(200, dict(row)) if row else self._send(404, {"error": "price not found"})
            if u.path.startswith("/approvals/"):
                aid = u.path.split("/")[2]
                row = conn.execute("SELECT * FROM approvals WHERE id = ?", (aid,)).fetchone()
                return self._send(200, dict(row)) if row else self._send(404, {"error": "approval not found"})
            if u.path == "/purchase_orders":
                rows = conn.execute("SELECT * FROM purchase_orders ORDER BY id").fetchall()
                return self._send(200, [dict(r) for r in rows])
            if u.path.startswith("/purchase_orders/"):
                oid = u.path.split("/")[2]
                row = conn.execute("SELECT * FROM purchase_orders WHERE id = ?", (oid,)).fetchone()
                return self._send(200, dict(row)) if row else self._send(404, {"error": "order not found"})
            return self._send(404, {"error": "not found"})
        finally:
            conn.close()

    def do_POST(self):
        u = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self._send(400, {"error": "invalid json"})
        conn = self._conn()
        try:
            if u.path == "/approvals":
                # Register a new approval in "pending" state; the agent calls this
                # when it asks a human, so ERP - not the agent - owns the record.
                aid = body.get("id") or ""
                if not aid:
                    return self._send(422, {"error": "id required"})
                conn.execute(
                    "INSERT OR REPLACE INTO approvals (id,status,total,max_items,plan_hash,used_at,expires_at,created_at) "
                    "VALUES (?, 'pending', ?, ?, ?, NULL, ?, ?)",
                    (aid, float(body.get("total") or 0), int(body.get("max_items") or 1),
                     body.get("plan_hash"), _plus_minutes(PENDING_TTL_MINUTES), now()))
                conn.commit()
                return self._send(201, {"id": aid, "status": "pending"})
            if u.path.startswith("/approvals/") and u.path.endswith("/approve"):
                # Human approval: mark parent approved and mint one child per plan item.
                # Children are single-use, so a 2-item plan needs exactly 2 writes.
                aid = u.path.split("/")[2]
                row = conn.execute("SELECT * FROM approvals WHERE id = ?", (aid,)).fetchone()
                if not row:
                    return self._send(404, {"error": "approval not found"})
                if row["status"] != "pending":
                    return self._send(409, {"error": "approval is not pending (status=%s)" % row["status"]})
                if _expired(row["expires_at"]):
                    return self._send(403, {"error": "pending approval expired; request a new one"})
                expires = _plus_minutes(APPROVAL_TTL_MINUTES)
                conn.execute("UPDATE approvals SET status='approved', expires_at=? WHERE id=?", (expires, aid))
                for i in range(int(row["max_items"] or 1)):
                    if int(row["max_items"] or 1) > 1:
                        conn.execute(
                            "INSERT OR IGNORE INTO approvals (id,status,total,max_items,plan_hash,used_at,expires_at,created_at) "
                            "VALUES (?, 'approved', 0, 1, ?, NULL, ?, ?)",
                            ("%s-%d" % (aid, i), row["plan_hash"], expires, now()))
                conn.commit()
                return self._send(200, {"id": aid, "status": "approved"})
            if u.path.startswith("/approvals/") and u.path.endswith("/reject"):
                aid = u.path.split("/")[2]
                conn.execute("UPDATE approvals SET status='rejected' WHERE id=?", (aid,))
                conn.commit()
                return self._send(200, {"id": aid, "status": "rejected"})
            if u.path == "/purchase_orders":
                return self._create_order(conn, body)
            if u.path.endswith("/cancel") and u.path.startswith("/purchase_orders/"):
                oid = u.path.split("/")[2]
                approval_id = body.get("approval_id") or ""
                if not approval_id:
                    return self._send(403, {"error": "approval_id required for cancel"})
                row = conn.execute("SELECT * FROM purchase_orders WHERE id = ?", (oid,)).fetchone()
                if not row:
                    return self._send(404, {"error": "order not found"})
                if row["status"] != "created":
                    return self._send(409, {"error": "order not cancellable", "status": row["status"]})
                err = self._consume_approval(conn, approval_id)
                if err:
                    return self._send(*err)
                conn.execute("UPDATE purchase_orders SET status = 'cancelled' WHERE id = ?", (oid,))
                conn.execute("INSERT INTO audit VALUES (NULL, ?, 'cancel_order', ?, 'ok')",
                             (now(), json.dumps({"order_id": int(oid), "approval_id": approval_id})))
                conn.commit()
                return self._send(200, {"id": int(oid), "status": "cancelled"})
            return self._send(404, {"error": "not found"})
        finally:
            conn.close()

    def _consume_approval(self, conn, approval_id):
        """Validate and consume one approval; returns None or (code, payload).

        ERP is the trust boundary: the agent may forge an id, replay one, or
        come back after expiry, so every write must pass these checks.
        """
        if TRUST_ANY_APPROVAL:
            return None
        appr = conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
        if not appr:
            return 403, {"error": "unknown approval_id"}
        if appr["status"] != "approved":
            return 403, {"error": "approval not approved (status=%s)" % appr["status"]}
        if appr["used_at"]:
            return 409, {"error": "approval already used"}
        if _expired(appr["expires_at"]):
            return 403, {"error": "approval expired"}
        conn.execute("UPDATE approvals SET used_at = ? WHERE id = ?", (now(), approval_id))
        return None

    def _create_order(self, conn, body):
        """Validate business rules, then approval authenticity, then write.

        Order matters: idempotent replay must return the original order before
        the single-use check, otherwise a network retry looks like a replay attack.
        """
        if FAIL_WRITES:
            return self._send(500, {"error": "downstream timeout (simulated)"})
        part_id = body.get("part_id")
        supplier_id = body.get("supplier_id")
        qty = body.get("qty")
        approval_id = body.get("approval_id") or ""
        if not approval_id:
            return self._send(403, {"error": "approval_id required"})
        if not isinstance(qty, int) or qty < 1:
            return self._send(422, {"error": "qty must be a positive integer"})
        supplier = conn.execute("SELECT * FROM suppliers WHERE id = ?", (supplier_id,)).fetchone()
        if not supplier:
            return self._send(404, {"error": "supplier not found"})
        if supplier["status"] != "active":
            return self._send(409, {"error": "supplier inactive"})
        if FAIL_ONCE and part_id in FAIL_ONCE:
            FAIL_ONCE.discard(part_id)
            return self._send(500, {"error": "downstream failure once for %s (simulated)" % part_id})
        if FAIL_PART and part_id == FAIL_PART:
            return self._send(500, {"error": "downstream failure for %s (simulated)" % part_id})
        part = conn.execute("SELECT * FROM parts WHERE id = ?", (part_id,)).fetchone()
        if not part:
            return self._send(404, {"error": "part not found"})
        price = conn.execute("SELECT unit_price FROM prices WHERE part_id = ? AND supplier_id = ?",
                             (part_id, supplier_id)).fetchone()
        if not price:
            return self._send(409, {"error": "no price for supplier/part"})
        existing = conn.execute("SELECT * FROM purchase_orders WHERE approval_id = ?",
                                (approval_id,)).fetchone()
        if existing:
            # Idempotent replay: same approval id returns the original order.
            return self._send(200, {**dict(existing), "idempotent": True})
        err = self._consume_approval(conn, approval_id)
        if err:
            return self._send(*err)
        cur = conn.execute(
            "INSERT INTO purchase_orders (part_id, supplier_id, qty, unit_price, status, approval_id, created_at) "
            "VALUES (?, ?, ?, ?, 'created', ?, ?)",
            (part_id, supplier_id, qty, price["unit_price"], approval_id, now()))
        oid = cur.lastrowid
        conn.execute("INSERT INTO audit VALUES (NULL, ?, 'create_order', ?, 'ok')",
                     (now(), json.dumps({"order_id": oid, "approval_id": approval_id})))
        conn.commit()
        row = conn.execute("SELECT * FROM purchase_orders WHERE id = ?", (oid,)).fetchone()
        return self._send(201, dict(row))


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8901
    if len(sys.argv) > 2:
        global DB_PATH
        DB_PATH = sys.argv[2]
    if not os.path.exists(DB_PATH):
        db.reset(DB_PATH)
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print("mock ERP on http://127.0.0.1:%d (db=%s)" % (port, DB_PATH), flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
