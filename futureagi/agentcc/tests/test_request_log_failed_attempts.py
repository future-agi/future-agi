"""A request that a fallback answered names the provider that failed, in the
Logs search and the Logs export."""

import csv
import io
from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models.organization import Organization
from agentcc.models import AgentccRequestAttempt, AgentccRequestLog
from agentcc.services.failed_attempts import failed_attempts, with_failed_attempts

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]


def _log(organization, request_id, provider, tries, **fields):
    """A request that ``provider`` answered. ``tries`` are its attempts:
    (provider, outcome, error class, status code)."""
    log = AgentccRequestLog.no_workspace_objects.create(
        organization=organization,
        request_id=request_id,
        provider=provider,
        model="model",
        started_at=timezone.now(),
        status_code=200,
        attempt_count=len(tries),
        **fields,
    )
    for index, (name, outcome, error_class, status_code) in enumerate(tries, 1):
        AgentccRequestAttempt.objects.create(
            organization=organization,
            request_log=log,
            request_id=request_id,
            attempt_id=f"{organization.id}.{request_id}.{index}",
            index=index,
            kind="primary" if index == 1 else "model_fallback",
            provider=name,
            model=f"{name}-mini",
            outcome=outcome,
            error_class=error_class,
            status_code=status_code,
        )
    return log


SAVED = [
    ("spare-line", "error", "network", 502),
    ("slow-line", "timeout", "timeout", 504),
    ("proxy", "success", "", 200),
]


def _found(client, text, **params):
    response = client.get("/agentcc/request-logs/", {"q": text, **params})
    assert response.status_code == 200, response.json()
    return {row["request_id"] for row in response.json()["results"]}


def test_search_finds_a_request_by_the_provider_that_failed(auth_client, organization):
    _log(organization, "req-saved", "proxy", SAVED, fallback_used=True)
    _log(organization, "req-plain", "proxy", SAVED[-1:])
    foreign = Organization.objects.create(name="Failed attempts foreign org")
    _log(foreign, "req-foreign", "proxy", SAVED)
    # The same request id in both: the other one's attempts are not this one's.
    _log(foreign, "req-shared", "proxy", SAVED)
    _log(organization, "req-shared", "proxy", [SAVED[-1], SAVED[-1]])

    assert _found(auth_client, "spare-line") == {"req-saved"}
    assert _found(auth_client, "SLOW") == {"req-saved"}
    assert _found(auth_client, "proxy") == {"req-saved", "req-plain", "req-shared"}
    assert _found(auth_client, "nobody") == set()


def test_search_from_the_first_day_of_the_calendar(auth_client, organization):
    _log(organization, "req-saved", "proxy", SAVED)

    found = _found(auth_client, "spare-line", started_after="0001-01-01T00:00:00Z")
    assert found == {"req-saved"}


def test_search_reads_the_attempts_of_the_searched_time_only(auth_client, organization):
    now = timezone.now()
    _log(organization, "req-now", "proxy", SAVED)
    old = _log(organization, "req-old", "proxy", SAVED)
    AgentccRequestLog.no_workspace_objects.filter(pk=old.pk).update(
        started_at=now - timedelta(days=9)
    )
    old.attempts.update(created_at=now - timedelta(days=9))

    assert _found(auth_client, "spare-line") == {"req-now", "req-old"}
    start = now - timedelta(days=1)
    with CaptureQueriesContext(connection) as queries:
        found = _found(auth_client, "spare-line", started_after=start.isoformat())
    assert found == {"req-now"}

    searches = [q["sql"] for q in queries if "agentcc_request_attempt" in q["sql"]]
    assert searches
    for sql in searches:
        attempts = sql.split("agentcc_request_attempt", 1)[1]
        assert '"created_at" >= ' in attempts
        assert organization.id.hex in attempts


def test_export_names_every_failed_attempt_in_order(auth_client, organization):
    _log(organization, "req-saved", "proxy", SAVED, fallback_used=True)
    _log(organization, "req-plain", "proxy", SAVED[-1:])

    response = auth_client.get("/agentcc/request-logs/export/?export_format=csv")
    assert response.status_code == 200
    text = b"".join(response.streaming_content).decode()
    cells = {
        row["request_id"]: row["failed_attempts"]
        for row in csv.DictReader(io.StringIO(text))
    }
    assert cells == {
        "req-saved": (
            "spare-line/spare-line-mini (network); slow-line/slow-line-mini (timeout)"
        ),
        "req-plain": "",
    }

    logs = with_failed_attempts(AgentccRequestLog.no_workspace_objects.all())
    assert failed_attempts(logs.get(request_id="req-saved")) == [
        {
            "provider": "spare-line",
            "model": "spare-line-mini",
            "status_code": 502,
            "error_class": "network",
        },
        {
            "provider": "slow-line",
            "model": "slow-line-mini",
            "status_code": 504,
            "error_class": "timeout",
        },
    ]
    assert failed_attempts(logs.get(request_id="req-plain")) == []


def test_export_reads_the_attempts_in_one_query(
    organization, django_assert_num_queries
):
    for number in range(5):
        _log(organization, f"req-{number}", "proxy", SAVED)
    logs = with_failed_attempts(AgentccRequestLog.no_workspace_objects.all())
    with django_assert_num_queries(2):
        assert [len(failed_attempts(log)) for log in logs.iterator(1000)] == [2] * 5
