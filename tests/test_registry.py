import pytest
import tool_registry as R


def test_openai_and_mcp_views_are_consistent():
    oa = {t["function"]["name"]: t for t in R.openai_tools()}
    mcp = {t["name"]: t for t in R.mcp_tools()}
    assert len(oa) == len(R.TOOLS)
    assert set(mcp) == {n for n, s in R.TOOLS.items() if s["remote"]}
    for name, spec in R.TOOLS.items():
        assert spec["parameters"]["type"] == "object"


def test_write_requires_approval():
    with pytest.raises(R.ToolError):
        R.guard("create_purchase_order", "EXECUTING", {"part_id": "P1", "supplier_id": "S1", "qty": 1})


def test_write_requires_execution_state():
    with pytest.raises(R.ToolError):
        R.guard("create_purchase_order", "AWAITING_APPROVAL",
                {"part_id": "P1", "supplier_id": "S1", "qty": 1, "approval_id": "AP-1"})


def test_write_allowed_in_executing():
    spec = R.guard("create_purchase_order", "EXECUTING",
                   {"part_id": "P1", "supplier_id": "S1", "qty": 1, "approval_id": "AP-1"})
    assert spec["side_effect"] == "write"


def test_unknown_tool_rejected():
    with pytest.raises(R.ToolError):
        R.guard("no_such_tool", "EXECUTING", {})
