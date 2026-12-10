"""Plan execution and reconciliation."""
import json
from datetime import datetime, timezone

from agent.store import _erp_get, _get_approval, _plan_hash


def _preflight(approval_id, plan):
    """Check every child approval before the first write.

    Without this, a plan can write item 0 and then discover item 1 expired,
    leaving a half-executed batch.
    """
    ids = ["%s-%d" % (approval_id, i) for i in range(len(plan))] if len(plan) > 1 else [approval_id]
    for aid in ids:
        appr = _erp_get("/approvals/%s" % aid)
        if appr.get("status") != "approved":
            raise ValueError("preflight: %s is %s" % (aid, appr.get("status")))
        if appr.get("used_at"):
            raise ValueError("preflight: %s already used" % aid)
        exp = appr.get("expires_at")
        if exp and datetime.fromisoformat(exp) < datetime.now(timezone.utc):
            raise ValueError("preflight: %s expired" % aid)

def _reconcile(plan, results):
    detail = []
    for idx, item in enumerate(plan):
        r = results[idx]
        if not r.get("ok"):
            detail.append({"item": item, "status": "missing", "error": r.get("error")})
            continue
        order = r["order"]
        ok = (int(order.get("qty", -1)) == int(item["qty"])
              and abs(float(order.get("unit_price", -1)) - float(item["unit_price"])) < 1e-6
              and order.get("status") == "created")
        detail.append({"item": item, "order_id": order.get("id"),
                       "status": "ok" if ok else "mismatch"})
    return {"ok": all(d["status"] == "ok" for d in detail), "items": detail}

def _execute_plan(approval_id, client):
    """Execute the approved plan, one child approval per item.

    Recomputes the plan hash first: if the plan changed after approval, the
    approval is no longer valid and we refuse to write.

    NOTE: used_at / expires_at are enforced by ERP in _create_order, not here.
    The agent is untrusted; local state is only a fast-fail hint. Even if this
    function skipped every check, ERP would still reject an expired/used
    approval when each child write arrives.
    """
    appr = _get_approval(approval_id)
    if not appr:
        raise ValueError("plan not found: %s" % approval_id)
    payload = json.loads(appr["payload_json"])
    if appr["status"] != "approved":
        raise ValueError("plan not approved (status=%s)" % appr["status"])
    plan = payload.get("plan") or []
    expected = payload.get("plan_hash")
    if expected and expected != _plan_hash(plan):
        raise ValueError("plan hash mismatch: plan changed after approval")
    _preflight(approval_id, plan)
    results = []
    for idx, item in enumerate(plan):
        try:
            out = client.call("create_purchase_order", {
                "part_id": item["part_id"], "supplier_id": item["supplier_id"],
                "qty": int(item["qty"]), "approval_id": "%s-%d" % (approval_id, idx)})
            results.append({"ok": True, "order": out})
        except Exception as e:
            results.append({"ok": False, "item": item, "error": str(e)})
    return {"approval_id": approval_id, "executed": len(results),
            "failed": sum(1 for r in results if not r["ok"]), "results": results,
            "reconcile": _reconcile(plan, results)}
