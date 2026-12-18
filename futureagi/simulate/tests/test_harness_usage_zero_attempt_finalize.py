"""Unit tests for finalizing cost on terminal runs with zero sandbox attempts."""

from __future__ import annotations

import uuid
from contextlib import nullcontext
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from simulate.selectors import run_cost
from simulate.services import harness_usage


class _FakeJobManager:
    def __init__(self, job):
        self._job = job

    def select_for_update(self, **kwargs):
        return self

    def select_related(self, *fields):
        return self

    def filter(self, **kwargs):
        return self

    def first(self):
        return self._job


class _FakeCountQuery:
    def __init__(self, values):
        self._values = list(values)

    def filter(self, **kwargs):
        return self

    def values_list(self, *fields, flat=False):
        return list(self._values)

    def count(self):
        return len(self._values)


def _make_job(*, state: str, cost_final_at=None, fix_eval_cost_usd=None):
    saved_fields = []
    job = SimpleNamespace(
        id=uuid.uuid4(),
        state=state,
        fix_run_id=None,
        test_execution_id=None,
        test_execution=None,
        fix_cost_usd=None,
        final_usd=None,
        cost_final_at=cost_final_at,
        cost_adjusted_at=None,
        fix_eval_cost_usd=fix_eval_cost_usd,
        limit_reached_at=None,
        payload={},
    )
    job.save = lambda update_fields=None: saved_fields.append(list(update_fields or []))
    return job, saved_fields


def _run_finalize(
    job,
    *,
    attempt_ids: list,
    sealed_receipt_ids: list,
    sim_usd: Decimal = Decimal("0.0000"),
) -> bool:
    with (
        patch.object(harness_usage, "is_oss", return_value=False),
        patch.object(harness_usage, "is_cloud_billing_active", return_value=True),
        patch.object(harness_usage, "_is_run_job", return_value=True),
        patch.object(harness_usage, "_compute_run_sim_usd", return_value=sim_usd),
        patch.object(
            harness_usage.transaction,
            "atomic",
            side_effect=lambda *a, **kw: nullcontext(),
        ),
        patch.object(
            harness_usage,
            "HostedHarnessJob",
            SimpleNamespace(_base_manager=_FakeJobManager(job)),
        ),
        patch.object(
            harness_usage,
            "HostedHarnessAttempt",
            SimpleNamespace(no_workspace_objects=_FakeCountQuery(attempt_ids)),
        ),
        patch.object(
            harness_usage,
            "HostedHarnessCleanupReceipt",
            SimpleNamespace(no_workspace_objects=_FakeCountQuery(sealed_receipt_ids)),
        ),
    ):
        return harness_usage.finalize_run_cost(job.id)


def test_terminal_job_with_zero_attempts_finalizes_cost_as_final():
    job, saved_fields = _make_job(state="failed")

    finalized = _run_finalize(job, attempt_ids=[], sealed_receipt_ids=[])

    assert finalized is True
    assert job.cost_final_at is not None
    assert job.final_usd == Decimal("0.0000")
    assert job.fix_cost_usd == Decimal("0.0000")
    assert saved_fields

    with (
        patch.object(run_cost, "is_cloud_billing_active", return_value=False),
        patch.object(run_cost, "job_stopped_by_usage_limit", return_value=None),
        patch.object(run_cost, "_not_started_count", return_value=0),
        patch.object(run_cost, "job_dollar_cap", return_value=None),
    ):
        cost_view = run_cost._hosted_job_cost(job, include_detail=False)
    assert cost_view["state"] == "final"


def test_non_terminal_job_with_zero_attempts_remains_provisional():
    job, _ = _make_job(state="running")

    finalized = _run_finalize(job, attempt_ids=[], sealed_receipt_ids=[])

    assert finalized is False
    assert job.cost_final_at is None
    assert job.final_usd is None
    assert job.fix_cost_usd == Decimal("0.0000")


def test_terminal_job_with_unsealed_attempt_still_waits_for_sealing():
    job, _ = _make_job(state="completed")
    attempt_id = uuid.uuid4()

    finalized_before = _run_finalize(
        job,
        attempt_ids=[attempt_id],
        sealed_receipt_ids=[],
        sim_usd=Decimal("0.2000"),
    )
    assert finalized_before is False
    assert job.cost_final_at is None

    finalized_after = _run_finalize(
        job,
        attempt_ids=[attempt_id],
        sealed_receipt_ids=[attempt_id],
        sim_usd=Decimal("0.2000"),
    )
    assert finalized_after is True
    assert job.cost_final_at is not None
    assert job.final_usd == Decimal("0.2000")
