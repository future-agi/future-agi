"""Unmocked DB-backed API tests for monitor creation, listing, bulk mute/unmute, and delete."""

from __future__ import annotations

import pytest
from rest_framework import status

from tracer.models.monitor import UserAlertMonitor


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_monitor_create_list_bulk_mute_unmute_select_all_and_delete(
    auth_client, observe_project
):
    """End-to-end DB-backed API flow without mocking monitor querysets or views."""
    for name, metric_type in (
        ("Alpha Latency Monitor", "count_of_errors"),
        ("Beta Error Monitor", "count_of_errors"),
    ):
        resp = auth_client.post(
            "/tracer/user-alerts/",
            {
                "project": str(observe_project.id),
                "name": name,
                "metric_type": metric_type,
                "threshold_operator": "greater_than",
                "threshold_type": "static",
                "critical_threshold_value": 1.0,
                "alert_frequency": 60,
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content

    # List monitors and confirm both appear with valid status
    list_resp = auth_client.get("/tracer/user-alerts/list_monitors/")
    assert list_resp.status_code == status.HTTP_200_OK, list_resp.content
    listed = list_resp.json()["result"]["table"]
    by_name = {row["name"]: row for row in listed}
    assert "Alpha Latency Monitor" in by_name
    assert "Beta Error Monitor" in by_name
    assert by_name["Alpha Latency Monitor"]["status"] == "healthy"
    assert by_name["Beta Error Monitor"]["status"] == "healthy"

    alpha = UserAlertMonitor.objects.get(name="Alpha Latency Monitor")
    beta = UserAlertMonitor.objects.get(name="Beta Error Monitor")
    both_ids = [str(alpha.id), str(beta.id)]

    # Bulk-mute both by explicit IDs
    mute_resp = auth_client.post(
        "/tracer/user-alerts/bulk-mute/",
        {"ids": both_ids, "is_mute": True},
        format="json",
    )
    assert mute_resp.status_code == status.HTTP_200_OK, mute_resp.content
    alpha.refresh_from_db()
    beta.refresh_from_db()
    assert alpha.is_mute is True
    assert beta.is_mute is True

    # Bulk-unmute both by explicit IDs
    unmute_resp = auth_client.post(
        "/tracer/user-alerts/bulk-mute/",
        {"ids": both_ids, "is_mute": False},
        format="json",
    )
    assert unmute_resp.status_code == status.HTTP_200_OK, unmute_resp.content
    alpha.refresh_from_db()
    beta.refresh_from_db()
    assert alpha.is_mute is False
    assert beta.is_mute is False

    # Bulk-mute using select_all + search_text so only Alpha is muted
    filtered_mute = auth_client.post(
        "/tracer/user-alerts/bulk-mute/",
        {"select_all": True, "search_text": "Alpha", "is_mute": True},
        format="json",
    )
    assert filtered_mute.status_code == status.HTTP_200_OK, filtered_mute.content
    alpha.refresh_from_db()
    beta.refresh_from_db()
    assert alpha.is_mute is True
    assert beta.is_mute is False

    # Bulk-delete using select_all + exclude_ids so Alpha is soft-deleted while Beta remains active
    partial_delete_resp = auth_client.delete(
        "/tracer/user-alerts/",
        {"select_all": True, "exclude_ids": [str(beta.id)]},
        format="json",
    )
    assert partial_delete_resp.status_code == status.HTTP_200_OK, (
        partial_delete_resp.content
    )
    alpha.refresh_from_db()
    beta.refresh_from_db()
    assert alpha.deleted is True
    assert beta.deleted is False

    # Confirm Beta is still listed and Alpha is excluded
    post_partial_list = auth_client.get("/tracer/user-alerts/list_monitors/")
    assert post_partial_list.status_code == status.HTTP_200_OK, (
        post_partial_list.content
    )
    remaining_names = {
        row["name"] for row in post_partial_list.json()["result"]["table"]
    }
    assert "Alpha Latency Monitor" not in remaining_names
    assert "Beta Error Monitor" in remaining_names

    # Delete remaining monitor via select_all
    final_delete_resp = auth_client.delete(
        "/tracer/user-alerts/",
        {"select_all": True},
        format="json",
    )
    assert final_delete_resp.status_code == status.HTTP_200_OK, (
        final_delete_resp.content
    )
    assert UserAlertMonitor.objects.filter(id__in=both_ids, deleted=False).count() == 0
