import pytest

import agent.plan as P


def test_preflight_rejects_expired_child(monkeypatch):
    monkeypatch.setattr(P, "_erp_get", lambda path: {
        "id": path.rsplit("/", 1)[-1], "status": "approved",
        "used_at": None, "expires_at": "2000-01-01T00:00:00+00:00"})
    with pytest.raises(ValueError, match="expired"):
        P._preflight("AP-x", [{"part_id": "P1"}, {"part_id": "P5"}])


def test_preflight_passes_valid_children(monkeypatch):
    monkeypatch.setattr(P, "_erp_get", lambda path: {
        "id": path.rsplit("/", 1)[-1], "status": "approved",
        "used_at": None, "expires_at": "2999-01-01T00:00:00+00:00"})
    P._preflight("AP-x", [{"part_id": "P1"}])
