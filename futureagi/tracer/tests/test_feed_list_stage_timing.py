"""Timing is observational: exercise the real dispatch, service and query boundaries."""

import os
from itertools import count
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
import sentry_sdk
from django.db import connection
from rest_framework.test import APIRequestFactory, force_authenticate

from tfc.logging import feed_stages as feed
from tfc.logging import sentry
from tracer.models.trace_error_analysis import ErrorClusterTraces, TraceErrorGroup
from tracer.queries import feed as queries
from tracer.views.feed import list_view


@pytest.fixture
def root(monkeypatch):
    root = SimpleNamespace(
        timestamp=None,
        sampled=True,
        op="http.server",
        name=feed.ROUTE,
        source="route",
        set_data=Mock(),
    )
    monkeypatch.setenv("SENTRY_FEED_ISSUES_STAGE_TIMING", "true")
    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_DISABLED", "false")
    monkeypatch.setattr(feed, "monotonic_ns", count(step=1_000_000).__next__)
    return root


@pytest.fixture
def active(monkeypatch, root):
    # Don't replace the SDK's client under Django's own query/signal hooks.
    client = object()
    monkeypatch.setattr(feed, "_current_root", lambda: root)
    monkeypatch.setattr(
        feed,
        "active_client",
        lambda: (
            client if os.environ["SENTRY_FEED_ISSUES_STAGE_TIMING"] == "true" else None
        ),
    )
    return root


@pytest.mark.parametrize(
    "case",
    [
        "default",
        "invalid",
        "disabled",
        "inactive",
        "replaced",
        "no_root",
        "unsampled",
        "finished",
        "other",
        "post",
    ],
)
def test_no_collection_does_not_even_read_clock(monkeypatch, root, case):
    active = root
    client = SimpleNamespace(is_active=lambda: True, transport=object())
    monkeypatch.setattr(sentry, "SENTRY_ENABLED", True)
    monkeypatch.setattr(sentry, "SENTRY_DSN", "fixture")
    monkeypatch.setattr(sentry, "_feed_django_client_ref", lambda: client)
    monkeypatch.setattr(sentry_sdk, "get_client", lambda: client)
    monkeypatch.setattr(
        sentry_sdk, "get_current_scope", lambda: SimpleNamespace(transaction=root)
    )
    clock = Mock(side_effect=AssertionError)
    monkeypatch.setattr(feed, "monotonic_ns", clock)
    request = APIRequestFactory().get(feed.ROUTE)
    if case == "default":
        monkeypatch.delenv("SENTRY_FEED_ISSUES_STAGE_TIMING")
    elif case == "invalid":
        monkeypatch.setenv("SENTRY_FEED_ISSUES_STAGE_TIMING", "maybe")
    elif case == "disabled":
        monkeypatch.setenv("FUTURE_AGI_TELEMETRY_DISABLED", "on")
    elif case == "inactive":
        monkeypatch.setattr(client, "is_active", lambda: False)
    elif case == "replaced":
        monkeypatch.setattr(sentry, "_feed_django_client_ref", object)
    elif case == "no_root":
        monkeypatch.setattr(
            sentry_sdk, "get_current_scope", lambda: SimpleNamespace(transaction=None)
        )
    elif case == "unsampled":
        active.sampled = False
    elif case == "finished":
        active.timestamp = 1
    elif case == "other":
        active.name = "/tracer/feed/issues/stats/"
    else:
        request = APIRequestFactory().post(feed.ROUTE)
    assert feed.FeedStages.begin(request) is None
    clock.assert_not_called()
    active.set_data.assert_not_called()


@pytest.mark.parametrize("change", ["client", "root", "gate"])
def test_no_attachment_if_dispatch_outlives_its_context(monkeypatch, active, change):
    stages = feed.FeedStages.begin(APIRequestFactory().get(feed.ROUTE))
    assert stages is not None
    if change == "client":
        monkeypatch.setattr(feed, "active_client", object)
    elif change == "root":
        monkeypatch.setattr(feed, "_current_root", object)
    else:
        monkeypatch.setenv("SENTRY_FEED_ISSUES_STAGE_TIMING", "false")
    stages.finish(response=SimpleNamespace(status_code=403))
    active.set_data.assert_not_called()


@pytest.fixture
def request_list(monkeypatch, user):
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *a, **kw: None)
    monkeypatch.setattr(list_view.FeedListView, "throttle_classes", ())

    def get():
        request = APIRequestFactory().get(feed.ROUTE, HTTP_ACCEPT="application/json")
        force_authenticate(request, user=user)
        return list_view.FeedListView.as_view()(request)

    return get


def fields(root):
    pairs = [c.args for c in root.set_data.call_args_list]
    assert pairs[-1][0] == feed.OUTCOME
    assert len(pairs) == len(dict(pairs))
    return dict(pairs)


@pytest.mark.django_db
def test_populated_response_and_read_parity(
    monkeypatch, request_list, active, observe_project
):
    project = str(observe_project.pk)
    monkeypatch.setattr(
        list_view, "resolve_requested_project_ids", lambda *a: [project]
    )
    issue = TraceErrorGroup.objects.create(
        cluster_id="timing-fixture",
        project=observe_project,
        error_type="legacy",
        issue_group="Example",
    )
    tid = str(uuid4())
    ErrorClusterTraces.objects.create(cluster=issue, trace_id=tid)
    # Advance a logical clock *inside* the business boundaries, including the
    # shared PG materialization. A timer moved across it changes both totals.
    ticks = 0
    monkeypatch.setattr(feed, "monotonic_ns", lambda: ticks * 1_000_000)
    for name, cost in [
        ("_base_qs", 1),
        ("_cluster_member_keys", 4),
        ("_fetch_users_affected_batch", 8),
        ("_fetch_sessions_batch", 16),
        ("_fetch_latest_trace_id_batch", 32),
        ("voice_project_ids", 64),
    ]:
        original = getattr(queries, name)

        def work(*args, original=original, cost=cost, **kwargs):
            nonlocal ticks
            ticks += cost
            return original(*args, **kwargs)

        monkeypatch.setattr(queries, name, work)
    comparisons = []
    for enabled in (False, True):
        monkeypatch.setenv(
            "SENTRY_FEED_ISSUES_STAGE_TIMING", "true" if enabled else "false"
        )
        reads = 0

        def count_read(execute, *args):
            nonlocal reads
            reads += 1
            return execute(*args)

        with (
            connection.execute_wrapper(count_read),
            patch.object(queries, "get_reader") as get_reader,
        ):
            reader = get_reader.return_value.__enter__.return_value
            reader.distinct_end_users_by_trace_ids.return_value = {tid: {"user"}}
            reader.trace_session_ids_by_trace_ids.return_value = {tid: "session"}
            response = request_list()
            assert response.status_code == 200 and response.data["result"]["total"] == 1
            assert reads > 0 and get_reader.call_count == 2
            reader.distinct_end_users_by_trace_ids.assert_called_once_with(
                [tid], [project]
            )
            reader.trace_session_ids_by_trace_ids.assert_called_once_with(
                [tid], [project]
            )
            comparisons.append(
                (response.render().content, dict(response.items()), reads)
            )
        if not enabled:
            active.set_data.assert_not_called()
    assert comparisons[0] == comparisons[1]
    assert fields(active) == {
        **dict(zip(feed.FULL, [0, 5, 24, 32, 64, 0], strict=True)),
        feed.COUNT: 6,
        feed.PAGE: 1,
        feed.MEMBERS: 1,
        feed.OUTCOME: "ok",
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    "outcome", ["not_admitted", "empty_scope", "empty_page", "error"]
)
def test_short_paths(monkeypatch, request_list, active, outcome):
    projects = {
        "not_admitted": None,
        "empty_scope": [],
        "empty_page": [str(uuid4())],
        "error": [],
    }
    monkeypatch.setattr(
        list_view, "resolve_requested_project_ids", lambda *a: projects[outcome]
    )
    monkeypatch.setattr(list_view, "is_authorized_empty_feed_scope", lambda _: True)
    if outcome == "error":
        monkeypatch.setattr(queries, "_base_qs", Mock(side_effect=LookupError))
    response = request_list()
    actual = fields(active)
    assert actual.pop(feed.OUTCOME) == outcome
    if outcome == "not_admitted":
        assert response.status_code == 403
        assert actual == {feed.FULL[0]: 1, feed.COUNT: 1}
    elif outcome == "error":
        assert (
            response.status_code == 400
            and response.data["result"] == "Failed to fetch feed issues"
        )
        assert actual == {**dict.fromkeys(feed.FULL[:2], 1), feed.COUNT: 2}
    else:
        assert response.status_code == 200
        assert actual == {**dict.fromkeys(feed.EMPTY, 1), feed.COUNT: 3, feed.PAGE: 0}


@pytest.mark.django_db
@pytest.mark.parametrize("fault", ["clock", "setter"])
def test_instrumentation_failure_is_not_a_service_400(
    monkeypatch, request_list, active, fault
):
    monkeypatch.setattr(list_view, "resolve_requested_project_ids", lambda *a: [])
    monkeypatch.setattr(list_view, "is_authorized_empty_feed_scope", lambda _: True)
    if fault == "clock":
        monkeypatch.setattr(
            feed, "monotonic_ns", Mock(side_effect=[0, 1, RuntimeError()])
        )
    else:
        active.set_data.side_effect = [None, RuntimeError()]
    response = request_list()
    assert response.status_code == 200 and response.data["result"]["data"] == []
    assert feed.OUTCOME not in dict(c.args for c in active.set_data.call_args_list)


@pytest.mark.django_db
@pytest.mark.parametrize("business", [RuntimeError(), KeyboardInterrupt()])
@pytest.mark.parametrize("setter_fault", [False, True])
def test_post_response_unwind_preserves_original(
    monkeypatch, request_list, active, observe_project, business, setter_fault
):
    from rest_framework.views import APIView

    project = str(observe_project.pk)
    monkeypatch.setattr(
        list_view, "resolve_requested_project_ids", lambda *a: [project]
    )
    TraceErrorGroup.objects.create(
        cluster_id="unwind-fixture",
        project=observe_project,
        error_type="legacy",
        issue_group="Example",
    )
    monkeypatch.setattr(APIView, "finalize_response", Mock(side_effect=business))
    if setter_fault:
        active.set_data.side_effect = RuntimeError("setter")
    with pytest.raises(type(business)) as caught:
        request_list()
    assert caught.value is business
    if setter_fault:
        assert active.set_data.call_count == 1
    else:
        assert fields(active) == {
            **dict.fromkeys(feed.FULL, 1),
            feed.COUNT: 6,
            feed.PAGE: 1,
            feed.MEMBERS: 0,
            feed.OUTCOME: "error" if isinstance(business, Exception) else "aborted",
        }
