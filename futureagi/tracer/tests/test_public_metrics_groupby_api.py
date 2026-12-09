"""Endpoint tests for the public metrics query API with group-by.

``GET /tracer/public/v1/projects/<project_id>/metrics/`` charts counts, cost,
tokens, latency and error rate of one project over a window, optionally split
by model, end user, environment, release or a span attribute. Real
``OrgApiKey`` clients read spans seeded straight into ClickHouse across a
project, a sibling project of the same organization, a project in another
workspace and a project of another organization.
"""

import re
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from rest_framework import status

from accounts.models import OrgApiKey
from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
from tracer.services.clickhouse.v2.query_builders.span_list import (
    SpanListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.services.public_query.builder import PublicObserveQueryBuilder
from tracer.services.public_query.fields import TRACES
from tracer.services.public_query.service import MAX_SERIES_POINTS
from tracer.services.public_query.translator import (
    compile_public_comparisons,
    environment_leaf,
)
from tracer.tests._ch_seed import _get_ch_client, truncate_ch_spans

# Fixtures and helpers shared with the other public query API tests.
from tracer.tests.test_public_metrics_daily_api import (  # noqa: F401
    _day,
    _env,
    _iso,
    _seed,
    _seed_end_user,
    _truncate_end_users,
    _truncate_traces,
)
from tracer.tests.test_public_query_api import (  # noqa: F401
    _client_for,
    _new_key,
    _project,
    _span,
    api_key,
    key_client,
)

BASE = "/tracer/public/v1/projects"


@pytest.fixture
def reader(key_client):  # noqa: F811
    """A client holding a full-access key of the project's organization."""

    return key_client


def _url(project):
    return f"{BASE}/{project.id}/metrics/"


def _window(**params):
    """Four complete days: D-4 .. D-1 (D = today)."""

    return {"from": _iso(_day(4)), "to": _iso(_day(0)), **params}


def _get(client, project, **params):
    return client.get(_url(project), params)


def _ok(response):
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()


def _series(body):
    """Groups of a response by key (``None`` is the null group)."""

    return {item["group"]: item["points"] for item in body["data"]}


def _keys(body):
    return [item["group"] for item in body["data"]]


def _spy_ch(monkeypatch, *, result=None):
    """Record every ClickHouse read of the request at the executor boundary.

    With ``result`` the read is answered with it; without, it runs for real.
    """

    calls = []
    original = V2AnalyticsQueryService.execute_ch_query

    def spy(self, query, params=None, *args, **kwargs):
        calls.append(
            SimpleNamespace(
                query=query, params=dict(params or {}), args=args, kwargs=kwargs
            )
        )
        if result is not None:
            return result
        return original(self, query, params, *args, **kwargs)

    monkeypatch.setattr(V2AnalyticsQueryService, "execute_ch_query", spy)
    return calls


def _metrics_calls(calls):
    return [call for call in calls if "public_metric_rows" in call.query]


@pytest.fixture
def metrics_world(db, organization, user, workspace):
    """One project with three models, two environments and one end user.

    D-3 holds trace A (production, root + gpt-4o + claude) and trace B
    (staging, end user ``user-b``, root + gpt-4o); D-1 holds trace C
    (``team=blue``, root + gpt-4o). Every other project carries a model that
    must never show up.
    """

    project = _project(organization, workspace, "Groupby Metrics")
    sibling = _project(organization, workspace, "Groupby Metrics Sibling")
    empty = _project(organization, workspace, "Groupby Metrics Empty")

    other_org = Organization.objects.create(name="Other Groupby Metrics Org")
    other_user = User.objects.create_user(
        email=f"gm-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Other User",
        organization=other_org,
    )
    other_workspace = Workspace.no_workspace_objects.create(
        name="Other Workspace",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=other_user,
    )
    foreign = _project(other_org, other_workspace, "Foreign")
    hidden_workspace = Workspace.no_workspace_objects.create(
        name="Hidden Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    hidden = _project(organization, hidden_workspace, "Hidden")

    trace_a, trace_b, trace_c = (str(uuid.uuid4()) for _ in range(3))
    user_b = str(uuid.uuid4())
    d3 = _day(3) + timedelta(hours=10)
    d1 = _day(1) + timedelta(hours=10)
    sec = lambda base, n: base + timedelta(seconds=n)  # noqa: E731

    spans = [
        _span(
            project,
            "a-root",
            trace_a,
            "chat",
            sec(d3, 0),
            latency=1000,
            attributes=_env("production"),
        ),
        _span(
            project,
            "a-1",
            trace_a,
            "llm-1",
            sec(d3, 1),
            parent="a-root",
            kind="llm",
            model="gpt-4o",
            prompt=100,
            completion=50,
            cost=0.02,
            latency=400,
            attributes=_env("production"),
        ),
        _span(
            project,
            "a-2",
            trace_a,
            "llm-2",
            sec(d3, 2),
            parent="a-root",
            kind="llm",
            model="claude",
            prompt=10,
            completion=5,
            cost=0.01,
            status="ERROR",
            latency=200,
            attributes=_env("production"),
        ),
        _span(
            project,
            "b-root",
            trace_b,
            "batch",
            sec(d3, 10),
            latency=3000,
            attributes=_env("staging"),
        ),
        _span(
            project,
            "b-1",
            trace_b,
            "llm-3",
            sec(d3, 11),
            parent="b-root",
            kind="llm",
            model="gpt-4o",
            prompt=20,
            completion=10,
            cost=0.005,
            latency=600,
            attributes=_env("staging"),
        ),
        _span(project, "c-root", trace_c, "chat", sec(d1, 0), latency=500),
        _span(
            project,
            "c-1",
            trace_c,
            "llm-4",
            sec(d1, 1),
            parent="c-root",
            kind="llm",
            model="gpt-4o",
            prompt=200,
            completion=100,
            cost=0.04,
            latency=800,
            attributes={"team": "blue"},
        ),
        # other projects: must never leak into the main project's numbers.
        _span(
            sibling,
            "s-1",
            str(uuid.uuid4()),
            "chat",
            sec(d3, 5),
            kind="llm",
            model="sibling-model",
            prompt=1000,
            completion=1000,
            cost=9.0,
        ),
        _span(
            foreign,
            "f-1",
            str(uuid.uuid4()),
            "chat",
            sec(d3, 6),
            kind="llm",
            model="foreign-model",
            cost=7.0,
        ),
        _span(
            hidden,
            "h-1",
            str(uuid.uuid4()),
            "chat",
            sec(d3, 7),
            kind="llm",
            model="hidden-model",
            cost=8.0,
        ),
    ]
    for span in spans:
        if span["trace_id"] == trace_b:
            span["end_user_id"] = user_b
    _seed(spans)
    _seed_end_user(project, user_b, "user-b")
    # The end-user dictionary refreshes every 60-120 s; load the new row now.
    client = _get_ch_client()
    try:
        client.command("SYSTEM RELOAD DICTIONARY end_users_dict")
    finally:
        client.close()
    yield SimpleNamespace(
        project=project,
        sibling=sibling,
        empty=empty,
        foreign=foreign,
        hidden=hidden,
        user_b=user_b,
    )
    truncate_ch_spans()
    _truncate_traces()
    _truncate_end_users()


@pytest.mark.django_db
class TestAccess:
    def test_key_reads(self, reader, metrics_world):
        body = _ok(_get(reader, metrics_world.project, **_window()))

        assert _keys(body) == [None]
        assert body["has_more"] is False

    def test_read_only_key_reads(self, api_client, organization, user, metrics_world):
        key, secret = _new_key(organization, user, name="Read-only metrics key")
        OrgApiKey._base_manager.filter(pk=key.pk).update(scope="observe:read")
        client = _client_for(type(api_client), key, secret)

        body = _ok(_get(client, metrics_world.project, **_window()))

        assert _keys(body) == [None]
        # Read-only stays read-only on this route too.
        response = client.post(_url(metrics_world.project), {}, format="json")
        assert response.status_code in (403, 405)

    def test_requests_without_a_key_are_unauthenticated(
        self, api_client, metrics_world
    ):
        response = _get(api_client, metrics_world.project, **_window())

        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_other_org_workspace_and_unknown_projects_are_404_before_validation(
        self, reader, metrics_world
    ):
        missing = SimpleNamespace(id=uuid.uuid4())
        for target in (metrics_world.foreign, metrics_world.hidden, missing):
            # Not found comes first: a valid window, no window at all, an
            # unknown field or a bad group_by all answer 404.
            for params in (
                _window(),
                {},
                _window(bogus="1"),
                _window(group_by="nonsense"),
            ):
                response = _get(reader, target, **params)
                assert response.status_code == status.HTTP_404_NOT_FOUND, (
                    target,
                    params,
                    response.content,
                )
                assert response.json()["code"] == "not_found"


@pytest.mark.django_db
class TestValidation:
    def test_unknown_field_is_a_400(self, reader, metrics_world):
        response = _get(reader, metrics_world.project, **_window(bogus="1"))

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @pytest.mark.parametrize("missing", ["from", "to"])
    def test_window_bounds_are_required(self, reader, metrics_world, missing):
        params = _window()
        params.pop(missing)

        response = _get(reader, metrics_world.project, **params)

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_ninety_days_is_allowed(self, reader, metrics_world):
        params = {"from": _iso(_day(90)), "to": _iso(_day(0)), "interval": "none"}

        assert _get(reader, metrics_world.project, **params).status_code == 200

    def test_window_over_ninety_days_is_a_400(self, reader, metrics_world):
        params = {"from": _iso(_day(91)), "to": _iso(_day(0))}

        response = _get(reader, metrics_world.project, **params)

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_empty_or_reversed_window_is_a_400(self, reader, metrics_world):
        params = {"from": _iso(_day(1)), "to": _iso(_day(3))}

        response = _get(reader, metrics_world.project, **params)

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @pytest.mark.parametrize(
        "group_by",
        [
            "nonsense",
            "user",
            "Model",
            "attribute:",
            "attribute",
            "attribute:" + "k" * 129,
            "model,environment",
        ],
    )
    def test_bad_group_by_is_a_400(self, reader, metrics_world, group_by):
        response = _get(reader, metrics_world.project, **_window(group_by=group_by))

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content

    def test_attribute_key_of_128_characters_is_allowed(self, reader, metrics_world):
        params = _window(group_by="attribute:" + "k" * 128)

        assert _get(reader, metrics_world.project, **params).status_code == 200

    @pytest.mark.parametrize(
        "params",
        [
            {"interval": "week"},
            {"metrics": "trace_count,bogus"},
            {"metrics": ""},
            {"limit": "0"},
            {"limit": "101"},
            {"limit": "many"},
        ],
    )
    def test_invalid_parameters_are_a_400(self, reader, metrics_world, params):
        response = _get(reader, metrics_world.project, **_window(**params))

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content

    def test_too_many_points_is_a_400(self, reader, metrics_world):
        params = {
            "from": _iso(_day(90)),
            "to": _iso(_day(0)),
            "interval": "hour",
            "limit": "100",
        }

        response = _get(reader, metrics_world.project, **params)

        assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.django_db
class TestMetrics:
    def test_ungrouped_totals(self, reader, metrics_world):
        body = _ok(_get(reader, metrics_world.project, **_window(interval="none")))

        assert _keys(body) == [None]
        (point,) = body["data"][0]["points"]
        assert point["t"] is None
        assert point["trace_count"] == 3
        assert point["span_count"] == 7
        assert point["error_rate"] == pytest.approx(1 / 7)
        assert point["total_cost"] == pytest.approx(0.075)
        assert point["input_tokens"] == 330
        assert point["output_tokens"] == 165
        assert point["p50_latency_ms"] is not None
        assert point["p95_latency_ms"] is not None

    def test_metrics_selects_the_returned_columns(self, reader, metrics_world):
        body = _ok(
            _get(
                reader,
                metrics_world.project,
                **_window(interval="none", metrics="span_count,total_cost"),
            )
        )

        (point,) = body["data"][0]["points"]
        assert set(point) == {"t", "span_count", "total_cost"}

    def test_interval_day_buckets_points_by_utc_day(self, reader, metrics_world):
        body = _ok(
            _get(
                reader,
                metrics_world.project,
                **_window(interval="day", metrics="span_count"),
            )
        )

        points = _series(body)[None]
        assert [point["t"] for point in points] == [
            _iso(_day(3)),
            _iso(_day(1)),
        ]
        assert [point["span_count"] for point in points] == [5, 2]

    def test_interval_hour_buckets_points_by_utc_hour(self, reader, metrics_world):
        body = _ok(
            _get(
                reader,
                metrics_world.project,
                **_window(interval="hour", metrics="span_count"),
            )
        )

        points = _series(body)[None]
        assert [point["t"] for point in points] == [
            _iso(_day(3) + timedelta(hours=10)),
            _iso(_day(1) + timedelta(hours=10)),
        ]

    def test_empty_project_has_no_series(self, reader, metrics_world):
        body = _ok(_get(reader, metrics_world.empty, **_window()))

        assert body["data"] == []
        assert body["has_more"] is False

    def test_window_is_half_open(self, reader, metrics_world):
        # Trace B's root starts at D-3 10:00:10 and its child at 10:00:11.
        params = {
            "from": _iso(_day(3) + timedelta(hours=10, seconds=3)),
            "to": _iso(_day(3) + timedelta(hours=11)),
            "interval": "none",
            "metrics": "span_count",
        }

        body = _ok(_get(reader, metrics_world.project, **params))

        assert _series(body)[None][0]["span_count"] == 2
        # `to` is exclusive: the child starting exactly at it is left out.
        params["to"] = _iso(_day(3) + timedelta(hours=10, seconds=11))
        body = _ok(_get(reader, metrics_world.project, **params))
        assert _series(body)[None][0]["span_count"] == 1

    def test_group_latency_covers_every_run(self, reader, metrics_world):
        body = _ok(
            _get(
                reader,
                metrics_world.project,
                **_window(interval="none", metrics="p50_latency_ms"),
            )
        )

        # All seven runs: 200, 400, 500, 600, 800, 1000, 3000 -> 600. The three
        # roots alone (500, 1000, 3000) would give 1000, as metrics/daily does.
        assert _series(body)[None][0]["p50_latency_ms"] == 600


@pytest.mark.django_db
class TestGroupBy:
    def test_model_returns_one_series_per_model_by_cost(self, reader, metrics_world):
        body = _ok(
            _get(
                reader,
                metrics_world.project,
                **_window(group_by="model", interval="none"),
            )
        )

        # Highest cost first; runs without a model are the null group.
        assert _keys(body) == ["gpt-4o", "claude", None]
        series = _series(body)
        (gpt,) = series["gpt-4o"]
        assert gpt["span_count"] == 3
        assert gpt["total_cost"] == pytest.approx(0.065)
        assert gpt["input_tokens"] == 320
        assert gpt["output_tokens"] == 160
        (claude,) = series["claude"]
        assert claude["span_count"] == 1
        assert claude["error_rate"] == pytest.approx(1.0)
        assert claude["total_cost"] == pytest.approx(0.01)
        # No run of the null group reports cost or tokens: no data, not 0.
        (unset,) = series[None]
        assert unset["span_count"] == 3
        assert unset["total_cost"] is None
        assert unset["input_tokens"] is None
        assert unset["output_tokens"] is None

    def test_model_series_follow_the_interval(self, reader, metrics_world):
        body = _ok(
            _get(
                reader,
                metrics_world.project,
                **_window(group_by="model", interval="day", metrics="total_cost"),
            )
        )

        points = _series(body)["gpt-4o"]
        assert [point["t"] for point in points] == [_iso(_day(3)), _iso(_day(1))]
        assert points[0]["total_cost"] == pytest.approx(0.025)
        assert points[1]["total_cost"] == pytest.approx(0.04)

    def test_other_projects_data_is_absent(self, reader, metrics_world):
        body = _ok(
            _get(
                reader,
                metrics_world.project,
                **_window(group_by="model", interval="none"),
            )
        )

        for model in ("sibling-model", "foreign-model", "hidden-model"):
            assert model not in _keys(body)
        sibling = _ok(
            _get(
                reader,
                metrics_world.sibling,
                **_window(group_by="model", interval="none"),
            )
        )
        assert _keys(sibling) == ["sibling-model"]

    def test_environment(self, reader, metrics_world):
        body = _ok(
            _get(
                reader,
                metrics_world.project,
                **_window(
                    group_by="environment", interval="none", metrics="span_count"
                ),
            )
        )

        series = _series(body)
        assert set(series) == {"production", "staging", "default"}
        assert series["production"][0]["span_count"] == 3
        assert series["staging"][0]["span_count"] == 2
        assert series["default"][0]["span_count"] == 2

    def test_release_without_a_release_is_the_null_group(self, reader, metrics_world):
        body = _ok(
            _get(
                reader,
                metrics_world.project,
                **_window(group_by="release", interval="none", metrics="span_count"),
            )
        )

        assert _keys(body) == [None]
        assert _series(body)[None][0]["span_count"] == 7

    def test_end_user(self, reader, metrics_world):
        body = _ok(
            _get(
                reader,
                metrics_world.project,
                **_window(group_by="end_user", interval="none", metrics="span_count"),
            )
        )

        series = _series(body)
        assert set(series) == {"user-b", None}
        assert series["user-b"][0]["span_count"] == 2
        assert series[None][0]["span_count"] == 5

    def test_attribute(self, reader, metrics_world):
        body = _ok(
            _get(
                reader,
                metrics_world.project,
                **_window(
                    group_by="attribute:team",
                    interval="none",
                    metrics="span_count,total_cost",
                ),
            )
        )

        series = _series(body)
        assert series["blue"][0]["span_count"] == 1
        assert series["blue"][0]["total_cost"] == pytest.approx(0.04)
        assert series[None][0]["span_count"] == 6

    def test_unknown_attribute_is_the_null_group_not_an_error(
        self, reader, metrics_world
    ):
        body = _ok(
            _get(
                reader,
                metrics_world.project,
                **_window(
                    group_by="attribute:does.not.exist",
                    interval="none",
                    metrics="span_count",
                ),
            )
        )

        assert _keys(body) == [None]
        assert _series(body)[None][0]["span_count"] == 7

    def test_limit_keeps_the_top_groups_and_flags_the_rest(self, reader, metrics_world):
        body = _ok(
            _get(
                reader,
                metrics_world.project,
                **_window(group_by="model", interval="none", limit=2),
            )
        )

        assert _keys(body) == ["gpt-4o", "claude"]
        assert body["has_more"] is True

    def test_limit_at_the_group_count_has_no_more(self, reader, metrics_world):
        body = _ok(
            _get(
                reader,
                metrics_world.project,
                **_window(group_by="model", interval="none", limit=3),
            )
        )

        assert len(body["data"]) == 3
        assert body["has_more"] is False

    def test_groups_are_ranked_by_total_cost(self, reader, metrics_world):
        # default (trace C) 0.04, production (trace A) 0.03, staging 0.005.
        body = _ok(
            _get(
                reader,
                metrics_world.project,
                **_window(
                    group_by="environment", interval="none", metrics="span_count"
                ),
            )
        )

        assert _keys(body) == ["default", "production", "staging"]

    def test_equal_cost_groups_are_ordered_by_key(
        self, reader, metrics_world, organization, workspace
    ):
        project = _project(organization, workspace, "Groupby Metrics Ties")
        start = _day(3) + timedelta(hours=10)
        _seed(
            [
                _span(
                    project,
                    f"tie-{model}",
                    str(uuid.uuid4()),
                    "llm",
                    start + timedelta(seconds=index),
                    kind="llm",
                    model=model,
                    cost=0.5,
                )
                for index, model in enumerate(("zeta", "beta", "mid", "alpha"))
            ]
        )

        body = _ok(
            _get(
                reader,
                project,
                **_window(group_by="model", interval="none", metrics="total_cost"),
            )
        )

        assert _keys(body) == ["alpha", "beta", "mid", "zeta"]
        assert [item["points"][0]["total_cost"] for item in body["data"]] == [0.5] * 4
        # limit=2 reads three groups (two plus the probe): the statement's own
        # ranking must break the tie by key, or "zeta" could take a place.
        body = _ok(
            _get(
                reader,
                project,
                **_window(
                    group_by="model", interval="none", metrics="total_cost", limit=2
                ),
            )
        )
        assert _keys(body) == ["alpha", "beta"]
        assert body["has_more"] is True

    def test_hostile_attribute_key_is_bound(self, reader, metrics_world, monkeypatch):
        key = "x') OR 1=1 --%"
        calls = _spy_ch(monkeypatch)

        body = _ok(
            _get(
                reader,
                metrics_world.project,
                **_window(
                    group_by=f"attribute:{key}", interval="none", metrics="span_count"
                ),
            )
        )

        assert _keys(body) == [None]
        assert _series(body)[None][0]["span_count"] == 7
        (call,) = _metrics_calls(calls)
        assert key not in call.query
        assert call.params["public_group_key"] == key


@pytest.mark.django_db
class TestUnavailable:
    def test_read_time_out_is_a_503(self, reader, metrics_world, monkeypatch):
        def timed_out(*args, **kwargs):
            raise ReadDeadlineExceeded("deadline")

        monkeypatch.setattr("tracer.services.public_query.service._execute", timed_out)

        response = _get(reader, metrics_world.project, **_window())

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert response.json()["code"] == "service_unavailable"

    @pytest.mark.parametrize(
        "operator_rows,expected_rows",
        [(1000, 1000), (10 * MAX_SERIES_POINTS, MAX_SERIES_POINTS)],
        ids=["operator-ceiling-lower", "endpoint-bound-lower"],
    )
    def test_the_read_runs_under_the_public_deadline(
        self, reader, metrics_world, monkeypatch, settings, operator_rows, expected_rows
    ):
        settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS = 4321
        settings.OBSERVABILITY_LIST_MAX_RESULT_ROWS = operator_rows
        calls = _spy_ch(monkeypatch, result=SimpleNamespace(data=[]))

        body = _ok(_get(reader, metrics_world.project, **_window()))

        assert body == {"data": [], "has_more": False}
        (call,) = _metrics_calls(calls)
        assert call.kwargs["timeout_ms"] == 4321
        # The endpoint's own bound never lifts the operator's row ceiling.
        assert call.kwargs["settings"]["max_result_rows"] == expected_rows
        assert call.kwargs["settings"]["result_overflow_mode"] == "throw"


@pytest.mark.django_db
class TestStatement:
    def test_the_per_span_rows_are_read_once(self, reader, metrics_world, monkeypatch):
        calls = _spy_ch(monkeypatch, result=SimpleNamespace(data=[]))

        _ok(_get(reader, metrics_world.project, **_window(group_by="model")))

        (call,) = _metrics_calls(calls)
        # The CTE is inlined at every reference: one FROM is one collapse.
        assert len(re.findall(r"\bFROM\s+public_metric_rows\b", call.query)) == 1


_PROJECT_ID = "11111111-2222-3333-4444-555555555555"


class _SharedCollapseBuilder(PublicObserveQueryBuilder):
    """The public builder with the shared latest-state column set."""

    _latest_state_packed_columns = staticmethod(
        SpanListQueryBuilderV2._latest_state_packed_columns
    )


def _daily_sql(builder_class, method):
    start, end = _day(4), _day(0)
    items = compile_public_comparisons(
        TRACES,
        [],
        start_time=start,
        end_time=end,
        extra_items=[environment_leaf(["production", "staging"])],
    )
    builder = builder_class(project_id=_PROJECT_ID, filters=items)
    query, _ = getattr(builder, method)(page_start=start, page_end=end)
    return query


class TestCollapseScope:
    """Only the metrics query carries ``environment``/``release`` in the collapse."""

    def test_other_reads_keep_the_shared_packed_columns(self):
        consumer_sql = "SELECT environment, release, model FROM spans"
        builder = PublicObserveQueryBuilder(project_id=_PROJECT_ID)

        packed = builder._latest_state_packed_columns(consumer_sql)
        shared = SpanListQueryBuilderV2._latest_state_packed_columns(consumer_sql)
        assert packed == shared

    @pytest.mark.parametrize(
        "method", ["build_public_daily_traces", "build_public_daily_usage"]
    )
    def test_daily_sql_is_unchanged(self, method):
        public = _daily_sql(PublicObserveQueryBuilder, method)
        assert public == _daily_sql(_SharedCollapseBuilder, method)
