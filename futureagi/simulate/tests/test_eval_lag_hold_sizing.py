from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest

from simulate.services import harness_usage


class _FakeReceiptQS:
    def __init__(self, pending_count: int) -> None:
        self._pending_count = pending_count

    def filter(self, *_args, **_kwargs):
        return self

    def exclude(self, *_args, **_kwargs):
        return self

    def values(self, *_fields):
        return self

    def distinct(self):
        return self

    def count(self) -> int:
        return self._pending_count


@pytest.mark.unit
def test_pending_eval_hold_scales_for_long_conversations(monkeypatch, settings):
    settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL = "0.02"
    monkeypatch.setattr(
        "simulate.services.harness_evals.runnable_eval_config_ids",
        lambda _rt_id: ["e1", "e2"],
    )
    monkeypatch.setattr(
        harness_usage.HostedHarnessReceipt,
        "no_workspace_objects",
        _FakeReceiptQS(pending_count=1),
    )

    short_job = SimpleNamespace(
        id="job-short",
        run_test_id="rt-1",
        payload={"max_turns": 20},
        fix_eval_cost_usd=Decimal("0.0000"),
        completed_count=1,
    )
    long_job = SimpleNamespace(
        id="job-long",
        run_test_id="rt-1",
        payload={"scenarios": [{"max_turns": 200}]},
        fix_eval_cost_usd=Decimal("0.0000"),
        completed_count=1,
    )

    # (1 pending + 1 asking) * 2 evals * $0.02 = $0.0800
    assert harness_usage.pending_eval_hold_usd(short_job) == Decimal("0.0800")
    # 200 turns -> 10x scale -> (1 + 1) * 2 * $0.20 = $0.8000
    assert harness_usage.pending_eval_hold_usd(long_job) == Decimal("0.8000")


@pytest.mark.unit
def test_pending_eval_hold_adapts_to_observed_real_eval_cost(monkeypatch, settings):
    settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL = "0.02"
    monkeypatch.setattr(
        "simulate.services.harness_evals.runnable_eval_config_ids",
        lambda _rt_id: ["e1", "e2"],
    )
    monkeypatch.setattr(
        harness_usage.HostedHarnessReceipt,
        "no_workspace_objects",
        _FakeReceiptQS(pending_count=1),
    )

    # 3 completed - 1 pending = 2 graded calls * 2 evals = 4 eval runs -> $0.30/eval
    job = SimpleNamespace(
        id="job-observed",
        run_test_id="rt-1",
        payload={"max_turns": 20},
        fix_eval_cost_usd=Decimal("1.2000"),
        completed_count=3,
    )
    # (1 pending + 1 asking) * 2 evals * $0.30 = $1.2000
    assert harness_usage.pending_eval_hold_usd(job) == Decimal("1.2000")
