"""Tests for workspace environment-build cost estimates on /simulate/api/run-policy/."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone

from accounts.models.workspace import Workspace
from simulate.models import (
    HarnessAuthoringKey,
    HarnessAuthoringRequest,
    HostedHarnessAttempt,
    HostedHarnessJob,
)
from simulate.tests.test_run_budgets import (  # noqa: F401 - pytest fixtures
    cloud_billing as cloud_billing,
)
from simulate.tests.test_run_budgets import (
    oss_billing as oss_billing,
)

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("dollar_credit_client")]

POLICY = "/simulate/api/run-policy/"


def _make_build_job(
    organization,
    workspace,
    *,
    terminal_at=None,
    state=HostedHarnessJob.State.COMPLETED,
    environment=None,
):
    now = timezone.now()
    return HostedHarnessJob.no_workspace_objects.create(
        run_id=uuid4(),
        idempotency_key=f"build-cost-{uuid4()}",
        request_digest="sha256:build-cost",
        schema_version="1.0",
        seed=1,
        scenario_count=1,
        artifact_level="standard",
        max_artifact_bytes=1024 * 1024,
        deadline_at=now + timedelta(hours=5),
        organization=organization,
        workspace=workspace,
        environment=environment,
        state=state,
        terminal_at=terminal_at if terminal_at is not None else now,
        payload={"metadata": {"simulation_only": True}},
    )


def _add_attempt(
    job,
    attempt_number=1,
    *,
    failure_attribution=None,
    terminal_failure=None,
    authoring_usage_report=None,
):
    if failure_attribution == "platform_internal" and terminal_failure is None:
        terminal_failure = {"code": "sandbox_lost", "evidence_source": "platform"}
    return HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=attempt_number,
        expires_at=timezone.now() + timedelta(hours=5),
        failure_attribution=failure_attribution,
        terminal_failure=terminal_failure,
        authoring_usage_report=authoring_usage_report,
    )


def _add_key_and_request(
    job,
    attempt,
    *,
    scope=None,
    billable=True,
    report=None,
):
    now = timezone.now()
    key = HarnessAuthoringKey.no_workspace_objects.create(
        job=job,
        attempt=attempt,
        scope=scope or f"attempt:{attempt.id}:{uuid4().hex[:6]}",
        key_hash=uuid4().hex + uuid4().hex,
        encrypted_key="enc",
        billable=billable,
        expires_at=now + timedelta(hours=1),
    )
    HarnessAuthoringRequest.no_workspace_objects.create(
        key=key,
        request_id=f"req-{uuid4().hex[:8]}",
        model="gemini-3.7-flash",
        observed_at=now,
        report=report,
    )
    return key


def test_build_estimate_range_from_two_charged_builds(
    auth_client, organization, workspace, cloud_billing
):
    now = timezone.now()
    b1 = _make_build_job(
        organization, workspace, terminal_at=now - timedelta(minutes=20)
    )
    a1 = _add_attempt(b1)
    _add_key_and_request(b1, a1, report={"records": [{"credits": 77.54}]})

    b2 = _make_build_job(
        organization, workspace, terminal_at=now - timedelta(minutes=10)
    )
    a2 = _add_attempt(b2)
    _add_key_and_request(b2, a2, report={"records": [{"credits": 40}]})

    resp = auth_client.get(POLICY)
    assert resp.status_code == 200, resp.content
    assert resp.json()["build_estimate"] == {
        "available": True,
        "reason": None,
        "low": 0.40,
        "high": 0.78,
        "basis_builds": 2,
    }


def test_build_estimate_excludes_non_build_other_workspace_chat_fault_unpriced_and_zero(
    auth_client, organization, workspace, user, cloud_billing
):
    now = timezone.now()

    # Valid baseline build ($0.50).
    valid = _make_build_job(
        organization, workspace, terminal_at=now - timedelta(minutes=30)
    )
    _add_key_and_request(
        valid, _add_attempt(valid), report={"records": [{"credits": 50}]}
    )

    # Run job (has environment set) -> not counted.
    run_job = _make_build_job(
        organization,
        workspace,
        environment=valid,
        terminal_at=now - timedelta(minutes=25),
    )
    _add_key_and_request(
        run_job, _add_attempt(run_job), report={"records": [{"credits": 500}]}
    )

    # Another workspace's build -> not counted.
    other_ws = Workspace.no_workspace_objects.create(
        name="Other Build WS",
        organization=organization,
        is_active=True,
        created_by=user,
    )
    other_build = _make_build_job(
        organization, other_ws, terminal_at=now - timedelta(minutes=20)
    )
    _add_key_and_request(
        other_build, _add_attempt(other_build), report={"records": [{"credits": 900}]}
    )

    # Chat key ("lease:...") -> not counted.
    chat_build = _make_build_job(
        organization, workspace, terminal_at=now - timedelta(minutes=15)
    )
    _add_key_and_request(
        chat_build,
        _add_attempt(chat_build),
        scope=f"lease:{uuid4()}:fence",
        report={"records": [{"credits": 300}]},
    )

    # Attempt that failed through platform fault -> not counted.
    fault_build = _make_build_job(
        organization, workspace, terminal_at=now - timedelta(minutes=12)
    )
    _add_key_and_request(
        fault_build,
        _add_attempt(fault_build, failure_attribution="platform_internal"),
        report={"records": [{"credits": 400}]},
    )

    # Build with a chargeable request that has no price yet (report=None) -> not counted.
    unpriced_build = _make_build_job(
        organization, workspace, terminal_at=now - timedelta(minutes=10)
    )
    unpriced_attempt = _add_attempt(unpriced_build)
    _add_key_and_request(
        unpriced_build, unpriced_attempt, report={"records": [{"credits": 200}]}
    )
    _add_key_and_request(unpriced_build, unpriced_attempt, report=None)

    # Build that cost 0 -> not counted.
    zero_build = _make_build_job(
        organization, workspace, terminal_at=now - timedelta(minutes=5)
    )
    _add_key_and_request(
        zero_build, _add_attempt(zero_build), report={"records": [{"credits": 0}]}
    )

    resp = auth_client.get(POLICY)
    assert resp.status_code == 200, resp.content
    assert resp.json()["build_estimate"] == {
        "available": True,
        "reason": None,
        "low": 0.50,
        "high": 0.50,
        "basis_builds": 1,
    }


def test_build_estimate_still_counts_build_with_free_unpriced_requests(
    organization, workspace
):
    from simulate.selectors.build_cost import estimate_build

    build = _make_build_job(organization, workspace)
    charged_attempt = _add_attempt(build, attempt_number=1)
    _add_key_and_request(build, charged_attempt, report={"records": [{"credits": 60}]})
    # Unpriced request on a non-billable key is free and must not hide the build.
    _add_key_and_request(build, charged_attempt, billable=False, report=None)
    # Unpriced request on a platform-fault attempt is also free.
    fault_attempt = _add_attempt(
        build, attempt_number=2, failure_attribution="platform_internal"
    )
    _add_key_and_request(build, fault_attempt, billable=True, report=None)

    assert estimate_build(organization.id, workspace.id) == {
        "available": True,
        "reason": None,
        "low": 0.60,
        "high": 0.60,
        "basis_builds": 1,
    }


def test_build_estimate_handles_malformed_reports_and_deduplicates_metered_attempt(
    organization, workspace
):
    from simulate.selectors.build_cost import estimate_build

    # Malformed report: records=None and non-dict record items do not raise.
    b_null = _make_build_job(
        organization, workspace, terminal_at=timezone.now() - timedelta(minutes=10)
    )
    a_null = _add_attempt(b_null)
    _add_key_and_request(b_null, a_null, report={"records": None})
    _add_key_and_request(b_null, a_null, report={"records": ["bad", 123]})

    # Attempt both metered and with authoring_usage_report counts once (50, not 100).
    b_both = _make_build_job(
        organization, workspace, terminal_at=timezone.now() - timedelta(minutes=5)
    )
    a_both = _add_attempt(b_both, authoring_usage_report={"records": [{"credits": 50}]})
    _add_key_and_request(
        b_both, a_both, report={"records": ["not-a-dict", {"credits": 50}]}
    )

    assert estimate_build(organization.id, workspace.id) == {
        "available": True,
        "reason": None,
        "low": 0.50,
        "high": 0.50,
        "basis_builds": 1,
    }


def test_build_estimate_uses_only_five_newest_builds(organization, workspace):
    from simulate.selectors.build_cost import estimate_build

    now = timezone.now()
    # Oldest (6th) build is $9.99; newest 5 are $0.10..$0.50.
    for idx, credits in enumerate([999, 10, 20, 30, 40, 50]):
        job = _make_build_job(
            organization, workspace, terminal_at=now - timedelta(minutes=60 - idx * 5)
        )
        _add_key_and_request(
            job, _add_attempt(job), report={"records": [{"credits": credits}]}
        )

    assert estimate_build(organization.id, workspace.id) == {
        "available": True,
        "reason": None,
        "low": 0.10,
        "high": 0.50,
        "basis_builds": 5,
    }


def test_build_estimate_no_history_billing_off_and_db_error(
    auth_client, organization, workspace, cloud_billing
):
    # No builds -> no_history.
    resp = auth_client.get(POLICY)
    assert resp.status_code == 200, resp.content
    assert resp.json()["build_estimate"] == {
        "available": False,
        "reason": "no_history",
        "low": None,
        "high": None,
        "basis_builds": 0,
    }

    # Database error -> unavailable, route still answers 200.
    with patch(
        "simulate.selectors.build_cost._recent_build_usd",
        side_effect=RuntimeError("db error"),
    ):
        err_resp = auth_client.get(POLICY)
    assert err_resp.status_code == 200, err_resp.content
    assert err_resp.json()["build_estimate"] == {
        "available": False,
        "reason": "unavailable",
        "low": None,
        "high": None,
        "basis_builds": 0,
    }


def test_build_estimate_billing_off(auth_client, oss_billing):
    resp = auth_client.get(POLICY)
    assert resp.status_code == 200, resp.content
    assert resp.json()["build_estimate"] == {
        "available": False,
        "reason": "billing_off",
        "low": None,
        "high": None,
        "basis_builds": 0,
    }


def test_build_estimate_sub_half_cent_build_floors_to_one_cent(
    auth_client, organization, workspace, cloud_billing
):
    # 0.3 AI credits = $0.003, which rounds to 0.00 at 2dp; a real charged
    # build must floor to one display unit ($0.01) instead of showing 0.00.
    tiny = _make_build_job(organization, workspace)
    _add_key_and_request(
        tiny, _add_attempt(tiny), report={"records": [{"credits": 0.3}]}
    )

    resp = auth_client.get(POLICY)
    assert resp.status_code == 200, resp.content
    assert resp.json()["build_estimate"] == {
        "available": True,
        "reason": None,
        "low": 0.01,
        "high": 0.01,
        "basis_builds": 1,
    }

    # Alongside a $0.50 build, low stays floored at $0.01 and high is $0.50.
    normal = _make_build_job(
        organization, workspace, terminal_at=timezone.now() + timedelta(minutes=1)
    )
    _add_key_and_request(
        normal, _add_attempt(normal), report={"records": [{"credits": 50}]}
    )
    resp2 = auth_client.get(POLICY)
    assert resp2.status_code == 200, resp2.content
    assert resp2.json()["build_estimate"] == {
        "available": True,
        "reason": None,
        "low": 0.01,
        "high": 0.50,
        "basis_builds": 2,
    }


def test_build_estimate_stops_after_five_priced_builds_and_bounds_queries(
    organization, workspace
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from simulate.selectors.build_cost import estimate_build

    now = timezone.now()
    # Seed 12 priced builds (oldest 7 should never have their keys/requests read).
    older_ids: list[str] = []
    for idx in range(12):
        job = _make_build_job(
            organization, workspace, terminal_at=now - timedelta(minutes=120 - idx * 5)
        )
        _add_key_and_request(
            job, _add_attempt(job), report={"records": [{"credits": (idx + 1) * 10}]}
        )
        if idx < 7:
            older_ids.append(str(job.id).replace("-", ""))

    with CaptureQueriesContext(connection) as ctx:
        result = estimate_build(organization.id, workspace.id)

    assert result == {
        "available": True,
        "reason": None,
        "low": 0.80,
        "high": 1.20,
        "basis_builds": 5,
    }
    # 1 query for candidate job IDs + 1 batch of (keys, requests, attempts) = 4 queries.
    assert len(ctx) <= 4, [q["sql"] for q in ctx]

    # None of the older 7 builds' IDs may appear in key/attempt follow-up queries.
    followup_sql = "\n".join(q["sql"] for q in ctx[1:])
    for old_hex in older_ids:
        assert old_hex not in followup_sql.replace("-", "")

    # Attempt queries must use .only(...) and not select heavy unrelated JSON columns.
    attempt_queries = [
        q["sql"] for q in ctx[1:] if "simulate_hosted_harness_attempt" in q["sql"]
    ]
    assert attempt_queries
    for sql in attempt_queries:
        assert "sandbox_runtime" not in sql
        assert "receipt_history" not in sql
