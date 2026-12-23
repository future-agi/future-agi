"""A webhook reports the cost of the request log, and null when it is not known."""

import uuid

import pytest

from agentcc.models import AgentccRequestLog
from agentcc.models.webhook import AgentccWebhook, AgentccWebhookEvent
from agentcc.services.log_ingestion import _ingest_org_logs


def _ingested(organization, **entry):
    """The stored log and the webhook event of one request."""
    AgentccWebhook.no_workspace_objects.create(
        organization=organization,
        name="all requests",
        url="https://hooks.example.invalid/all",
        events=["request.completed"],
        is_active=True,
    )
    request_id = f"req-{uuid.uuid4()}"
    _ingest_org_logs(
        organization,
        [
            {
                "request_id": request_id,
                "model": "a-model-nobody-prices",
                "status_code": 200,
                "prompt_tokens": 1000,
                "completion_tokens": 500,
                "total_tokens": 1500,
                **entry,
            }
        ],
    )
    log = AgentccRequestLog.no_workspace_objects.get(request_id=request_id)
    event = AgentccWebhookEvent.no_workspace_objects.get(organization=organization)
    return log, event


@pytest.mark.django_db
@pytest.mark.parametrize(
    "entry",
    [
        {"cost": 0, "metadata": {"cost_source": "unpriced"}},
        {"metadata": {"cost_source": "unpriced"}},
        {"cost": 0, "cost_source": "unpriced"},
        {
            "cost": 0,
            "metadata": {"cost_source": "unpriced"},
            "status_code": 502,
            "is_error": True,
        },
    ],
    ids=["zero", "missing", "top level", "failed"],
)
def test_an_unknown_cost_is_null(organization, entry):
    log, event = _ingested(organization, **entry)

    assert log.cost == 0
    assert "cost" in event.payload
    assert event.payload["cost"] is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "entry",
    [
        {"cost": 0, "metadata": {"cost_source": "org_custom"}},
        {"cost": 0, "status_code": 429, "prompt_tokens": 0, "completion_tokens": 0},
        {"cost": 0, "cache_hit": True, "metadata": {"cost_source": "unpriced"}},
    ],
    ids=["a price of zero", "refused", "cache hit"],
)
def test_a_request_that_cost_nothing_is_zero(organization, entry):
    _, event = _ingested(organization, **entry)

    assert event.payload["cost"] == 0


@pytest.mark.django_db
@pytest.mark.parametrize(
    "entry",
    [
        {"cost": 0.25, "metadata": {"cost_source": "catalogue"}},
        # The gateway had no price and the backend's own catalogue has one.
        {"cost": 0, "metadata": {"cost_source": "unpriced"}, "model": "gpt-4o"},
    ],
    ids=["priced by the gateway", "priced by the backend"],
)
def test_a_known_cost_is_the_one_of_the_request_log(organization, entry):
    log, event = _ingested(organization, **entry)

    assert log.cost > 0
    assert event.payload["cost"] == pytest.approx(float(log.cost), abs=1e-6)
