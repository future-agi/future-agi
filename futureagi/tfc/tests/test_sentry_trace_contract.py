"""Check the linkage the initialized SDK sends, not just its pre-send dictionaries."""

import time

import pytest
import sentry_sdk
from sentry_sdk.tracing_utils import Baggage

from tfc.logging import feed_stages as feed
from tfc.logging import sentry
from tfc.tests.sentry_capture import MemoryWire


def _feed_event(request):
    fields = {
        **dict.fromkeys(feed.FULL, 2),
        feed.COUNT: 6,
        feed.PAGE: 1,
        feed.MEMBERS: 0,
        feed.OUTCOME: "ok",
    }
    trace = {"trace_id": "a" * 32, "span_id": "b" * 16, "op": "http.server"}
    return {
        "type": "transaction",
        "transaction": feed.ROUTE,
        "transaction_info": {"source": "route"},
        "request": request,
        "contexts": {"trace": {**trace, "data": {**fields, "thread.id": 123}}},
        "spans": [{**trace, "data": fields.copy()}],
    }, fields


@pytest.mark.parametrize("method", [None, "", "get", "POST", 1, {}, []])
def test_present_bad_method_cannot_survive_either_projection(monkeypatch, method):
    monkeypatch.setattr(feed, "active_client", lambda: True)
    for stage in ("early", "final"):
        event, _ = _feed_event({"method": method})
        sentry._scrub_event(event, feed_pass=stage)
        assert "data" not in event["contexts"]["trace"]
        # Enriching a previously invalid request can't restore stripped data.
        event["request"]["method"] = "GET"
        assert sentry._before_send_transaction(event, {}) is event
        assert "data" not in event["contexts"]["trace"]


@pytest.mark.parametrize("early_request", [{}, {"method": "GET"}])
@pytest.mark.parametrize("final_get", [False, True])
def test_only_final_get_can_deliver_whole_root_tuple(
    monkeypatch, early_request, final_get
):
    from sentry_sdk.tracing import TransactionSource

    monkeypatch.setattr(feed, "active_client", lambda: True)
    event, fields = _feed_event(early_request)
    event["transaction_info"]["source"] = TransactionSource.ROUTE
    sentry._scrub_event(event, feed_pass="early")
    assert event["contexts"]["trace"]["data"] == fields
    event["request"] = {"method": "GET"} if final_get else {}
    assert sentry._before_send_transaction(event, {}) is event
    assert event["contexts"]["trace"].get("data", {}) == (fields if final_get else {})
    assert "data" not in event["spans"][0]


@pytest.mark.parametrize("parent", [None, "invalid-parent-id"])
def test_feed_root_parent_is_optional_but_malformed_parent_drops_tuple(
    monkeypatch, parent
):
    monkeypatch.setattr(feed, "active_client", lambda: True)
    event, fields = _feed_event({})
    event["contexts"]["trace"]["parent_span_id"] = parent
    sentry._scrub_event(event, feed_pass="early")
    expected = fields if parent is None else {}
    assert event["contexts"]["trace"].get("data", {}) == expected
    event["request"] = {"method": "GET"}
    assert sentry._before_send_transaction(event, {}) is event
    assert event["contexts"]["trace"].get("data", {}) == expected


@pytest.mark.parametrize("stage", ["early", "final"])
@pytest.mark.parametrize(
    ("key", "bad"),
    [
        (feed.PREFIX + "unknown", 1),
        (feed.FULL[0], False),
        (feed.FULL[1], -1),
        (feed.FULL[2], 600001),
        (feed.FULL[3], []),
        (feed.FULL[4], {}),
        (feed.FULL[5], 1.0),
        (feed.PAGE, 4),
        (feed.MEMBERS, -1),
        (feed.COUNT, True),
        (feed.COUNT, 5),
        (feed.OUTCOME, "empty_scope"),
        (feed.OUTCOME, "other"),
        (feed.OUTCOME, ["ok"]),
    ],
)
def test_bad_reserved_value_drops_even_valid_fields(monkeypatch, stage, key, bad):
    monkeypatch.setattr(feed, "active_client", lambda: True)
    event, _ = _feed_event({"method": "GET"})
    data = event["contexts"]["trace"]["data"]
    data[key] = bad
    data["exception.type"] = "LookupError"
    sentry._scrub_event(event, feed_pass=stage)
    assert event["contexts"]["trace"]["data"] == {"exception.type": "LookupError"}


@pytest.mark.parametrize(
    "bad", ["route", "source", "op", "trace_id", "span_id", "parent_span_id", "error"]
)
def test_feed_projection_requires_resolved_transaction(monkeypatch, bad):
    monkeypatch.setattr(feed, "active_client", lambda: True)
    event, _ = _feed_event({"method": "GET"})
    if bad == "route":
        event["transaction"] += "stats/"
    elif bad == "source":
        event["transaction_info"]["source"] = "url"
    elif bad == "error":
        del event["type"]
    else:
        event["contexts"]["trace"][bad] = "0" * 16
    sentry._scrub_event(event, feed_pass="early")
    assert "data" not in event["contexts"]["trace"]
    if bad == "error":
        # The ordinary final error hook doesn't get the transaction exception.
        event["contexts"]["trace"]["data"] = _feed_event({})[1]
        assert sentry._get_before_send()(event, {}) is event
        assert "data" not in event["contexts"]["trace"]


def test_feed_wsgi_sampler_and_profile_controls(monkeypatch):
    monkeypatch.setattr(feed, "active_client", lambda: True)
    monkeypatch.setattr(sentry, "TRACES_SAMPLE_RATE", 0.25)
    monkeypatch.setattr(sentry, "PROFILES_SAMPLE_RATE", 0.375)
    sampler = sentry._get_traces_sampler()
    txn = {"op": "http.server", "name": "generic WSGI request"}
    for method, path, forced in [
        ("GET", feed.ROUTE, True),
        ("get", feed.ROUTE, False),
        ("POST", feed.ROUTE, False),
        ("GET", feed.ROUTE + "stats/", False),
    ]:
        ctx = {
            "wsgi_environ": {"REQUEST_METHOD": method, "PATH_INFO": path},
            "transaction_context": txn,
        }
        assert sampler(ctx) == (1 if forced else 0.25)
        assert sentry._profiles_sampler(ctx) == (0 if forced else 0.375)
    ctx = {
        "transaction_context": txn,
        "asgi_scope": {"method": "GET", "path": feed.ROUTE},
    }
    assert sampler(ctx) == 0.25 and sentry._profiles_sampler(ctx) == 0.375


def wait_samples():
    profile = sentry_sdk.get_isolation_scope().profile
    assert profile is not None and profile.sampled
    deadline = time.monotonic() + 5
    while profile.unique_samples < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert profile.unique_samples >= 2


@pytest.mark.parametrize("case", ["ordinary", "child", "sampling", "upstream"])
def test_trace_wire_contract(monkeypatch, case):
    wire = MemoryWire()
    global_scope = sentry_sdk.get_global_scope()
    previous = global_scope.client
    original_init = sentry_sdk.init

    def use_memory(**options):
        return original_init(transport=wire, **options)

    monkeypatch.setattr(sentry_sdk, "init", use_memory)
    monkeypatch.setattr(sentry, "SENTRY_ENABLED", True)
    monkeypatch.setattr(
        sentry,
        "SENTRY_DSN",
        "https://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa@localhost.invalid/1",
    )
    monkeypatch.setenv("APP_VERSION", "wire-test-42")
    monkeypatch.setattr(sentry, "ENV_TYPE", "production")
    monkeypatch.setattr(sentry, "TRACES_SAMPLE_RATE", 1.0)
    monkeypatch.setattr(sentry, "PROFILES_SAMPLE_RATE", 1.0)
    monkeypatch.setattr(sentry, "_initialized_components", set())
    try:
        with sentry_sdk.isolation_scope() as scope:
            scope.clear_breadcrumbs()
            assert sentry.init_sentry(component="temporal")
            assert sentry_sdk.get_client().transport is wire
            kw = {}
            if case == "sampling":
                kw["baggage"] = Baggage(
                    {"trace_id": "0" * 32, "sampled": "true"}, mutable=False
                )
            if case == "upstream":
                kw["trace_id"] = "a" * 32
                kw["baggage"] = Baggage(
                    {
                        "trace_id": kw["trace_id"],
                        "release": "upstream-build-42",
                        "environment": "upstream-site-42",
                    },
                    mutable=False,
                )
            with sentry_sdk.start_transaction(
                name="QA trace check", op="qa.root", **kw
            ) as root:
                with root.start_child(op="qa.sibling") as sibling:
                    pass
                if case == "child":
                    with root.start_child(op="qa.child", span_id="0" * 16):
                        pass
                root.set_context("response", {"status_code": 503})
                wait_samples()
            if case == "ordinary":
                try:
                    raise RuntimeError("QA ordinary condition")
                except RuntimeError as exc:
                    sentry_sdk.capture_exception(exc)
    finally:
        try:
            if global_scope.client is not previous:
                global_scope.client.flush()
                global_scope.client.close()
        finally:
            global_scope.set_client(previous)

    [(headers, txn)] = [
        (h, body) for h, kind, body in wire.items if kind == "transaction"
    ]
    [profile] = [body for _, kind, body in wire.items if kind == "profile"]
    trace = txn["contexts"]["trace"]
    assert trace["trace_id"] == root.trace_id
    assert trace["span_id"] == root.span_id
    assert txn["contexts"]["response"] == {"status_code": 503}
    [child] = txn["spans"]
    assert child["op"] == "qa.sibling"
    assert child["trace_id"] == root.trace_id
    assert child["span_id"] == sibling.span_id
    assert child["parent_span_id"] == root.span_id
    [linked] = profile["transactions"]
    assert linked["id"] == txn["event_id"]
    assert linked["trace_id"] == root.trace_id
    assert profile["profile"]["samples"]
    if case == "sampling":
        assert "trace" not in headers
    else:
        assert headers["trace"]["trace_id"] == root.trace_id
        if case == "upstream":
            assert "release" not in headers["trace"]
            assert "environment" not in headers["trace"]
        else:
            assert headers["trace"]["release"] == txn["release"] == "wire-test-42"
            assert headers["trace"]["environment"] == txn["environment"] == "production"

    if case == "ordinary":
        errors = [
            error
            for _, kind, body in wire.items
            if kind == "event"
            for error in body.get("exception", {}).get("values", [])
        ]
        assert any(
            error.get("type") == "RuntimeError"
            and error.get("value") == sentry._REDACTED
            and any(
                frame.get("function") == "test_trace_wire_contract"
                and frame.get("lineno", 0) > 0
                for frame in error["stacktrace"]["frames"]
            )
            for error in errors
        )
