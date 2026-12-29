"""Dashboard 'today'/'yesterday' presets resolve to the viewer's local day."""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tracer.models.dashboard import Dashboard, DashboardWidget
from tracer.serializers.dashboard import DashboardQuerySerializer
from tracer.services.clickhouse.query_builders import dashboard as dashboard_module
from tracer.services.clickhouse.query_builders import (
    dataset_dashboard as dataset_module,
)
from tracer.services.clickhouse.query_builders import (
    simulation_dashboard as simulation_module,
)
from tracer.services.clickhouse.query_builders.dashboard import (
    DashboardQueryBuilder,
    resolve_calendar_preset,
)
from tracer.services.clickhouse.query_builders.dataset_dashboard import (
    DatasetQueryBuilder,
)
from tracer.services.clickhouse.query_builders.simulation_dashboard import (
    SimulationQueryBuilder,
)
from tracer.views.dashboard import DashboardReadQuerySerializer, DashboardWidgetViewSet

# now (UTC), zone -> today start, yesterday start, yesterday end (all UTC).
# The frontend getDateRange test reads the same fixture, so a change on one
# side fails the other side's test.
CALENDAR_DAY_FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "api_contracts"
    / "dashboards"
    / "calendar-day-cases.json"
)
CALENDAR_DAY_CASES = [
    (
        case["now"],
        case["zone"],
        case["today_start"],
        case["yesterday_start"],
        case["yesterday_end"],
    )
    for case in json.loads(CALENDAR_DAY_FIXTURE.read_text())["cases"]
]

LA = "America/Los_Angeles"
FROZEN_NOW = "2026-01-15T01:00:00Z"
LA_TODAY_START = "2026-01-14T08:00:00Z"
LA_YESTERDAY = ("2026-01-13T08:00:00Z", "2026-01-14T07:59:59.999999Z")

LATENCY_METRIC = {
    "id": "latency",
    "name": "latency",
    "type": "system_metric",
    "aggregation": "avg",
    "source": "traces",
}


def _utc(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _as_utc(value: datetime | str) -> datetime:
    parsed = _utc(value) if isinstance(value, str) else value
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


class FrozenDateTime(datetime):
    current = _utc(FROZEN_NOW)

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> datetime:  # type: ignore[override]
        if tz is None:
            return cls.current.replace(tzinfo=None)
        return cls.current.astimezone(tz)


def _query_body(time_range: dict) -> dict:
    return {
        "project_ids": [],
        "granularity": "hour",
        "time_range": time_range,
        "metrics": [dict(LATENCY_METRIC)],
    }


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("now", "zone", "today_start", "yesterday_start", "yesterday_end"),
    CALENDAR_DAY_CASES,
)
def test_resolve_calendar_preset_matches_literal_table(
    now, zone, today_start, yesterday_start, yesterday_end
):
    now_dt = _utc(now)

    assert resolve_calendar_preset("today", zone, now_dt) == (
        _utc(today_start),
        now_dt,
    )
    assert resolve_calendar_preset("yesterday", zone, now_dt) == (
        _utc(yesterday_start),
        _utc(yesterday_end),
    )


@pytest.mark.unit
def test_resolve_calendar_preset_without_zone_keeps_utc_days():
    now_dt = _utc(FROZEN_NOW)

    assert resolve_calendar_preset("today", None, now_dt) == (
        _utc("2026-01-15T00:00:00Z"),
        now_dt,
    )
    assert resolve_calendar_preset("yesterday", None, now_dt) == (
        _utc("2026-01-14T00:00:00Z"),
        _utc("2026-01-14T23:59:59.999999Z"),
    )


@pytest.mark.unit
def test_resolve_calendar_preset_accepts_legacy_zone_link():
    now_dt = _utc("2026-01-15T20:00:00Z")

    assert resolve_calendar_preset("today", "Asia/Calcutta", now_dt) == (
        _utc("2026-01-15T18:30:00Z"),
        now_dt,
    )
    assert resolve_calendar_preset("yesterday", "Asia/Calcutta", now_dt) == (
        _utc("2026-01-14T18:30:00Z"),
        _utc("2026-01-15T18:29:59.999999Z"),
    )


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    "builder_cls", [DashboardQueryBuilder, DatasetQueryBuilder, SimulationQueryBuilder]
)
def test_every_builder_resolves_the_viewer_day(monkeypatch, builder_cls):
    for module in (dashboard_module, dataset_module, simulation_module):
        monkeypatch.setattr(module, "datetime", FrozenDateTime)

    today_config = _query_body({"preset": "today", "timezone": LA})
    yesterday_config = _query_body({"preset": "yesterday", "timezone": LA})

    today = builder_cls(today_config).parse_time_range()
    yesterday = builder_cls(yesterday_config).parse_time_range()

    assert today == (_utc(LA_TODAY_START), _utc(FROZEN_NOW))
    assert yesterday == (_utc(LA_YESTERDAY[0]), _utc(LA_YESTERDAY[1]))


# ---------------------------------------------------------------------------
# Serializers
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_read_serializer_accepts_zone_with_calendar_preset():
    serializer = DashboardReadQuerySerializer(
        data=_query_body({"preset": "today", "timezone": LA})
    )

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["time_range"] == {
        "preset": "today",
        "timezone": LA,
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    "time_range",
    [
        {"preset": "today", "timezone": "Not/AZone"},
        {"preset": "today", "timezone": "America"},
        {"preset": "7D", "timezone": LA},
        {
            "preset": "today",
            "timezone": LA,
            "custom_start": "2026-01-14T00:00:00Z",
            "custom_end": "2026-01-15T00:00:00Z",
        },
    ],
)
def test_read_serializer_rejects_invalid_zone_use(time_range):
    serializer = DashboardReadQuerySerializer(data=_query_body(time_range))

    assert not serializer.is_valid()
    assert "time_range" in serializer.errors


@pytest.mark.django_db
def test_stored_serializer_rejects_zone():
    serializer = DashboardQuerySerializer(
        data=_query_body({"preset": "today", "timezone": "UTC"})
    )

    assert not serializer.is_valid()
    assert "time_range" in serializer.errors


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


@pytest.fixture
def frozen_window_clock(monkeypatch):
    # The view freezes the window with DatasetQueryBuilder; later builders
    # receive concrete bounds.
    monkeypatch.setattr(dataset_module, "datetime", FrozenDateTime)


@pytest.fixture
def zone_dashboard(db, workspace, user):
    return Dashboard.objects.create(
        workspace=workspace,
        name="Zone Dashboard",
        created_by=user,
        updated_by=user,
    )


@pytest.mark.django_db
@patch("tracer.views.dashboard._read_dashboard_snapshot", return_value=None)
@patch("tracer.views.dashboard.V2AnalyticsQueryService")
def test_query_endpoint_uses_the_request_zone(
    mock_analytics_cls, _snapshot, auth_client, frozen_window_clock
):
    mock_service = MagicMock()
    mock_service.execute_ch_query.return_value = MagicMock(data=[])
    mock_analytics_cls.return_value = mock_service

    zoned = auth_client.post(
        "/tracer/dashboard/query/",
        _query_body({"preset": "today", "timezone": LA}),
        format="json",
    )
    bare = auth_client.post(
        "/tracer/dashboard/query/",
        _query_body({"preset": "today"}),
        format="json",
    )

    assert zoned.status_code == 200, zoned.content
    assert bare.status_code == 200, bare.content
    assert datetime.fromisoformat(
        zoned.json()["result"]["time_range"]["start"]
    ) == _utc(LA_TODAY_START)
    assert datetime.fromisoformat(bare.json()["result"]["time_range"]["start"]) == _utc(
        "2026-01-15T00:00:00Z"
    )


@pytest.mark.django_db
def test_widget_save_rejects_zone_and_stores_nothing(auth_client, zone_dashboard):
    def _save(time_range):
        return auth_client.post(
            f"/tracer/dashboard/{zone_dashboard.id}/widgets/",
            {
                "name": "Zoned",
                "position": 0,
                "width": 6,
                "height": 4,
                "query_config": _query_body(time_range),
                "chart_config": {},
            },
            format="json",
        )

    response = _save({"preset": "today", "timezone": LA})

    assert response.status_code == 400
    assert not DashboardWidget.objects.filter(dashboard=zone_dashboard).exists()
    # The same widget without the zone saves, so the zone alone is refused.
    assert _save({"preset": "today"}).status_code == 200


# ---------------------------------------------------------------------------
# Cache identity
# ---------------------------------------------------------------------------

_RENDERABLE_SNAPSHOT = {
    "metrics": [],
    "query_complete": True,
    "query_status": "complete",
    "query_sampled": False,
    "query_refreshing": True,
}


def _captured_identities(auth_client, bodies_and_refresh):
    identities = []

    def _record(_query_config, cache_identity, **_kwargs):
        identities.append(deepcopy(cache_identity))
        return deepcopy(_RENDERABLE_SNAPSHOT)

    with patch("tracer.views.dashboard._read_dashboard_snapshot", side_effect=_record):
        for body, refresh in bodies_and_refresh:
            url = "/tracer/dashboard/query/" + ("?refresh=true" if refresh else "")
            response = auth_client.post(url, body, format="json")
            assert response.status_code == 200, response.content
    return identities


@pytest.mark.django_db
def test_refresh_and_poll_share_one_zoned_identity(auth_client, settings):
    settings.DASHBOARD_ZONED_REFRESH_WORKERS_READY = True
    body = _query_body({"preset": "today", "timezone": LA})

    refreshed, polled = _captured_identities(auth_client, [(body, True), (body, False)])

    assert refreshed == polled
    assert refreshed["query_config"]["time_range"] == {
        "preset": "today",
        "timezone": LA,
    }


@pytest.mark.django_db
def test_each_zone_builds_its_own_identity(auth_client):
    la, kolkata = _captured_identities(
        auth_client,
        [
            (_query_body({"preset": "today", "timezone": LA}), False),
            (_query_body({"preset": "today", "timezone": "Asia/Kolkata"}), False),
        ],
    )

    assert la != kolkata


@pytest.mark.django_db
def test_bare_preset_identity_is_unchanged(auth_client):
    (identity,) = _captured_identities(
        auth_client, [(_query_body({"preset": "today"}), False)]
    )

    assert identity["query_config"]["time_range"] == {"preset": "today"}


@pytest.mark.django_db
@patch("tracer.views.dashboard.V2AnalyticsQueryService")
def test_worker_replay_of_zoned_identity_computes_the_local_day(
    _analytics_cls, auth_client, frozen_window_clock, settings
):
    from tracer.tasks.exact_aggregation import _dashboard_payload

    settings.DASHBOARD_ZONED_REFRESH_WORKERS_READY = True

    (identity,) = _captured_identities(
        auth_client, [(_query_body({"preset": "today", "timezone": LA}), False)]
    )

    payload = _dashboard_payload(identity)

    assert datetime.fromisoformat(payload["time_range"]["start"]) == _utc(
        LA_TODAY_START
    )
    assert datetime.fromisoformat(payload["time_range"]["end"]) == _utc(FROZEN_NOW)


@pytest.mark.django_db
def test_zoned_refresh_reads_inline_until_workers_accept_the_zone(
    workspace, observe_project, settings
):
    from tracer.services.exact_aggregation_cache import read_or_schedule_exact_snapshot
    from tracer.tasks.exact_aggregation import refresh_exact_aggregation_snapshot

    settings.EXACT_AGGREGATION_TASK_QUEUE = "exact_aggregation"
    settings.DASHBOARD_ZONED_REFRESH_WORKERS_READY = False

    def _config(time_range: dict) -> dict:
        return {
            **_query_body(time_range),
            "project_ids": [str(observe_project.id)],
        }

    zoned = _config({"preset": "today", "timezone": LA})
    view = DashboardWidgetViewSet()
    with (
        patch(
            "tracer.views.dashboard.read_or_schedule_exact_snapshot",
            wraps=read_or_schedule_exact_snapshot,
        ),
        patch.object(refresh_exact_aggregation_snapshot, "apply_async") as enqueue,
        patch("tracer.views.dashboard.V2AnalyticsQueryService"),
        patch("tracer.views.dashboard.probe_candidate_estimates", return_value={}),
        patch("tracer.views.dashboard._fetch_exact_dashboard_rows", return_value=[]),
    ):
        inline = view._execute_ch_query_config(zoned, workspace, refresh=True)
        assert inline.status_code == 200
        assert inline.data["result"]["query_complete"] is True
        # An old worker would refuse the zone, so none is handed the identity.
        enqueue.assert_not_called()

        bare = view._execute_ch_query_config(
            _config({"preset": "today"}), workspace, refresh=True
        )
        assert bare.status_code == 200
        enqueue.assert_called_once()

        settings.DASHBOARD_ZONED_REFRESH_WORKERS_READY = True
        refreshed = view._execute_ch_query_config(zoned, workspace, refresh=True)
        assert refreshed.status_code == 200
        assert enqueue.call_count == 2
        job = enqueue.call_args.kwargs["kwargs"]
        assert job["namespace"] == "dashboard-query"
        assert job["identity"]["query_config"]["time_range"]["timezone"] == LA


@pytest.mark.django_db
@pytest.mark.parametrize("refresh", [False, True])
def test_heavy_zoned_read_hands_old_workers_the_local_day_bounds(
    workspace, observe_project, settings, monkeypatch, refresh
):
    from tracer.tasks.exact_aggregation import refresh_exact_aggregation_snapshot
    from tracer.views import dashboard as view_module

    settings.EXACT_AGGREGATION_TASK_QUEUE = "exact_aggregation"
    settings.DASHBOARD_ZONED_REFRESH_WORKERS_READY = False
    monkeypatch.setattr(view_module, "datetime", FrozenDateTime)
    monkeypatch.setattr(FrozenDateTime, "current", _utc(FROZEN_NOW))

    zoned = {
        **_query_body({"preset": "today", "timezone": LA}),
        "project_ids": [str(observe_project.id)],
    }
    view = DashboardWidgetViewSet()
    with (
        patch(
            "tracer.views.dashboard._read_dashboard_snapshot",
            wraps=view_module._read_dashboard_snapshot,
        ) as snapshot_read,
        patch.object(refresh_exact_aggregation_snapshot, "apply_async") as enqueue,
        patch("tracer.views.dashboard.V2AnalyticsQueryService"),
        patch("tracer.views.dashboard.probe_candidate_estimates", return_value={}),
        patch("tracer.views.dashboard.exceeds_remaining_deadline", return_value=True),
        patch("tracer.views.dashboard._fetch_exact_dashboard_rows") as fetch,
    ):
        first = view._execute_ch_query_config(zoned, workspace, refresh=refresh)
        # A later poll on the same local day finds the same job, not a new one.
        monkeypatch.setattr(FrozenDateTime, "current", _utc("2026-01-15T03:00:00Z"))
        polled = view._execute_ch_query_config(zoned, workspace, refresh=False)

    fetch.assert_not_called()
    enqueue.assert_called_once()
    job = enqueue.call_args.kwargs["kwargs"]
    assert job["identity"]["query_config"]["time_range"] == {
        "custom_start": "2026-01-14T08:00:00+00:00",
        "custom_end": "2026-01-15T07:59:59.999999+00:00",
    }
    identities = {
        json.dumps(call.args[1], sort_keys=True) for call in snapshot_read.mock_calls
    }
    assert len(identities) == 1
    for response in (first, polled):
        assert response.status_code == 200
        result = response.data["result"]
        assert result["query_status"] == "pending"
        assert result["query_refreshing"] is True
        assert result.get("query_refresh_failed") is not True

    # An old worker validates the job with the stored serializer, then
    # computes the whole LA day from the concrete bounds.
    identity = job["identity"]
    serializer = DashboardQuerySerializer(data=identity["query_config"])
    assert serializer.is_valid(), serializer.errors

    from tracer.tasks.exact_aggregation import _dashboard_payload

    analytics = MagicMock()
    analytics.execute_ch_query.return_value = MagicMock(
        data=[{"time_bucket": _utc("2026-01-15T00:00:00Z"), "value": 1.5}]
    )
    with patch("tracer.views.dashboard.V2AnalyticsQueryService") as analytics_cls:
        analytics_cls.return_value = analytics
        payload = _dashboard_payload(identity)

    # The worker queries ClickHouse over the local day, not only formats it.
    metric_reads = [
        call
        for call in analytics.execute_ch_query.call_args_list
        if "params" in call.kwargs
    ]
    assert metric_reads
    for call in metric_reads:
        params = call.kwargs["params"]
        assert _as_utc(params["start_date"]) == _utc(LA_TODAY_START)
        assert _as_utc(params["end_date"]) == _utc("2026-01-15T07:59:59.999999Z")

    assert datetime.fromisoformat(payload["time_range"]["start"]) == _utc(
        LA_TODAY_START
    )
    assert datetime.fromisoformat(payload["time_range"]["end"]) == _utc(
        "2026-01-15T07:59:59.999999Z"
    )
    (series,) = payload["metrics"][0]["series"]
    values = {
        datetime.fromisoformat(point["timestamp"]): point["value"]
        for point in series["data"]
    }
    # 24 hourly buckets for the local day; the hours after now are present
    # with no value rather than dropped or zero.
    assert len(values) == 24
    assert min(values) == _utc(LA_TODAY_START)
    assert max(values) == _utc("2026-01-15T07:00:00Z")
    assert values[_utc("2026-01-15T00:00:00Z")] == 1.5
    after_now = [value for ts, value in values.items() if ts > _utc(FROZEN_NOW)]
    assert len(after_now) == 6
    assert all(value is None for value in after_now)
