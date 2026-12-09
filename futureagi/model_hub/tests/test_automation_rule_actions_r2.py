# ruff: noqa: F811 -- pytest fixtures come from test_automation_rule_actions
"""Automation actions r2: attempt-based rate cap, delivery-time https,
include_io credential scrub and locked tag merges."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from model_hub.models.annotation_queues import AutomationRuleReceipt
from model_hub.tests.test_automation_rule_actions import (  # noqa: F401
    ACTIONS,
    make_tags_rule,
    make_webhook_rule,
    run,
    world,
)
from tfc.utils.ssrf_guard import SsrfBlocked

pytestmark = pytest.mark.django_db

LEAKED_KEY = "sk-live-4f9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c"


def test_rate_cap_counts_failed_attempts_against_failing_receiver(world):
    rule = make_webhook_rule(world, rate_limit=2)
    ids = [str(uuid.uuid4()) for _ in range(3)]
    with patch(f"{ACTIONS}.post_webhook", side_effect=ValueError("500")) as post:
        result, _ = run(rule, ids)
    # Two items attempted (each with its bounded retries), the third deferred.
    assert {call.kwargs["json"]["source_id"] for call in post.call_args_list} == set(
        ids[:2]
    )
    assert result["failed"] == 2 and result["deferred"] == 1
    assert not AutomationRuleReceipt.objects.filter(rule=rule).exists()
    with patch(f"{ACTIONS}.post_webhook", side_effect=ValueError("500")) as again:
        result, _ = run(rule, ids)
    # The failed attempts used up the hourly cap: no further signed POSTs.
    assert again.call_count == 0
    assert result["added"] == 0 and result["deferred"] == 3


def test_rate_cap_counts_partial_success_attempts(world):
    rule = make_webhook_rule(world, rate_limit=3)
    ids = [str(uuid.uuid4()) for _ in range(3)]
    outcomes = iter([None] + [ValueError("down")] * 6)

    def post(*args, **kwargs):
        outcome = next(outcomes)
        if outcome is not None:
            raise outcome

    with patch(f"{ACTIONS}.post_webhook", side_effect=post):
        result, _ = run(rule, ids)
    assert result["added"] == 1 and result["failed"] == 2
    with patch(f"{ACTIONS}.post_webhook") as again:
        result, _ = run(rule, ids)
    assert again.call_count == 0 and result["deferred"] == 2


def test_rate_cap_window_expires_after_an_hour(world):
    from model_hub.services import automation_actions

    rule = make_webhook_rule(world, rate_limit=1)
    ids = [str(uuid.uuid4())]
    with patch(f"{ACTIONS}.post_webhook", side_effect=ValueError("500")):
        run(rule, ids)
    real = automation_actions.time.time
    with (
        patch(f"{ACTIONS}.time.time", side_effect=lambda: real() + 3700),
        patch(f"{ACTIONS}.post_webhook") as post,
    ):
        result, _ = run(rule, ids)
    assert post.call_count == 1 and result["added"] == 1


def test_rate_cap_fails_closed_when_attempt_counter_unavailable(world):
    rule = make_webhook_rule(world)
    broken = MagicMock()
    broken.get.side_effect = ConnectionError("cache down")
    broken.set.side_effect = ConnectionError("cache down")
    with (
        patch(f"{ACTIONS}._attempt_cache", return_value=broken),
        patch(f"{ACTIONS}.post_webhook") as post,
    ):
        result, _ = run(rule, [str(uuid.uuid4())])
    assert post.call_count == 0
    assert result["added"] == 0 and result["deferred"] == 1


def test_delivery_requires_https(world):
    rule = make_webhook_rule(world)
    with patch(f"{ACTIONS}.post_webhook") as post:
        run(rule, [str(uuid.uuid4())])
    assert post.call_args.kwargs["https_only"] is True


def test_post_webhook_https_only_refuses_cleartext_before_any_io():
    from tfc.utils import webhook_delivery

    with (
        patch.object(webhook_delivery, "_resolve_address") as resolve,
        patch.object(webhook_delivery, "_open_pinned_pool") as pool,
    ):
        with pytest.raises(SsrfBlocked):
            webhook_delivery.post_webhook(
                "http://hooks.example.com/futureagi",
                json={},
                headers={},
                timeout=10,
                https_only=True,
            )
    resolve.assert_not_called()
    pool.assert_not_called()


def test_include_io_scrubs_credentials_per_value(world):
    from model_hub.services import automation_actions

    rule = make_webhook_rule(world, include_io=True)
    root = SimpleNamespace(
        id="span-1",
        trace_id="trace-1",
        name="agent",
        status="OK",
        start_time=None,
        latency_ms=7,
        input=f"call the api with {LEAKED_KEY} please",
        output={"api_key": "plain-value-123", "answer": "done"},
    )
    reader = MagicMock()
    reader.__enter__.return_value = reader
    reader.roots_by_trace_ids.return_value = [root]
    with patch("tracer.services.clickhouse.v2.get_reader", return_value=reader):
        out = automation_actions.load_source_summaries(
            rule, world.project, ["trace-1"], include_io=True
        )
    summary = out["trace-1"]
    assert LEAKED_KEY not in summary["input"]
    assert "call the api with" in summary["input"]
    assert "plain-value-123" not in summary["output"]
    assert "done" in summary["output"]
    assert LEAKED_KEY not in json.dumps(summary)


def test_add_tags_locks_postgres_trace_row(world):
    from tracer.models.trace import Trace

    trace = Trace.objects.create(project=world.project, name="pg trace", tags=["a"])
    rule = make_tags_rule(world, tags=("b",))
    with CaptureQueriesContext(connection) as queries:
        result, _ = run(rule, [str(trace.pk)])
    assert result["added"] == 1
    if connection.vendor == "postgresql":
        assert any(
            "FOR UPDATE" in q["sql"] and "tracer_trace" in q["sql"]
            for q in queries.captured_queries
        )
    trace.refresh_from_db()
    assert trace.tags == ["a", "b"]
