"""The Logs page's requests-over-time strip follows the table's filters.

The strip read the analytics usage series, which filters by time and API key
only, so with a model, status, provider or search filter set it counted
requests the table did not list, and said so in a note. GET
/agentcc/request-logs/volume/ takes the list's own filters (the same
``_apply_filters``) plus the window and bucket size, and answers OK and error
counts per bucket.
"""

from datetime import UTC, datetime, timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status

from accounts.models import Organization
from agentcc.models.request_log import AgentccRequestLog
from agentcc.services import analytics
from agentcc.services.request_log_facts import entry_facts, with_facts

URL = "/agentcc/request-logs/volume/"
T0 = datetime(2026, 10, 20, 9, 0, tzinfo=UTC)
WINDOW = {
    "start": (T0 - timedelta(hours=1)).isoformat(),
    "end": (T0 + timedelta(hours=2, minutes=59)).isoformat(),
    "granularity": "hour",
}


def _log(organization, request_id, at, **fields):
    if "error_category" in fields:
        # Stored as ingestion stores the category the gateway sends.
        fields["metadata"] = with_facts(
            fields.pop("metadata", None) or {},
            entry_facts({"error_category": fields.pop("error_category")}),
        )
    return AgentccRequestLog.no_workspace_objects.create(
        organization=organization,
        request_id=request_id,
        started_at=at,
        model=fields.pop("model", "openai/gpt-4o"),
        provider=fields.pop("provider", "openai"),
        status_code=fields.pop("status_code", 200),
        is_error=fields.pop("is_error", False),
        **fields,
    )


@pytest.fixture
def logs(user):
    org = user.organization
    _log(org, "req-a1", T0 + timedelta(minutes=5))
    _log(org, "req-a2", T0 + timedelta(minutes=50), status_code=502, is_error=True)
    _log(org, "req-b1", T0 + timedelta(hours=1, minutes=10), model="mistral/small")
    _log(org, "req-b2", T0 + timedelta(hours=2, minutes=1), model="mistral/small")
    _log(
        org,
        "req-c1",
        T0 + timedelta(hours=2, minutes=30),
        model="anthropic/haiku",
        provider="anthropic",
        status_code=429,
        is_error=True,
    )
    other = Organization.objects.create(name="Volume Other Org")
    _log(other, "req-other", T0 + timedelta(minutes=6))


def _series(response):
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["granularity"] == "hour"
    return {
        datetime.fromisoformat(point["bucket"]): (
            point["request_count"],
            point["error_count"],
        )
        for point in result["series"]
    }


def _totals(series):
    return (
        sum(count for count, _ in series.values()),
        sum(errors for _, errors in series.values()),
    )


@pytest.mark.integration
@pytest.mark.api
class TestRequestVolume:
    def test_counts_ok_and_errors_per_bucket_for_the_org(self, auth_client, logs):
        series = _series(auth_client.get(URL, WINDOW))

        assert series[T0 - timedelta(hours=1)] == (0, 0)
        assert series[T0] == (2, 1)
        assert series[T0 + timedelta(hours=1)] == (1, 0)
        assert series[T0 + timedelta(hours=2)] == (2, 1)
        assert _totals(series) == (5, 2)  # the other org's request is not counted

    def test_follows_the_model_filter(self, auth_client, logs):
        series = _series(auth_client.get(URL, {**WINDOW, "model": "mistral/small"}))
        assert _totals(series) == (2, 0)

    def test_follows_status_provider_and_error_filters(self, auth_client, logs):
        assert (
            _totals(_series(auth_client.get(URL, {**WINDOW, "status_code": "429"})))[0]
            == 1
        )
        assert _totals(
            _series(auth_client.get(URL, {**WINDOW, "provider": "anthropic"}))
        ) == (1, 1)
        assert _totals(
            _series(auth_client.get(URL, {**WINDOW, "is_error": "true"}))
        ) == (2, 2)

    def test_follows_the_search(self, auth_client, logs):
        assert _totals(_series(auth_client.get(URL, {**WINDOW, "q": "req-b"}))) == (
            2,
            0,
        )

    def test_follows_the_tables_own_time_filter(self, auth_client, logs):
        series = _series(
            auth_client.get(
                URL,
                {
                    **WINDOW,
                    "started_after": (T0 + timedelta(hours=1)).isoformat(),
                },
            )
        )
        assert _totals(series) == (3, 1)

    def test_refuses_an_unknown_bucket_size(self, auth_client, logs):
        response = auth_client.get(URL, {**WINDOW, "granularity": "fortnight"})
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_never_counts_a_window_with_too_many_requests(
        self, auth_client, logs, monkeypatch
    ):
        # The organization has 5 requests in the window; the other one's is
        # not among them.
        monkeypatch.setattr(analytics, "MAX_CHART_REQUESTS", 5)
        assert _totals(_series(auth_client.get(URL, WINDOW))) == (5, 2)

        monkeypatch.setattr(analytics, "MAX_CHART_REQUESTS", 4)
        with CaptureQueriesContext(connection) as queries:
            # A filter reads the whole window all the same.
            response = auth_client.get(URL, {**WINDOW, "model": "mistral/small"})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Choose a shorter time range" in response.json()["message"]
        reads = [q["sql"] for q in queries if "agentcc_request_log" in q["sql"]]
        assert len(reads) == 1 and "LIMIT 1 OFFSET 4" in reads[0], reads

        shorter = {**WINDOW, "end": (T0 + timedelta(hours=1)).isoformat()}
        assert _totals(_series(auth_client.get(URL, shorter))) == (2, 1)


@pytest.mark.integration
@pytest.mark.api
class TestRefusedRequestsInTheVolume:
    """A refusal is its own bucket and never counts toward the error count.

    A request the gateway refused (a denied tool call, the viewer's budget or
    rate limit: error_category denied, budget or rate_limit) is counted in
    ``refused_count`` and left out of ``error_count``. A provider error, and
    an error stored before its category was recorded, are errors as before.
    """

    @pytest.fixture
    def mixed(self, user):
        org = user.organization
        at = T0 + timedelta(minutes=10)
        _log(org, "ok", at)
        _log(
            org,
            "provider",
            at,
            status_code=502,
            is_error=True,
            error_category="provider",
        )
        _log(org, "legacy-429", at, status_code=429, is_error=True)
        _log(org, "budget", at, status_code=429, is_error=True, error_category="budget")
        _log(
            org,
            "rate",
            at,
            status_code=429,
            is_error=True,
            error_category="rate_limit",
        )
        _log(
            org,
            "mcp_denied",
            at,
            model="",
            provider="mcp",
            status_code=0,
            is_error=True,
            error_category="denied",
        )

    def _point(self, response, bucket):
        assert response.status_code == status.HTTP_200_OK, response.content
        points = {
            datetime.fromisoformat(point["bucket"]): point
            for point in response.json()["result"]["series"]
        }
        return points[bucket]

    def test_counts_refusals_apart_from_errors(self, auth_client, mixed):
        point = self._point(auth_client.get(URL, WINDOW), T0)
        assert point["request_count"] == 6
        assert point["error_count"] == 2  # the provider error and the legacy 429
        assert point["refused_count"] == 3

    def test_every_bucket_has_a_refused_count(self, auth_client, mixed):
        response = auth_client.get(URL, WINDOW)
        empty = self._point(response, T0 + timedelta(hours=1))
        assert empty == {
            "bucket": empty["bucket"],
            "request_count": 0,
            "error_count": 0,
            "refused_count": 0,
        }

    def test_follows_the_category_filter(self, auth_client, mixed):
        point = self._point(
            auth_client.get(URL, {**WINDOW, "error_category": "budget,provider"}), T0
        )
        assert (point["request_count"], point["error_count"]) == (2, 1)
        assert point["refused_count"] == 1

    @pytest.mark.parametrize("params", [{}, {"error_category": "denied"}])
    def test_a_refusal_stored_before_the_column_is_not_an_error(
        self, auth_client, user, params
    ):
        """A denied tool call stored before the error_category column existed
        has its category in metadata only."""
        log = _log(
            user.organization,
            "mcp_old_denied",
            T0 + timedelta(minutes=10),
            model="",
            provider="mcp",
            status_code=0,
            is_error=True,
            metadata={"error_category": "denied"},
        )
        assert log.error_category is None

        point = self._point(auth_client.get(URL, {**WINDOW, **params}), T0)

        assert point["request_count"] == 1
        assert point["error_count"] == 0
        assert point["refused_count"] == 1

    def test_other_metadata_only_categories_stay_errors(self, auth_client, user):
        at = T0 + timedelta(minutes=10)
        for request_id, metadata in (
            ("old-provider", {"error_category": "provider"}),
            ("old-other-key", {"other": "x"}),
            ("old-null", {"error_category": None}),
        ):
            _log(
                user.organization,
                request_id,
                at,
                status_code=502,
                is_error=True,
                metadata=metadata,
            )

        point = self._point(auth_client.get(URL, WINDOW), T0)

        assert (point["error_count"], point["refused_count"]) == (3, 0)

    def test_the_column_wins_over_the_metadata_key(self, auth_client, user):
        """The strip and the category filter agree on a row that has both."""
        _log(
            user.organization,
            "both",
            T0 + timedelta(minutes=10),
            status_code=502,
            is_error=True,
            error_category="provider",
            metadata={"error_category": "denied"},
        )

        point = self._point(auth_client.get(URL, WINDOW), T0)
        assert (point["error_count"], point["refused_count"]) == (1, 0)
        denied = self._point(
            auth_client.get(URL, {**WINDOW, "error_category": "denied"}), T0
        )
        assert denied["request_count"] == 0


@pytest.mark.integration
@pytest.mark.api
class TestCalendarVolumeBuckets:
    """Calendar buckets step by calendar unit in the requested zone.

    Regression tests for DST transitions (25h fall-back / 23h spring-forward
    days in ``America/New_York``) and variable-length calendar months (Jan-Jun
    in ``UTC``), where fixed-timedelta stepping silently dropped requests.
    """

    def test_day_buckets_across_dst_in_new_york_return_all_five_buckets(
        self, auth_client, user
    ):
        org = user.organization
        # Five requests across the 2026-11-01 America/New_York fall-back DST switch:
        # 2 before (EDT, UTC-4), 1 on DST day (EDT midnight), 2 after (EST, UTC-5).
        request_times = [
            datetime(
                2026, 10, 26, 15, 0, tzinfo=UTC
            ),  # Oct 26 11:00 EDT -> 10-26T04:00Z
            datetime(
                2026, 10, 31, 18, 0, tzinfo=UTC
            ),  # Oct 31 14:00 EDT -> 10-31T04:00Z
            datetime(
                2026, 11, 1, 16, 0, tzinfo=UTC
            ),  # Nov 01 11:00 EST -> 11-01T04:00Z
            datetime(
                2026, 11, 3, 16, 0, tzinfo=UTC
            ),  # Nov 03 11:00 EST -> 11-03T05:00Z
            datetime(
                2026, 11, 7, 16, 0, tzinfo=UTC
            ),  # Nov 07 11:00 EST -> 11-07T05:00Z
        ]
        for idx, at in enumerate(request_times, start=1):
            _log(org, f"dst-ny-{idx}", at)

        response = auth_client.get(
            URL,
            {
                "start": "2026-10-25T04:00:00Z",
                "end": "2026-11-08T04:59:59Z",
                "granularity": "day",
                "tz": "America/New_York",
            },
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        result = response.json()["result"]
        assert result["granularity"] == "day"
        assert result["time_zone"] == "America/New_York"

        non_zero = [
            datetime.fromisoformat(point["bucket"])
            for point in result["series"]
            if point["request_count"] > 0
        ]
        assert len(non_zero) == 5
        assert sum(point["request_count"] for point in result["series"]) == 5
        assert non_zero == [
            datetime(2026, 10, 26, 4, 0, tzinfo=UTC),
            datetime(2026, 10, 31, 4, 0, tzinfo=UTC),
            datetime(2026, 11, 1, 4, 0, tzinfo=UTC),
            datetime(2026, 11, 3, 5, 0, tzinfo=UTC),
            datetime(2026, 11, 7, 5, 0, tzinfo=UTC),
        ]

    @pytest.mark.parametrize(
        ("sent", "current", "midnight"),
        [
            ("Asia/Calcutta", "Asia/Kolkata", "18:30"),
            ("Asia/Saigon", "Asia/Ho_Chi_Minh", "17:00"),
            ("Asia/Katmandu", "Asia/Kathmandu", "18:15"),
            ("Europe/Kiev", "Europe/Kyiv", "22:00"),
            ("America/Buenos_Aires", "America/Argentina/Buenos_Aires", "03:00"),
        ],
    )
    def test_the_database_gets_the_current_name_of_an_old_zone(
        self, auth_client, user, sent, current, midnight
    ):
        # Browsers send old names, and not every database knows them.
        _log(user.organization, "old-zone", datetime(2026, 11, 10, 12, 0, tzinfo=UTC))
        with CaptureQueriesContext(connection) as queries:
            response = auth_client.get(
                URL,
                {
                    "start": "2026-11-01T00:00:00Z",
                    "end": "2026-11-20T00:00:00Z",
                    "granularity": "day",
                    "tz": sent,
                },
            )
        assert response.status_code == status.HTTP_200_OK, response.content
        result = response.json()["result"]
        assert result["time_zone"] == current
        counted = [p["bucket"] for p in result["series"] if p["request_count"]]
        assert len(counted) == 1
        assert f"T{midnight}:00" in counted[0]
        sql = "\n".join(query["sql"] for query in queries)
        assert current in sql
        assert f"'{sent}'" not in sql

    def test_month_buckets_in_utc_jan_to_jun_return_all_six_buckets(
        self, auth_client, user
    ):
        org = user.organization
        for month in range(1, 7):
            _log(
                org,
                f"month-utc-{month}",
                datetime(2026, month, 15, 12, 0, tzinfo=UTC),
                status_code=502 if month == 4 else 200,
                is_error=(month == 4),
            )

        response = auth_client.get(
            URL,
            {
                "start": "2026-01-01T00:00:00Z",
                "end": "2026-06-30T23:59:59Z",
                "granularity": "month",
                "tz": "UTC",
            },
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        result = response.json()["result"]
        assert result["granularity"] == "month"
        assert result["time_zone"] == "UTC"
        assert len(result["series"]) == 6

        non_zero = [
            datetime.fromisoformat(point["bucket"])
            for point in result["series"]
            if point["request_count"] > 0
        ]
        assert len(non_zero) == 6
        assert sum(point["request_count"] for point in result["series"]) == 6
        assert sum(point["error_count"] for point in result["series"]) == 1
        assert non_zero == [
            datetime(2026, month, 1, 0, 0, tzinfo=UTC) for month in range(1, 7)
        ]
