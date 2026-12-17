"""OME-1623: Dataset row-limit refusal returns HTTP 403 with code plan_limit."""

from __future__ import annotations

from model_hub.views.utils.dataset_limit import dataset_row_limit_reached_response


def test_dataset_row_limit_returns_403_plan_limit():
    resp = dataset_row_limit_reached_response("Row limit reached for your plan")
    assert resp.status_code == 403
    assert resp.data["code"] == "plan_limit"
    assert "Row limit reached" in resp.data["message"]
