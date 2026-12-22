"""A gateway webhook receives one budget.exceeded per budget level and period,
not one per refused request."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from agentcc.services.log_ingestion import (
    _budget_dedupe_key,
    _budget_key_expiry,
    _dispatch_webhook_events,
)

DELIVER = "agentcc.services.webhook_delivery.deliver_webhook_events"

# Dispatch tests run in the current month: a key is pruned once its period is
# over, so fixed dates would stop deduplicating when the calendar passes them.
NOW = datetime.now(UTC).replace(microsecond=0)
MONTH = NOW.replace(day=1, hour=0, minute=0, second=0)
NEXT_MONTH = (MONTH + timedelta(days=32)).replace(day=1)


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _webhook(organization, name, events, filters=None):
    from agentcc.models.webhook import AgentccWebhook

    return AgentccWebhook.no_workspace_objects.create(
        organization=organization,
        name=name,
        url=f"https://hooks.example.invalid/{name}",
        events=events,
        filters=filters or {},
        is_active=True,
    )


def _refused(
    organization,
    request_id,
    *,
    level="org",
    period="monthly",
    start=_iso(MONTH),
    timestamp=_iso(NOW),
    error_code="org_budget_exceeded",
    metadata=None,
):
    refusal = {"budget_exceeded_level": level, "budget_period": period}
    if start is not None:
        refusal["budget_period_start"] = start
    if level is None:
        refusal = {}
    return {
        "request_id": request_id,
        "model": "gpt-5.5",
        "auth_key_id": "gw-budget-key",
        "status_code": 429,
        "error_code": error_code,
        "timestamp": timestamp,
        "metadata": {
            "org_id": str(organization.id),
            **refusal,
            **(metadata or {}),
        },
    }


def _received(webhook, event_type="budget.exceeded"):
    from agentcc.models.webhook import AgentccWebhookEvent

    return sorted(
        e.payload["request_id"]
        for e in AgentccWebhookEvent.no_workspace_objects.filter(
            webhook=webhook, event_type=event_type
        )
    )


def _dispatch(organization, logs):
    with patch(DELIVER):
        _dispatch_webhook_events(organization, logs)


# --- the key and its expiry (no database) ------------------------------------


def test_the_key_is_the_level_and_period_start_when_the_refusal_names_them():
    entry = {
        "error_code": "budget_exceeded",
        "timestamp": "2026-12-22T10:00:00Z",
        "metadata": {
            "budget_exceeded_level": "key_id:k-1",
            "budget_period": "weekly",
            "budget_period_start": "2026-12-21T00:00:00Z",
        },
    }
    assert _budget_dedupe_key(entry) == "level|key_id:k-1|2026-12-21T00:00:00Z"
    assert _budget_key_expiry(entry) == datetime(2026, 12, 28, tzinfo=UTC)


@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {"budget_exceeded_level": "org"},
        {"budget_exceeded_level": "org", "budget_period_start": "not-a-time"},
        {"budget_exceeded_level": "bogus", "budget_period_start": "2026-12-01"},
        {"budget_exceeded_level": "key:", "budget_period_start": "2026-12-01"},
        {"budget_exceeded_level": "x" * 300, "budget_period_start": "2026-12-01"},
        # A period that starts after the request is not the request's period.
        {"budget_exceeded_level": "org", "budget_period_start": "2027-01-05"},
        {"budget_exceeded_level": ["org"], "budget_period_start": "2026-12-01"},
    ],
)
def test_without_a_usable_refusal_the_key_is_the_code_and_the_utc_day(metadata):
    entry = {
        "error_code": "org_budget_exceeded",
        "timestamp": "2026-12-22T23:30:00-02:00",
        "metadata": metadata,
    }
    assert _budget_dedupe_key(entry) == "code|org_budget_exceeded|2026-12-23"
    assert _budget_key_expiry(entry) == datetime(2026, 12, 24, tzinfo=UTC)


@pytest.mark.parametrize(
    "period,start,expected",
    [
        ("daily", "2026-12-22T00:00:00Z", datetime(2026, 12, 23, tzinfo=UTC)),
        ("monthly", "2026-12-01T00:00:00Z", datetime(2027, 1, 1, tzinfo=UTC)),
        ("monthly", "2026-01-31T00:00:00Z", datetime(2026, 2, 28, tzinfo=UTC)),
        ("total", "2026-01-01T00:00:00Z", None),
        (None, "2026-12-01T00:00:00Z", datetime(2027, 1, 1, tzinfo=UTC)),
    ],
)
def test_a_key_expires_when_its_period_is_over(period, start, expected):
    entry = {
        "error_code": "budget_exceeded",
        "timestamp": "2026-12-22T10:00:00Z",
        "metadata": {
            "budget_exceeded_level": "team:ml",
            "budget_period_start": start,
            **({"budget_period": period} if period else {}),
        },
    }
    assert _budget_key_expiry(entry) == expected


# --- dispatch ------------------------------------------------------------------


@pytest.mark.django_db
def test_a_burst_of_refusals_sends_one_budget_event_per_webhook(organization):
    budget = _webhook(organization, "budget", ["budget.exceeded"])
    other = _webhook(organization, "budget-2", ["budget.exceeded"])
    everything = _webhook(organization, "everything", ["request.completed"])
    logs = [_refused(organization, f"refused-{i}") for i in range(5)]

    _dispatch(organization, logs)

    assert _received(budget) == ["refused-0"]
    assert _received(other) == ["refused-0"]
    # Other events are still one per request.
    assert _received(everything, "request.completed") == [
        f"refused-{i}" for i in range(5)
    ]

    budget.refresh_from_db()
    key = f"level|org|{_iso(MONTH)}"
    assert budget.budget_event_keys == {key: NEXT_MONTH.isoformat()}


@pytest.mark.django_db
def test_a_later_batch_in_the_same_period_sends_nothing_new(organization):
    budget = _webhook(organization, "budget", ["budget.exceeded"])
    _dispatch(organization, [_refused(organization, "first")])
    _dispatch(
        organization,
        [_refused(organization, "again", timestamp=_iso(NOW + timedelta(hours=1)))],
    )
    assert _received(budget) == ["first"]


@pytest.mark.django_db
def test_a_new_period_or_level_sends_a_new_event(organization):
    budget = _webhook(organization, "budget", ["budget.exceeded"])
    _dispatch(
        organization,
        [
            _refused(organization, "december"),
            _refused(organization, "team", level="team:ml"),
            _refused(organization, "december-again"),
        ],
    )
    _dispatch(
        organization,
        [
            _refused(
                organization,
                "next-month",
                start=_iso(NEXT_MONTH),
                timestamp=_iso(NEXT_MONTH + timedelta(hours=1)),
            )
        ],
    )
    assert _received(budget) == ["december", "next-month", "team"]


@pytest.mark.django_db
def test_a_refusal_without_its_level_is_sent_once_per_code_and_day(organization):
    budget = _webhook(organization, "budget", ["budget.exceeded"])
    _dispatch(
        organization,
        [
            _refused(organization, "day1-a", level=None),
            _refused(organization, "day1-b", level=None),
            _refused(
                organization, "day1-key", level=None, error_code="budget_exceeded"
            ),
            _refused(
                organization,
                "day2",
                level=None,
                timestamp=_iso(NOW + timedelta(days=1)),
            ),
        ],
    )
    assert _received(budget) == ["day1-a", "day1-key", "day2"]


@pytest.mark.django_db
def test_a_refusal_the_filters_exclude_does_not_use_up_the_key(organization):
    checkout = _webhook(
        organization,
        "checkout",
        ["budget.exceeded"],
        {"metadata": {"application": ["checkout"]}},
    )
    everyone = _webhook(organization, "everyone", ["budget.exceeded"])
    _dispatch(
        organization,
        [
            _refused(organization, "billing", metadata={"application": "billing"}),
            _refused(organization, "checkout-1", metadata={"application": "checkout"}),
            _refused(organization, "checkout-2", metadata={"application": "checkout"}),
        ],
    )
    assert _received(checkout) == ["checkout-1"]
    assert _received(everyone) == ["billing"]


@pytest.mark.django_db
def test_an_expired_key_is_dropped_and_its_level_notified_again(organization):
    budget = _webhook(organization, "budget", ["budget.exceeded"])
    old = (datetime.now(UTC) - timedelta(days=40)).isoformat()
    budget.budget_event_keys = {"level|org|2026-10-01T00:00:00Z": old}
    budget.save(update_fields=["budget_event_keys"])

    _dispatch(organization, [_refused(organization, "now")])

    budget.refresh_from_db()
    assert _received(budget) == ["now"]
    assert list(budget.budget_event_keys) == [f"level|org|{_iso(MONTH)}"]


@pytest.mark.django_db
def test_a_failed_event_write_does_not_spend_the_key(organization):
    from agentcc.models.webhook import AgentccWebhookEvent

    budget = _webhook(organization, "budget", ["budget.exceeded"])
    with (
        patch.object(
            type(AgentccWebhookEvent.no_workspace_objects),
            "bulk_create",
            side_effect=RuntimeError("write failed"),
        ),
        pytest.raises(RuntimeError),
    ):
        _dispatch(organization, [_refused(organization, "lost")])

    budget.refresh_from_db()
    assert budget.budget_event_keys == {}

    _dispatch(organization, [_refused(organization, "retried")])
    assert _received(budget) == ["retried"]


@pytest.mark.django_db
def test_ingestion_sends_one_budget_event_for_a_refused_burst(organization):
    from agentcc.models import AgentccAPIKey
    from agentcc.services.log_ingestion import ingest_request_logs

    AgentccAPIKey.objects.create(
        gateway_key_id="gw-budget-key", name="budget-key", organization=organization
    )
    budget = _webhook(organization, "budget", ["budget.exceeded"])
    with patch(DELIVER):
        ingest_request_logs([_refused(organization, f"burst-{i}") for i in range(3)])
        ingest_request_logs([_refused(organization, "burst-late")])

    assert _received(budget) == ["burst-0"]
