"""Concurrency tests for dashboard widget resize and reorder."""

import pytest

from tracer.models.dashboard import Dashboard, DashboardWidget


def _make_widget(dashboard, user, name, position, width):
    return DashboardWidget.objects.create(
        dashboard=dashboard,
        name=name,
        position=position,
        width=width,
        height=4,
        query_config={},
        chart_config={},
        created_by=user,
    )


@pytest.mark.django_db
class TestDashboardWidgetReorderConcurrency:
    def test_patching_resized_pair_preserves_concurrent_edit_to_other_widget(
        self, auth_client, workspace, user
    ):
        dashboard = Dashboard.objects.create(
            workspace=workspace,
            name="Concurrent Resize",
            created_by=user,
            updated_by=user,
        )
        w_a = _make_widget(dashboard, user, "A", 0, 6)
        w_b = _make_widget(dashboard, user, "B", 1, 6)
        w_c = _make_widget(dashboard, user, "C", 2, 12)

        # Member 2 updates C's width concurrently.
        resp_c = auth_client.patch(
            f"/tracer/dashboard/{dashboard.id}/widgets/{w_c.id}/",
            {"width": 4},
            format="json",
        )
        assert resp_c.status_code == 200

        # Member 1 resizes only A and B via per-widget PATCH.
        resp_a = auth_client.patch(
            f"/tracer/dashboard/{dashboard.id}/widgets/{w_a.id}/",
            {"width": 5},
            format="json",
        )
        resp_b = auth_client.patch(
            f"/tracer/dashboard/{dashboard.id}/widgets/{w_b.id}/",
            {"width": 7},
            format="json",
        )
        assert resp_a.status_code == 200
        assert resp_b.status_code == 200

        w_a.refresh_from_db()
        w_b.refresh_from_db()
        w_c.refresh_from_db()
        assert w_a.width == 5
        assert w_b.width == 7
        assert w_c.width == 4

    def test_reorder_rejects_stale_expected_updated_at_with_409(
        self, auth_client, workspace, user
    ):
        dashboard = Dashboard.objects.create(
            workspace=workspace,
            name="Stale Reorder",
            created_by=user,
            updated_by=user,
        )
        w_a = _make_widget(dashboard, user, "A", 0, 6)
        w_b = _make_widget(dashboard, user, "B", 1, 6)
        w_c = _make_widget(dashboard, user, "C", 2, 12)
        stale_updated_at = dashboard.updated_at.isoformat()

        # Concurrent edit advances dashboard.updated_at and sets C width to 4.
        resp_c = auth_client.patch(
            f"/tracer/dashboard/{dashboard.id}/widgets/{w_c.id}/",
            {"width": 4},
            format="json",
        )
        assert resp_c.status_code == 200

        # Reorder carrying the stale layout timestamp must fail with 409.
        resp = auth_client.post(
            f"/tracer/dashboard/{dashboard.id}/widgets/reorder/",
            {
                "expected_updated_at": stale_updated_at,
                "order": [
                    {"id": str(w_a.id), "width": 5},
                    {"id": str(w_b.id), "width": 7},
                    {"id": str(w_c.id), "width": 12},
                ],
            },
            format="json",
        )
        assert resp.status_code == 409

        w_c.refresh_from_db()
        assert w_c.width == 4

    def test_reorder_succeeds_with_current_expected_updated_at(
        self, auth_client, workspace, user
    ):
        dashboard = Dashboard.objects.create(
            workspace=workspace,
            name="Fresh Reorder",
            created_by=user,
            updated_by=user,
        )
        w_a = _make_widget(dashboard, user, "A", 0, 6)
        w_b = _make_widget(dashboard, user, "B", 1, 6)
        dashboard.refresh_from_db()

        resp = auth_client.post(
            f"/tracer/dashboard/{dashboard.id}/widgets/reorder/",
            {
                "expected_updated_at": dashboard.updated_at.isoformat(),
                "order": [
                    {"id": str(w_b.id), "width": 8},
                    {"id": str(w_a.id), "width": 4},
                ],
            },
            format="json",
        )
        assert resp.status_code == 200

        w_a.refresh_from_db()
        w_b.refresh_from_db()
        assert w_b.position == 0
        assert w_b.width == 8
        assert w_a.position == 1
        assert w_a.width == 4

    def test_reorder_rejects_invalid_expected_updated_at_with_400(
        self, auth_client, workspace, user
    ):
        dashboard = Dashboard.objects.create(
            workspace=workspace,
            name="Invalid Timestamp",
            created_by=user,
            updated_by=user,
        )
        w_a = _make_widget(dashboard, user, "A", 0, 12)

        resp = auth_client.post(
            f"/tracer/dashboard/{dashboard.id}/widgets/reorder/",
            {
                "expected_updated_at": "not-a-timestamp",
                "order": [{"id": str(w_a.id), "width": 12}],
            },
            format="json",
        )
        assert resp.status_code == 400
