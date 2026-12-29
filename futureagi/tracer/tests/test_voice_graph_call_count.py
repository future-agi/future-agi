"""The Voice chart counts calls, under the Voice list's simulator toggle.

Dev QA follow-up to the voice graph scope (40a21c8ae/6371884d0). A black-box run
on the local e2e stack (api-tester D5x-call2) posted one voice call whose
``conversation`` root has one ``llm`` child: ``get_graph_methods`` with
``observe_type="voice"`` summed traffic 2 while ``list_voice_calls`` returned 1.
The trace graph's traffic counted every contributing span of a matched trace, so
the Voice chart equalled the call count only while each call was one span.

The Voice list also honours ``remove_simulation_calls`` (simulator phone
numbers on VAPI/Retell roots), but the Voice chart had no such parameter.

Real-data verification then found the chart one call above the list on two
dev projects: a re-polled call's conversation root is rewritten, and until
ClickHouse merges the parts both versions are live rows. The list reads each
root at its newest version; the chart's raw read added every version.

These tests seed the real CH25 ``spans`` table of the test database and ask
both endpoints for the same window and toggle.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.test import override_settings
from rest_framework import status

from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    compile_exact_graph_filter_predicates,
)
from tracer.services.clickhouse.query_builders.voice_call_list import (
    VAPI_PHONE_NUMBERS,
    VOICE_CALL_ROOT_FILTER,
    VOICE_CALL_SIMULATOR_EXCLUSION_FILTER,
)
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.services.exact_aggregation_cache import normalize_exact_observe_identity
from tracer.tests._ch_seed import _get_ch_client, seed_ch_spans

pytestmark = [
    pytest.mark.integration,
    pytest.mark.django_db,
    pytest.mark.usefixtures("ch_eval_logger_table"),
]

# (trace, span, parent, observation_type, provider, latency_ms, raw_log)
# * the voice call is a conversation root with one llm child (the F2 shape);
# * the simulator call is a VAPI conversation root dialled by a simulator;
# * the child-conversation trace is not a call and must never be counted.
_CUSTOMER = {"customer": {"number": "+15550000001"}}
_SIMULATOR = {"customer": {"number": VAPI_PHONE_NUMBERS[0]}}
_FIXTURE = (
    ("voice-call", "voice-root", None, "conversation", "vapi", 60_000, _CUSTOMER),
    ("voice-call", "voice-llm", "voice-root", "llm", "openai", 800, None),
    ("simulator-call", "sim-root", None, "conversation", "vapi", 30_000, _SIMULATOR),
    ("child-conversation", "chain-root", None, "chain", "", 500, None),
    ("child-conversation", "conv-child", "chain-root", "conversation", "", 400, None),
)
# The list's population per toggle, and each call's root latency.
CALLS = {False: {"voice-call": 60_000, "simulator-call": 30_000}}
CALLS[True] = {"voice-call": 60_000}

# A re-polled call (dev traces 7dfd84bf and d9c98588): the collector rewrote the
# call's conversation root, so until ClickHouse merges the parts the root has
# two live physical versions, the older stored under 'vapi' and the newer under
# 'openai', each with its own latency. The list shows the call once, at its
# newest version.
_REPOLLED_VERSIONS = (("vapi", 20_000), ("openai", 40_000))


def _span_row(project, trace_id, span_id, parent_span_id, fields, started, written):
    """One physical ``spans`` row; ``written`` is when this version arrived."""

    name, kind, provider, latency, raw_log = fields
    return {
        "id": span_id,
        "trace_id": trace_id,
        "project_id": str(project.id),
        "org_id": str(project.organization_id),
        "parent_span_id": parent_span_id,
        "name": name,
        "observation_type": kind,
        "status": "OK",
        "start_time": started,
        "end_time": started + timedelta(milliseconds=latency),
        "latency_ms": latency,
        "provider": provider,
        "cost": 0.01,
        "span_attributes": {"raw_log": raw_log} if raw_log else {},
        "created_at": written,
        "updated_at": written,
    }


@pytest.fixture()
def voice_fixture(observe_project):
    """Seed the fixture into a fresh project and return its window."""

    start = (datetime.now(UTC) - timedelta(days=1)).replace(
        minute=0, second=0, microsecond=0
    )
    trace_ids = {trace: str(uuid.uuid4()) for trace, *_ in _FIXTURE}
    span_ids = {span: uuid.uuid4().hex[:16] for _, span, *_ in _FIXTURE}
    rows = []
    for index, (trace, span, parent, *fields) in enumerate(_FIXTURE):
        started = start + timedelta(minutes=index)
        rows.append(
            _span_row(
                observe_project,
                trace_ids[trace],
                span_ids[span],
                span_ids[parent] if parent else None,
                (span, *fields),
                started,
                started,
            )
        )
    seed_ch_spans(rows)
    cache.clear()
    yield {
        "project_id": str(observe_project.id),
        "trace_ids": trace_ids,
        "window": (start - timedelta(days=2), start + timedelta(days=1)),
    }
    cache.clear()


@pytest.fixture()
def repolled_fixture(observe_project):
    """A plain call and a re-polled call whose root has two live versions."""

    start = (datetime.now(UTC) - timedelta(days=1)).replace(
        minute=0, second=0, microsecond=0
    )
    trace_ids = {"voice-call": str(uuid.uuid4()), "re-polled-call": str(uuid.uuid4())}
    client = _get_ch_client()
    # Both versions must stay physical rows until the chart has read them.
    client.command("SYSTEM STOP MERGES spans")
    try:
        seed_ch_spans(
            [
                _span_row(
                    observe_project,
                    trace_ids["voice-call"],
                    uuid.uuid4().hex[:16],
                    None,
                    ("voice-root", "conversation", "vapi", 60_000, _CUSTOMER),
                    start,
                    start,
                )
            ]
        )
        root_id = uuid.uuid4().hex[:16]
        for minute, (provider, latency) in enumerate(_REPOLLED_VERSIONS, start=1):
            # One insert per version: ClickHouse collapses versions written
            # in one insert block.
            seed_ch_spans(
                [
                    _span_row(
                        observe_project,
                        trace_ids["re-polled-call"],
                        root_id,
                        None,
                        (
                            "re-polled-root",
                            "conversation",
                            provider,
                            latency,
                            _CUSTOMER,
                        ),
                        start + timedelta(minutes=1),
                        start + timedelta(minutes=minute),
                    )
                ],
                version_from_created_at=True,
            )
        live_versions = client.query(
            "SELECT count() FROM spans WHERE trace_id = %(trace_id)s AND is_deleted = 0",
            parameters={"trace_id": trace_ids["re-polled-call"]},
        ).result_rows[0][0]
        assert live_versions == len(_REPOLLED_VERSIONS)
        cache.clear()
        yield {
            "project_id": str(observe_project.id),
            "trace_ids": trace_ids,
            "window": (start - timedelta(days=2), start + timedelta(days=1)),
        }
    finally:
        client.command("SYSTEM START MERGES spans")
        client.close()
        cache.clear()


def _window_filter(window):
    return [
        {
            "column_id": "created_at",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "datetime",
                "filter_op": "between",
                "filter_value": [bound.isoformat() for bound in window],
            },
        }
    ]


def _voice_list(client, fixture, remove_simulation_calls):
    response = client.post(
        "/tracer/trace/list_voice_calls/",
        {
            "project_id": fixture["project_id"],
            "page_size": 25,
            "cursor_mode": True,
            "remove_simulation_calls": remove_simulation_calls,
            "filters": _window_filter(fixture["window"]),
        },
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    result = body.get("result", body)
    return {row["trace_id"] for row in result["results"]}


def _voice_scope(remove_simulation_calls):
    # The toggle is sent only when on, exactly as the Voice screen sends it.
    scope = {"observe_type": "voice"}
    if remove_simulation_calls:
        scope["remove_simulation_calls"] = True
    return scope


def _graph(client, fixture, metric_id, *, filters=None, **scope):
    response = client.post(
        "/tracer/trace/get_graph_methods/",
        {
            "project_id": fixture["project_id"],
            "interval": "day",
            "property": "average",
            "req_data_config": {
                "id": metric_id,
                "type": "SYSTEM_METRIC",
                "property_id": f"system_attribute:traces:{metric_id}",
                "source": "traces",
            },
            "filters": [*_window_filter(fixture["window"]), *(filters or [])],
            **scope,
        },
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    result = body.get("result", body)
    assert result["query_status"] == "complete", result
    return [point for point in result["data"] if point["primary_traffic"]]


@pytest.mark.parametrize("remove_simulation_calls", [False, True])
def test_voice_chart_counts_the_voice_list_calls(
    auth_client, voice_fixture, remove_simulation_calls
):
    listed = _voice_list(auth_client, voice_fixture, remove_simulation_calls)
    expected = {
        voice_fixture["trace_ids"][trace] for trace in CALLS[remove_simulation_calls]
    }
    assert listed == expected

    traffic = _graph(
        auth_client,
        voice_fixture,
        "traffic",
        **_voice_scope(remove_simulation_calls),
    )

    # One per voice call, whatever spans the call carries: chart == list.
    assert sum(point["value"] for point in traffic) == len(listed)


@pytest.mark.parametrize("remove_simulation_calls", [False, True])
def test_voice_chart_latency_is_the_call_latency(
    auth_client, voice_fixture, remove_simulation_calls
):
    latency = _graph(
        auth_client,
        voice_fixture,
        "latency",
        **_voice_scope(remove_simulation_calls),
    )

    # Each call contributes its conversation root - the call itself - so the
    # child llm span's 800 ms never averages into call latency.
    calls = CALLS[remove_simulation_calls]
    assert [point["value"] for point in latency] == [
        round(sum(calls.values()) / len(calls), 2)
    ]


@pytest.mark.parametrize("remove_simulation_calls", [False, True])
def test_voice_chart_counts_a_re_polled_call_once(
    auth_client, repolled_fixture, remove_simulation_calls
):
    listed = _voice_list(auth_client, repolled_fixture, remove_simulation_calls)
    assert listed == set(repolled_fixture["trace_ids"].values())

    traffic = _graph(
        auth_client,
        repolled_fixture,
        "traffic",
        **_voice_scope(remove_simulation_calls),
    )

    # One per listed call, however many unmerged versions its root has.
    assert sum(point["value"] for point in traffic) == len(listed)


def test_voice_chart_reads_a_re_polled_call_at_its_newest_version(
    auth_client, repolled_fixture
):
    latency = _graph(auth_client, repolled_fixture, "latency", **_voice_scope(False))

    # The re-polled call averages in once, with its newest version's latency.
    newest_latency = _REPOLLED_VERSIONS[-1][1]
    assert [point["value"] for point in latency] == [
        round((60_000 + newest_latency) / 2, 2)
    ]


@pytest.mark.parametrize("remove_simulation_calls", [False, True])
def test_voice_chart_cost_gate_prices_the_simulator_raw_log(
    auth_client, voice_fixture, monkeypatch, remove_simulation_calls
):
    # The toggle's predicate reads every span's raw_log, so the view's leaf must
    # reach the cost gate as raw_log granules; without it nothing reads raw_log.
    from tracer.services.clickhouse import graph_dispatch

    priced = []
    real_fits_wall = graph_dispatch.raw_graph_scan_fits_wall

    def _recording_fits_wall(estimated_rows, **kwargs):
        priced.append(kwargs.get("raw_log_marks"))
        return real_fits_wall(estimated_rows, **kwargs)

    monkeypatch.setattr(
        graph_dispatch, "raw_graph_scan_fits_wall", _recording_fits_wall
    )

    traffic = _graph(
        auth_client,
        voice_fixture,
        "traffic",
        **_voice_scope(remove_simulation_calls),
    )

    assert sum(point["value"] for point in traffic) == len(
        CALLS[remove_simulation_calls]
    )
    assert len(priced) == 1, "the chart is costed once, before it is read"
    if remove_simulation_calls:
        assert isinstance(priced[0], int) and priced[0] >= 1
    else:
        assert priced == [None]


@pytest.fixture()
def voice_membership_metrics(observe_project, eval_template):
    """An eval config and an annotation label the Voice screen can chart."""
    from model_hub.models.choices import AnnotationTypeChoices
    from model_hub.models.develop_annotations import AnnotationsLabels
    from tracer.models.custom_eval_config import CustomEvalConfig

    eval_config = CustomEvalConfig.objects.create(
        name="Voice Eval",
        project=observe_project,
        eval_template=eval_template,
        config={},
        mapping={},
        filters={},
    )
    label = AnnotationsLabels.objects.create(
        name="Voice Quality",
        type=AnnotationTypeChoices.NUMERIC.value,
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        project=observe_project,
        settings={"min": 0, "max": 10, "step_size": 1, "display_type": "slider"},
    )
    return {"EVAL": str(eval_config.id), "ANNOTATION": str(label.id)}


@pytest.mark.parametrize("metric_type", ["EVAL", "ANNOTATION"])
@pytest.mark.parametrize("remove_simulation_calls", [False, True])
def test_voice_membership_chart_cost_gate_prices_the_simulator_raw_log(
    auth_client,
    voice_fixture,
    voice_membership_metrics,
    monkeypatch,
    metric_type,
    remove_simulation_calls,
):
    # Eval and annotation charts carry the toggle as a whole-window FINAL
    # membership that parses raw_log; the view's leaf must reach the gate.
    from tracer.services.clickhouse import graph_dispatch

    probed = []
    real_estimate = graph_dispatch.estimate_raw_log_graph_scan

    def _recording_estimate(**kwargs):
        probed.append(real_estimate(**kwargs))
        return probed[-1]

    monkeypatch.setattr(
        graph_dispatch, "estimate_raw_log_graph_scan", _recording_estimate
    )

    response = auth_client.post(
        "/tracer/trace/get_graph_methods/",
        {
            "project_id": voice_fixture["project_id"],
            "interval": "day",
            "property": "average",
            "req_data_config": {
                "id": voice_membership_metrics[metric_type],
                "type": metric_type,
            },
            "filters": _window_filter(voice_fixture["window"]),
            **_voice_scope(remove_simulation_calls),
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    result = body.get("result", body)
    # The fixture's few granules fit the interactive wall: it still runs inline.
    assert result["query_status"] == "complete", result
    if remove_simulation_calls:
        assert len(probed) == 1, "the chart is costed once, before it is read"
        assert probed[0] is not None and probed[0][1] >= 1
    else:
        assert probed == []


@pytest.mark.parametrize(
    "child_filter", [False, True], ids=["unfiltered", "child-match"]
)
def test_trace_chart_counts_roots_not_spans(auth_client, voice_fixture, child_filter):
    filters = (
        [
            {
                "column_id": "provider",
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "text",
                    "filter_op": "equals",
                    "filter_value": "openai",
                },
            }
        ]
        if child_filter
        else []
    )
    traffic = _graph(auth_client, voice_fixture, "traffic", filters=filters)

    # A matching child selects its trace, but only its root contributes.
    assert sum(point["value"] for point in traffic) == (1 if child_filter else 3)
    assert sum(point["primary_traffic"] for point in traffic) == (
        1 if child_filter else 3
    )


@pytest.mark.parametrize(
    "child_filter", [False, True], ids=["unfiltered", "child-match"]
)
def test_trace_traffic_keeps_empty_kind_roots(
    auth_client, observe_project, voice_fixture, child_filter
):
    trace_id = str(uuid.uuid4())
    root_id = uuid.uuid4().hex[:16]
    start = voice_fixture["window"][1] - timedelta(days=1)
    seed_ch_spans(
        [
            _span_row(
                observe_project,
                trace_id,
                root_id,
                "",
                ("empty-kind-root", "", "", 500, None),
                start,
                start,
            ),
            _span_row(
                observe_project,
                trace_id,
                uuid.uuid4().hex[:16],
                root_id,
                ("matching-child", "llm", "openai", 100, None),
                start + timedelta(minutes=1),
                start + timedelta(minutes=1),
            ),
        ]
    )
    filters = (
        [
            {
                "column_id": "provider",
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "text",
                    "filter_op": "equals",
                    "filter_value": "openai",
                },
            }
        ]
        if child_filter
        else []
    )
    # The trace-list validator rejects empty kinds; exercise Traffic directly.
    traffic = _graph(auth_client, voice_fixture, "traffic", filters=filters)

    # The matching child selects the empty-kind root's trace; both filtered
    # and date-only Traffic count it once, without counting the child.
    expected_count = 2 if child_filter else 4
    assert sum(point["value"] for point in traffic) == expected_count
    assert sum(point["primary_traffic"] for point in traffic) == expected_count


def test_trace_traffic_uses_root_bucket_not_child_bucket(
    auth_client, observe_project, voice_fixture
):
    start = voice_fixture["window"][1] - timedelta(days=1)
    seed_ch_spans(
        [
            _span_row(
                observe_project,
                voice_fixture["trace_ids"]["voice-call"],
                uuid.uuid4().hex[:16],
                "existing-root",
                ("late-child", "llm", "", 10, None),
                start + timedelta(days=1),
                start + timedelta(days=1),
            ),
            _span_row(
                observe_project,
                str(uuid.uuid4()),
                uuid.uuid4().hex[:16],
                "missing-root",
                ("orphan", "llm", "", 10, None),
                start,
                start,
            ),
            _span_row(
                observe_project,
                str(uuid.uuid4()),
                uuid.uuid4().hex[:16],
                "",
                ("empty-parent-root", "chain", "", 10, None),
                start,
                start,
            ),
        ]
    )
    fixture = {**voice_fixture, "window": (start, start + timedelta(days=2))}
    traffic = _graph(auth_client, fixture, "traffic")

    # Both NULL and empty parents are roots. Neither an orphan nor a child on
    # the following day adds a trace or creates another nonzero traffic bucket.
    assert len(traffic) == 1
    assert traffic[0]["value"] == 4


def test_trace_chart_counts_repolled_roots_once(auth_client, repolled_fixture):
    traffic = _graph(auth_client, repolled_fixture, "traffic")

    assert sum(point["value"] for point in traffic) == 2


def test_trace_latency_keeps_its_span_population(auth_client, voice_fixture):
    latency = _graph(auth_client, voice_fixture, "latency")

    traffic = _graph(auth_client, voice_fixture, "traffic")

    # The line is the mean of every span; the bars are the traces of Traffic.
    assert [point["value"] for point in latency] == [18_340]
    assert [point["primary_traffic"] for point in latency] == [
        point["primary_traffic"] for point in traffic
    ]
    assert sum(point["primary_traffic"] for point in latency) < len(_FIXTURE)


@override_settings(EXACT_AGGREGATION_TASK_QUEUE="exact_aggregation")
def test_refreshed_trace_graph_worker_counts_roots(auth_client, voice_fixture):
    from tracer.tasks import exact_aggregation

    with patch(
        "tracer.tasks.exact_aggregation.refresh_exact_aggregation_snapshot.apply_async"
    ) as enqueue:
        response = auth_client.post(
            "/tracer/trace/get_graph_methods/?refresh=true",
            {
                "project_id": voice_fixture["project_id"],
                "interval": "day",
                "req_data_config": {"id": "traffic", "type": "SYSTEM_METRIC"},
                "filters": _window_filter(voice_fixture["window"]),
            },
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert enqueue.call_count == 1
    task = enqueue.call_args.kwargs["kwargs"]
    payload = exact_aggregation._observe_payload(task["namespace"], task["identity"])

    assert payload["query_status"] == "complete"
    assert sum(point["value"] for point in payload["data"]) == 3


def test_simulator_toggle_is_a_voice_graph_parameter(auth_client, voice_fixture):
    response = auth_client.post(
        "/tracer/trace/get_graph_methods/",
        {
            "project_id": voice_fixture["project_id"],
            "interval": "day",
            "req_data_config": {"id": "traffic", "type": "SYSTEM_METRIC"},
            "filters": _window_filter(voice_fixture["window"]),
            "remove_simulation_calls": True,
        },
        format="json",
    )

    # The toggle exists but narrows only the voice population.
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "Requires observe_type 'voice'" in response.content.decode()


@pytest.mark.parametrize(
    "private_leaf", [VOICE_CALL_ROOT_FILTER, VOICE_CALL_SIMULATOR_EXCLUSION_FILTER]
)
def test_public_graph_request_cannot_carry_a_voice_population_leaf(
    auth_client, observe_project, private_leaf
):
    # The exact identity keeps these leaves only because no request can.
    response = auth_client.post(
        "/tracer/trace/get_graph_methods/",
        {
            "project_id": str(observe_project.id),
            "interval": "day",
            "req_data_config": {"id": "traffic", "type": "SYSTEM_METRIC"},
            "filters": [private_leaf],
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "_eval_task_trace_root" in response.content.decode()


def test_exact_graph_identity_keeps_the_simulator_exclusion():
    end = datetime(2026, 9, 25, tzinfo=UTC)
    identity = normalize_exact_observe_identity(
        {
            "project_id": str(uuid.uuid4()),
            "filters": [
                *_window_filter((end - timedelta(days=7), end)),
                VOICE_CALL_ROOT_FILTER,
                VOICE_CALL_SIMULATOR_EXCLUSION_FILTER,
            ],
            "interval": "day",
            "metric_id": "traffic",
            "observe_type": "trace",
        }
    )

    # The worker and the cache key see the toggle, so a refreshed or
    # background read cannot serve the unfiltered population.
    assert VOICE_CALL_SIMULATOR_EXCLUSION_FILTER in identity["filters"]
    assert VOICE_CALL_ROOT_FILTER in identity["filters"]


@override_settings(EXACT_AGGREGATION_TASK_QUEUE="exact_aggregation")
def test_refreshed_voice_graph_worker_counts_the_listed_calls(
    auth_client, voice_fixture
):
    # The chart's refresh button hands the read to the exact-aggregation
    # worker, whose payload every later page load is served from.
    from tracer.tasks import exact_aggregation

    with patch(
        "tracer.tasks.exact_aggregation.refresh_exact_aggregation_snapshot.apply_async"
    ) as enqueue:
        response = auth_client.post(
            "/tracer/trace/get_graph_methods/?refresh=true",
            {
                "project_id": voice_fixture["project_id"],
                "interval": "day",
                "req_data_config": {"id": "traffic", "type": "SYSTEM_METRIC"},
                "filters": _window_filter(voice_fixture["window"]),
                **_voice_scope(True),
            },
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert enqueue.call_count == 1
    task = enqueue.call_args.kwargs["kwargs"]
    payload = exact_aggregation._observe_payload(task["namespace"], task["identity"])

    assert payload["query_status"] == "complete"
    assert sum(point["value"] for point in payload["data"]) == len(CALLS[True])


@override_settings(EXACT_AGGREGATION_TASK_QUEUE="exact_aggregation")
@pytest.mark.parametrize("metric_type", ["EVAL", "ANNOTATION"])
def test_unaffordable_voice_membership_chart_renders_through_the_worker(
    auth_client, voice_fixture, voice_membership_metrics, monkeypatch, metric_type
):
    # A toggle-on eval/annotation chart the 30 s wall cannot parse is handed to
    # the worker namespace _observe_payload already runs, and polls as pending.
    from django.conf import settings

    from tracer.services.clickhouse import graph_dispatch
    from tracer.tasks import exact_aggregation

    real_fits_wall = getattr(graph_dispatch, "raw_log_membership_fits_wall", None)

    def _only_the_background_wall_fits(estimated_rows, *, remaining_ms, **kwargs):
        if remaining_ms <= settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS:
            return False
        return real_fits_wall(estimated_rows, remaining_ms=remaining_ms, **kwargs)

    monkeypatch.setattr(
        graph_dispatch,
        "raw_log_membership_fits_wall",
        _only_the_background_wall_fits,
        raising=False,
    )

    with patch(
        "tracer.tasks.exact_aggregation.refresh_exact_aggregation_snapshot.apply_async"
    ) as enqueue:
        response = auth_client.post(
            "/tracer/trace/get_graph_methods/",
            {
                "project_id": voice_fixture["project_id"],
                "interval": "day",
                "req_data_config": {
                    "id": voice_membership_metrics[metric_type],
                    "type": metric_type,
                },
                "filters": _window_filter(voice_fixture["window"]),
                **_voice_scope(True),
            },
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    result = body.get("result", body)
    assert result["query_status"] == "pending"
    assert result["query_refreshing"] is True
    assert enqueue.call_count == 1
    task = enqueue.call_args.kwargs["kwargs"]
    namespaces = {
        "EVAL": "observe-eval-graph",
        "ANNOTATION": "observe-annotation-graph",
    }
    assert task["namespace"] == namespaces[metric_type]
    assert VOICE_CALL_SIMULATOR_EXCLUSION_FILTER in task["identity"]["filters"]

    payload = exact_aggregation._observe_payload(task["namespace"], task["identity"])

    assert payload["query_status"] == "complete"


@pytest.mark.parametrize("remove_simulation_calls", [False, True])
def test_eval_and_annotation_membership_selects_the_listed_calls(
    voice_fixture, remove_simulation_calls
):
    # Eval and annotation graphs compile the same leaves as membership.
    leaves = [VOICE_CALL_ROOT_FILTER]
    if remove_simulation_calls:
        leaves.append(VOICE_CALL_SIMULATOR_EXCLUSION_FILTER)
    sql, params = compile_exact_graph_filter_predicates(
        leaves,
        project_id=voice_fixture["project_id"],
        observe_type="trace",
        annotation_label_ids=(),
    )
    start, end = voice_fixture["window"]

    result = V2AnalyticsQueryService().execute_ch_query(
        f"""
        SELECT DISTINCT trace_id FROM spans FINAL
        WHERE project_id = toUUID(%(project_id)s) AND is_deleted = 0
          AND start_time >= %(snapshot_start_date)s
          AND start_time < %(snapshot_end_date)s
          AND {sql}
        """,
        {
            **params,
            "project_id": voice_fixture["project_id"],
            "snapshot_start_date": start,
            "snapshot_end_date": end,
        },
    )

    assert {row["trace_id"] for row in result.data} == {
        voice_fixture["trace_ids"][trace] for trace in CALLS[remove_simulation_calls]
    }
