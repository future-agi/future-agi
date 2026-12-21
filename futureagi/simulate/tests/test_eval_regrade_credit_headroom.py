"""Unit tests for per-run credit headroom enforcement on post-run eval queueing
and run re-grading.

Covers both ``queue_evals_for_finished_calls`` (used by ``add_run_evaluation``)
and ``regrade_run_evals`` (used by ``run_evaluations`` and ``run_new_evals``)
across four scenarios: under-limit allowed, at-limit refused,
projected-over-limit refused with ``409 run_limit_reached`` (accounting for
``max_credits - spend - holds``), and runs with no ``max_credits`` allowed.
"""

from __future__ import annotations

import importlib
import pathlib
import sys
import types
import uuid
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


class _HostedHarnessErrorStub(Exception):
    def __init__(
        self, code, message, *, status_code=400, retryable=False, details=None
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.retryable = retryable
        self.details = details


def _load_real_or_stub_modules():
    """Import ``harness_run_evals`` and ``run_regrade`` directly when Django is
    configured, or with minimal in-memory stubs when running standalone."""
    try:
        from django.conf import settings as dj_settings

        if dj_settings.configured:
            from simulate.services import harness_run_evals, run_regrade
            from simulate.services.hosted_harness import HostedHarnessError

            return harness_run_evals, run_regrade, HostedHarnessError, False
    except Exception:
        pass

    def _pkg(name: str, pkg_path: list[str] | None = None):
        mod = sys.modules.get(name)
        if mod is None:
            mod = types.ModuleType(name)
            mod.__path__ = pkg_path if pkg_path is not None else []
            sys.modules[name] = mod
        return mod

    futureagi_dir = pathlib.Path(__file__).resolve().parents[2]
    sim_dir = futureagi_dir / "simulate"
    if str(futureagi_dir) not in sys.path:
        sys.path.insert(0, str(futureagi_dir))

    if "structlog" not in sys.modules:
        sl = _pkg("structlog")
        sl.get_logger = lambda *_a, **_kw: MagicMock()

    _pkg("django")
    dj_conf = _pkg("django.conf")
    dj_conf.settings = SimpleNamespace(AGENT_FIX_WORST_CASE_USD_PER_EVAL="0.02")
    dj_db = _pkg("django.db")
    dj_db.transaction = SimpleNamespace(
        atomic=lambda *a, **kw: nullcontext(),
        on_commit=lambda fn, **_kw: fn(),
    )
    dj_db_models = _pkg("django.db.models")
    dj_db_models.Exists = MagicMock()
    dj_db_models.OuterRef = MagicMock()
    dj_db_models.Count = MagicMock()
    _pkg("django.utils")
    dj_tz = _pkg("django.utils.timezone")
    dj_tz.now = lambda: datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)
    dj_tz.is_naive = lambda dt: dt.tzinfo is None
    dj_tz.make_aware = lambda dt, tz: dt.replace(tzinfo=tz)
    dj_tz.get_default_timezone = lambda: UTC
    dj_dp = _pkg("django.utils.dateparse")
    dj_dp.parse_datetime = lambda s: datetime.fromisoformat(s) if s else None

    _pkg("simulate", [str(sim_dir)])
    sim_models = _pkg("simulate.models")

    class _CallStatus:
        COMPLETED = "COMPLETED"
        FAILED = "FAILED"
        CANCELLED = "CANCELLED"

    class _ExecutionStatus:
        COMPLETED = "COMPLETED"
        EVALUATING = "EVALUATING"
        CANCELLED = "CANCELLED"
        CANCELLING = "CANCELLING"

    class _JobState:
        COMPLETED = "completed"
        FAILED = "failed"
        CANCELED = "canceled"

    sim_models.CallExecution = SimpleNamespace(
        CallStatus=_CallStatus,
        objects=MagicMock(),
        no_workspace_objects=MagicMock(),
    )
    sim_models.SimulateEvalConfig = SimpleNamespace(objects=MagicMock())
    sim_models.TestExecution = SimpleNamespace(
        ExecutionStatus=_ExecutionStatus,
        objects=MagicMock(),
        all_objects=MagicMock(),
    )
    sim_models.RunTest = SimpleNamespace(objects=MagicMock())
    sim_models.HostedHarnessJob = SimpleNamespace(
        State=_JobState,
        no_workspace_objects=MagicMock(),
    )

    _pkg("simulate.services", [str(sim_dir / "services")])
    he = _pkg("simulate.services.harness_evals")
    he.regrade_mapping = lambda cfg: {"output": "response"}
    he.require_recording_if_mapped = lambda *a, **kw: None
    he.live_eval_config_ids = lambda *_a, **_kw: set()
    he.runnable_eval_config_ids = lambda *_a, **_kw: set()

    rs = _pkg("simulate.services.regrade_snapshot")
    rs.GRADING_SNAPSHOT_KEY = "grading_snapshot"
    rs.build_grading_snapshot = lambda *_a, **_kw: {}
    rs.estimate_regrade_credits = lambda *_a, **_kw: 0.0
    rs.eval_config_grading_hash = lambda *_a, **_kw: "hash"
    rs.merge_grading_snapshot = lambda prev, *_a, **_kw: prev

    _pkg("simulate.utils", [str(sim_dir / "utils")])
    verdicts = _pkg("simulate.utils.verdicts")
    verdicts.has_stored_verdict = lambda *_a, **_kw: False
    verdicts.is_current_verdict = lambda *_a, **_kw: False
    verdicts.pending_placeholder = lambda existing=None, **_kw: {"status": "pending"}

    ss = _pkg("simulate.services.scoring_status")
    ss.scoring_due = lambda *_a, **_kw: SimpleNamespace(eval_side=False)
    ss.scoring_input_from_call = lambda call: call
    ss.CALL_SCORING_OPEN_Q = MagicMock()
    ss.CALL_TERMINAL_STATUSES = ()

    ers = _pkg("simulate.services.eval_result_store")
    ers.keep_replaced_verdicts = MagicMock()
    ers.replaced_verdict_rows = lambda **_kw: []

    te = _pkg("simulate.services.test_executor")
    te._run_simulate_evaluations_task = MagicMock()
    te.dispatch_harness_run_eval_batch_task = MagicMock()
    te.run_new_evals_on_call_executions_task = MagicMock()

    ccm = _pkg("simulate.services.credit_cap_migration")
    ccm.job_dollar_cap = lambda job: (
        Decimal(str(job.max_credits)) if job.max_credits is not None else None
    )

    hu = _pkg("simulate.services.harness_usage")
    hu.NATIVE_RUN_BUDGET_KEY = "run_budget"
    hu.is_cloud_billing_active = lambda: True
    hu.credits_decimal = lambda usd: Decimal(str(usd or 0)).quantize(Decimal("0.01"))
    hu.pending_eval_hold_usd = lambda job, *, include_asking_call=True: Decimal(
        "0.0000"
    )
    hu.native_pending_eval_hold_usd = lambda execution, *, include_asking_call=True: (
        Decimal("0.0000")
    )

    hh = _pkg("simulate.services.hosted_harness")
    hh.HostedHarnessError = _HostedHarnessErrorStub
    hh._current_run_spent_credits = lambda job: 0.0

    nrb = _pkg("simulate.services.native_run_budget")
    nrb._execution_org_id_from_model = lambda ex: "org-1"
    nrb._native_spent_credits = lambda exec_id, budget, *, org_id=None: 0.0

    harness_run_evals = importlib.import_module("simulate.services.harness_run_evals")
    run_regrade = importlib.import_module("simulate.services.run_regrade")
    return harness_run_evals, run_regrade, _HostedHarnessErrorStub, True


HRE, RR, HostedHarnessErrorCls, _STANDALONE = _load_real_or_stub_modules()


def _make_call(call_id=None, *, eval_completed=True):
    return SimpleNamespace(
        id=call_id or uuid.uuid4(),
        call_metadata={"eval_completed": eval_completed},
        eval_outputs={},
        status="COMPLETED",
        completed_at=None,
        ended_at=None,
        created_at=None,
        conversation_metrics_data=None,
        overall_score=None,
        updated_at=None,
    )


def _make_execution(run_test_id, *, execution_metadata=None, org_id="org-1"):
    run_test = SimpleNamespace(
        id=run_test_id,
        organization_id=org_id,
        workspace_id="ws-1",
        enable_tool_evaluation=False,
        save=MagicMock(),
    )
    return SimpleNamespace(
        id=uuid.uuid4(),
        run_test_id=run_test_id,
        run_test=run_test,
        status="COMPLETED",
        execution_metadata=execution_metadata or {},
        picked_up_by_executor=False,
        save=MagicMock(),
    )


def _make_eval_config(run_test_id, name="eval-a"):
    return SimpleNamespace(
        id=uuid.uuid4(),
        run_test_id=run_test_id,
        eval_template_id=uuid.uuid4(),
        name=name,
        config={},
        mapping={"output": "response"},
        filters=[],
        model="",
        kb_id_id=None,
        error_localizer=False,
        eval_template=SimpleNamespace(
            config={"output": "Pass/Fail"},
            name=name,
            owner="user",
            eval_type="llm",
        ),
    )


def _stub_job_dollar_cap(job):
    return Decimal(str(job.max_credits)) if job.max_credits is not None else None


@contextmanager
def _patch_queue_orm(execution, calls, run_job):
    """Patch ORM managers, transactions, and helper lookups used by
    ``queue_evals_for_finished_calls`` so tests run cleanly both standalone
    and under the full Django test suite."""
    te_qs = MagicMock()
    te_qs.only.return_value.get.return_value = execution
    te_update_qs = MagicMock()
    te_update_qs.update.return_value = 1

    ce_qs = MagicMock()
    ce_qs.filter.return_value.only.return_value.order_by.return_value = calls

    job_qs = MagicMock()
    job_qs.order_by.return_value.first.return_value = run_job

    with ExitStack() as stack:
        stack.enter_context(
            patch.object(
                HRE.transaction, "atomic", side_effect=lambda *a, **kw: nullcontext()
            )
        )
        stack.enter_context(
            patch.object(
                HRE.transaction, "on_commit", side_effect=lambda fn, **_kw: fn()
            )
        )
        stack.enter_context(
            patch(
                "django.conf.settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL",
                "0.02",
                create=True,
            )
        )
        stack.enter_context(
            patch.object(
                HRE, "regrade_mapping", side_effect=lambda _cfg: {"output": "response"}
            )
        )
        stack.enter_context(patch.object(HRE, "is_current_verdict", return_value=False))
        stack.enter_context(
            patch.object(
                HRE,
                "pending_placeholder",
                side_effect=lambda existing=None, **_kw: {"status": "pending"},
            )
        )
        stack.enter_context(
            patch.object(
                HRE, "merge_grading_snapshot", side_effect=lambda prev, *_a, **_kw: prev
            )
        )
        stack.enter_context(
            patch(
                "simulate.services.harness_evals.live_eval_config_ids",
                return_value=set(),
            )
        )
        stack.enter_context(
            patch(
                "simulate.services.harness_evals.runnable_eval_config_ids",
                return_value=set(),
            )
        )
        stack.enter_context(
            patch(
                "simulate.services.scoring_status.scoring_due",
                return_value=SimpleNamespace(eval_side=False),
            )
        )
        stack.enter_context(
            patch(
                "simulate.services.scoring_status.scoring_input_from_call",
                side_effect=lambda call: call,
            )
        )
        stack.enter_context(
            patch(
                "simulate.services.eval_result_store.keep_replaced_verdicts",
                MagicMock(),
            )
        )
        stack.enter_context(
            patch(
                "simulate.services.eval_result_store.replaced_verdict_rows",
                return_value=[],
            )
        )
        stack.enter_context(
            patch(
                "simulate.services.credit_cap_migration.job_dollar_cap",
                side_effect=_stub_job_dollar_cap,
            )
        )
        stack.enter_context(
            patch(
                "simulate.services.native_run_budget._execution_org_id_from_model",
                return_value="org-1",
            )
        )
        stack.enter_context(
            patch.object(
                HRE.TestExecution.objects, "select_for_update", return_value=te_qs
            )
        )
        stack.enter_context(
            patch.object(HRE.TestExecution.objects, "filter", return_value=te_update_qs)
        )
        stack.enter_context(
            patch.object(
                HRE.CallExecution.objects, "select_for_update", return_value=ce_qs
            )
        )
        bulk_mock = stack.enter_context(
            patch.object(HRE.CallExecution.objects, "bulk_update", MagicMock())
        )
        stack.enter_context(
            patch(
                "simulate.models.HostedHarnessJob.no_workspace_objects.filter",
                return_value=job_qs,
            )
        )
        dispatch_mock = stack.enter_context(
            patch.object(HRE, "_dispatch_batch_after_commit", MagicMock())
        )
        yield bulk_mock, dispatch_mock


class TestQueueEvalsCreditHeadroom:
    """Tests for ``queue_evals_for_finished_calls`` (``add_run_evaluation`` path)."""

    def test_under_limit_allowed(self):
        run_test_id = uuid.uuid4()
        execution = _make_execution(run_test_id)
        cfg = _make_eval_config(run_test_id)
        calls = [_make_call(), _make_call()]  # 2 * $0.02 = 0.04 credits
        run_job = SimpleNamespace(
            id=uuid.uuid4(), max_credits=Decimal("5.00"), limit_reached_at=None
        )

        with (
            _patch_queue_orm(execution, calls, run_job) as (bm, dm),
            patch(
                "simulate.services.harness_usage.is_cloud_billing_active",
                return_value=True,
            ),
            patch(
                "simulate.services.hosted_harness._current_run_spent_credits",
                return_value=1.0,
            ),
            patch(
                "simulate.services.harness_usage.pending_eval_hold_usd",
                return_value=Decimal("0.0000"),
            ),
        ):
            counts = HRE.queue_evals_for_finished_calls(
                execution, [cfg], keep_replaced=False
            )

        assert counts[str(cfg.id)]["queued"] == 2
        assert bm.call_count == 1
        assert dm.call_count == 1

    def test_at_limit_refused(self):
        run_test_id = uuid.uuid4()
        execution = _make_execution(run_test_id)
        cfg = _make_eval_config(run_test_id)
        calls = [_make_call()]
        run_job = SimpleNamespace(
            id=uuid.uuid4(), max_credits=Decimal("5.00"), limit_reached_at=None
        )

        with (
            _patch_queue_orm(execution, calls, run_job) as (bm, dm),
            patch(
                "simulate.services.harness_usage.is_cloud_billing_active",
                return_value=True,
            ),
            patch(
                "simulate.services.hosted_harness._current_run_spent_credits",
                return_value=5.0,
            ),
            pytest.raises(HostedHarnessErrorCls) as exc_info,
        ):
            HRE.queue_evals_for_finished_calls(execution, [cfg], keep_replaced=False)

        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "run_limit_reached"
        assert bm.call_count == 0
        assert dm.call_count == 0

    def test_projected_over_limit_refused_before_stamping(self):
        """50 finished calls * $0.02 = 1.00 credits exceeds 0.50 remaining headroom."""
        run_test_id = uuid.uuid4()
        execution = _make_execution(run_test_id)
        cfg = _make_eval_config(run_test_id)
        calls = [_make_call() for _ in range(50)]
        run_job = SimpleNamespace(
            id=uuid.uuid4(), max_credits=Decimal("5.00"), limit_reached_at=None
        )

        with (
            _patch_queue_orm(execution, calls, run_job) as (bm, dm),
            patch(
                "simulate.services.harness_usage.is_cloud_billing_active",
                return_value=True,
            ),
            patch(
                "simulate.services.hosted_harness._current_run_spent_credits",
                return_value=4.50,
            ),
            patch(
                "simulate.services.harness_usage.pending_eval_hold_usd",
                return_value=Decimal("0.0000"),
            ),
            pytest.raises(HostedHarnessErrorCls) as exc_info,
        ):
            HRE.queue_evals_for_finished_calls(execution, [cfg], keep_replaced=False)

        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "run_limit_reached"
        assert bm.call_count == 0
        assert dm.call_count == 0

    def test_projected_over_limit_accounts_for_holds(self):
        """max_credits=5, spend=2.00, holds=2.80 -> headroom=0.20; 20 calls * 0.02 = 0.40."""
        run_test_id = uuid.uuid4()
        execution = _make_execution(run_test_id)
        cfg = _make_eval_config(run_test_id)
        calls = [_make_call() for _ in range(20)]
        run_job = SimpleNamespace(
            id=uuid.uuid4(), max_credits=Decimal("5.00"), limit_reached_at=None
        )

        with (
            _patch_queue_orm(execution, calls, run_job) as (bm, dm),
            patch(
                "simulate.services.harness_usage.is_cloud_billing_active",
                return_value=True,
            ),
            patch(
                "simulate.services.hosted_harness._current_run_spent_credits",
                return_value=2.00,
            ),
            patch(
                "simulate.services.harness_usage.pending_eval_hold_usd",
                return_value=Decimal("2.8000"),
            ) as hold_fn,
            pytest.raises(HostedHarnessErrorCls) as exc_info,
        ):
            HRE.queue_evals_for_finished_calls(execution, [cfg], keep_replaced=False)

        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "run_limit_reached"
        hold_fn.assert_called_once_with(run_job, include_asking_call=False)
        assert bm.call_count == 0
        assert dm.call_count == 0

    def test_native_run_projected_over_limit_refused(self):
        """Native run: max_credits=3, spend=2.70, holds=0.10 -> headroom=0.20; 20 calls = 0.40."""
        run_test_id = uuid.uuid4()
        execution = _make_execution(
            run_test_id,
            execution_metadata={"run_budget": {"max_credits": 3}},
        )
        cfg = _make_eval_config(run_test_id)
        calls = [_make_call() for _ in range(20)]

        with (
            _patch_queue_orm(execution, calls, None) as (bm, dm),
            patch(
                "simulate.services.harness_usage.is_cloud_billing_active",
                return_value=True,
            ),
            patch(
                "simulate.services.native_run_budget._native_spent_credits",
                return_value=2.70,
            ),
            patch(
                "simulate.services.harness_usage.native_pending_eval_hold_usd",
                return_value=Decimal("0.1000"),
            ) as hold_fn,
            pytest.raises(HostedHarnessErrorCls) as exc_info,
        ):
            HRE.queue_evals_for_finished_calls(execution, [cfg], keep_replaced=False)

        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "run_limit_reached"
        hold_fn.assert_called_once_with(execution, include_asking_call=False)
        assert bm.call_count == 0
        assert dm.call_count == 0

    def test_no_max_credits_allowed(self):
        run_test_id = uuid.uuid4()
        execution = _make_execution(run_test_id)
        cfg = _make_eval_config(run_test_id)
        calls = [_make_call() for _ in range(100)]
        run_job = SimpleNamespace(
            id=uuid.uuid4(), max_credits=None, limit_reached_at=None
        )

        with (
            _patch_queue_orm(execution, calls, run_job) as (bm, dm),
            patch(
                "simulate.services.harness_usage.is_cloud_billing_active",
                return_value=True,
            ),
        ):
            counts = HRE.queue_evals_for_finished_calls(
                execution, [cfg], keep_replaced=False
            )

        assert counts[str(cfg.id)]["queued"] == 100
        assert bm.call_count == 1
        assert dm.call_count == 1


@contextmanager
def _patch_regrade_orm(execution, eval_configs, completed_count, run_job):
    """Patch ORM managers, transactions, and helper lookups used by
    ``regrade_run_evals`` so tests run cleanly both standalone and under the
    full Django test suite."""
    call_ids = [uuid.uuid4() for _ in range(completed_count)]

    cfg_qs = MagicMock()
    cfg_qs.select_related.return_value = eval_configs

    ce_exists_qs = MagicMock()
    ce_exists_qs.exists.return_value = completed_count > 0

    ce_ids_qs = MagicMock()
    ce_ids_qs.values_list.return_value.iterator.return_value = iter(call_ids)

    ce_counts_qs = MagicMock()
    ce_counts_qs.values.return_value.annotate.return_value.values_list.return_value = (
        [(execution.id, completed_count)] if completed_count > 0 else []
    )

    ce_filter_side_effect = [ce_exists_qs, ce_ids_qs, ce_counts_qs]

    te_claim_qs = MagicMock()
    te_claim_qs.update.return_value = 1

    te_lock_qs = MagicMock()
    te_lock_qs.filter.return_value.only.return_value.order_by.return_value = [execution]

    job_qs = MagicMock()
    job_qs.order_by.return_value.first.return_value = run_job

    with ExitStack() as stack:
        stack.enter_context(
            patch.object(
                RR.transaction, "atomic", side_effect=lambda *a, **kw: nullcontext()
            )
        )
        stack.enter_context(
            patch.object(
                HRE.transaction, "atomic", side_effect=lambda *a, **kw: nullcontext()
            )
        )
        stack.enter_context(
            patch(
                "django.conf.settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL",
                "0.02",
                create=True,
            )
        )
        stack.enter_context(
            patch.object(
                RR, "regrade_mapping", side_effect=lambda _cfg: {"output": "response"}
            )
        )
        stack.enter_context(
            patch.object(RR, "require_recording_if_mapped", return_value=None)
        )
        stack.enter_context(patch.object(RR, "build_grading_snapshot", return_value={}))
        stack.enter_context(
            patch.object(
                RR, "merge_grading_snapshot", side_effect=lambda prev, *_a, **_kw: prev
            )
        )
        stack.enter_context(
            patch(
                "simulate.services.credit_cap_migration.job_dollar_cap",
                side_effect=_stub_job_dollar_cap,
            )
        )
        stack.enter_context(
            patch(
                "simulate.services.native_run_budget._execution_org_id_from_model",
                return_value="org-1",
            )
        )
        stack.enter_context(
            patch.object(RR.SimulateEvalConfig.objects, "filter", return_value=cfg_qs)
        )
        stack.enter_context(
            patch.object(
                RR.CallExecution.objects, "filter", side_effect=ce_filter_side_effect
            )
        )
        stack.enter_context(
            patch.object(RR.TestExecution.objects, "filter", return_value=te_claim_qs)
        )
        stack.enter_context(
            patch.object(
                RR.TestExecution.all_objects,
                "select_for_update",
                return_value=te_lock_qs,
            )
        )
        stack.enter_context(
            patch.object(RR.TestExecution.all_objects, "bulk_update", MagicMock())
        )
        pend_mock = stack.enter_context(
            patch.object(RR, "pend_evals", return_value=SimpleNamespace(calls=call_ids))
        )
        task_mock = stack.enter_context(
            patch.object(
                RR.run_new_evals_on_call_executions_task,
                "apply_async",
                return_value=SimpleNamespace(id="task-1"),
            )
        )
        stack.enter_context(
            patch(
                "simulate.models.HostedHarnessJob.no_workspace_objects.filter",
                return_value=job_qs,
            )
        )
        yield pend_mock, task_mock


class TestRegradeRunEvalsCreditHeadroom:
    """Tests for ``regrade_run_evals`` (``run_evaluations`` / ``run_new_evals`` path)."""

    def test_under_limit_allowed(self):
        run_test_id = uuid.uuid4()
        execution = _make_execution(run_test_id)
        cfg = _make_eval_config(run_test_id)
        run_job = SimpleNamespace(
            id=uuid.uuid4(), max_credits=Decimal("5.00"), limit_reached_at=None
        )

        with (
            _patch_regrade_orm(execution, [cfg], 10, run_job) as (pm, tm),
            patch(
                "simulate.services.harness_usage.is_cloud_billing_active",
                return_value=True,
            ),
            patch(
                "simulate.services.hosted_harness._current_run_spent_credits",
                return_value=1.00,
            ),
            patch(
                "simulate.services.harness_usage.pending_eval_hold_usd",
                return_value=Decimal("0.0000"),
            ),
        ):
            count = RR.regrade_run_evals(
                execution.run_test,
                [str(execution.id)],
                {str(execution.id): "COMPLETED"},
                [str(cfg.id)],
                harness_run=True,
            )

        assert count == 10
        assert pm.call_count == 1
        assert tm.call_count == 1

    def test_at_limit_refused(self):
        run_test_id = uuid.uuid4()
        execution = _make_execution(run_test_id)
        cfg = _make_eval_config(run_test_id)
        run_job = SimpleNamespace(
            id=uuid.uuid4(),
            max_credits=Decimal("5.00"),
            limit_reached_at=datetime(2026, 12, 19, 11, 0, 0, tzinfo=UTC),
        )

        with (
            _patch_regrade_orm(execution, [cfg], 5, run_job) as (pm, tm),
            patch(
                "simulate.services.harness_usage.is_cloud_billing_active",
                return_value=True,
            ),
            pytest.raises(HostedHarnessErrorCls) as exc_info,
        ):
            RR.regrade_run_evals(
                execution.run_test,
                [str(execution.id)],
                {str(execution.id): "COMPLETED"},
                [str(cfg.id)],
                harness_run=True,
            )

        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "run_limit_reached"
        assert pm.call_count == 0
        assert tm.call_count == 0

    def test_projected_over_limit_refused(self):
        """30 completed calls * $0.02 = 0.60 credits exceeds 0.40 remaining headroom."""
        run_test_id = uuid.uuid4()
        execution = _make_execution(run_test_id)
        cfg = _make_eval_config(run_test_id)
        run_job = SimpleNamespace(
            id=uuid.uuid4(), max_credits=Decimal("5.00"), limit_reached_at=None
        )

        with (
            _patch_regrade_orm(execution, [cfg], 30, run_job) as (pm, tm),
            patch(
                "simulate.services.harness_usage.is_cloud_billing_active",
                return_value=True,
            ),
            patch(
                "simulate.services.hosted_harness._current_run_spent_credits",
                return_value=4.60,
            ),
            patch(
                "simulate.services.harness_usage.pending_eval_hold_usd",
                return_value=Decimal("0.0000"),
            ),
            pytest.raises(HostedHarnessErrorCls) as exc_info,
        ):
            RR.regrade_run_evals(
                execution.run_test,
                [str(execution.id)],
                {str(execution.id): "COMPLETED"},
                [str(cfg.id)],
                harness_run=True,
            )

        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "run_limit_reached"
        assert pm.call_count == 0
        assert tm.call_count == 0

    def test_projected_over_limit_with_holds_and_tool_eval(self):
        """10 calls * (1 eval + 1 tool eval) = 20 units = 0.40 > (5.00 - 2.00 - 2.70 = 0.30)."""
        run_test_id = uuid.uuid4()
        execution = _make_execution(run_test_id)
        cfg = _make_eval_config(run_test_id)
        run_job = SimpleNamespace(
            id=uuid.uuid4(), max_credits=Decimal("5.00"), limit_reached_at=None
        )

        with (
            _patch_regrade_orm(execution, [cfg], 10, run_job) as (pm, tm),
            patch(
                "simulate.services.harness_usage.is_cloud_billing_active",
                return_value=True,
            ),
            patch(
                "simulate.services.hosted_harness._current_run_spent_credits",
                return_value=2.00,
            ),
            patch(
                "simulate.services.harness_usage.pending_eval_hold_usd",
                return_value=Decimal("2.7000"),
            ),
            pytest.raises(HostedHarnessErrorCls) as exc_info,
        ):
            RR.regrade_run_evals(
                execution.run_test,
                [str(execution.id)],
                {str(execution.id): "COMPLETED"},
                [str(cfg.id)],
                harness_run=True,
                enable_tool_evaluation=True,
            )

        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "run_limit_reached"
        assert pm.call_count == 0
        assert tm.call_count == 0

    def test_native_run_projected_over_limit_refused(self):
        """Native run: max_credits=2, spend=1.50, holds=0.20 -> headroom=0.30; 20 calls = 0.40."""
        run_test_id = uuid.uuid4()
        execution = _make_execution(
            run_test_id,
            execution_metadata={"run_budget": {"max_credits": 2}},
        )
        cfg = _make_eval_config(run_test_id)

        with (
            _patch_regrade_orm(execution, [cfg], 20, None) as (pm, tm),
            patch(
                "simulate.services.harness_usage.is_cloud_billing_active",
                return_value=True,
            ),
            patch(
                "simulate.services.native_run_budget._native_spent_credits",
                return_value=1.50,
            ),
            patch(
                "simulate.services.harness_usage.native_pending_eval_hold_usd",
                return_value=Decimal("0.2000"),
            ),
            pytest.raises(HostedHarnessErrorCls) as exc_info,
        ):
            RR.regrade_run_evals(
                execution.run_test,
                [str(execution.id)],
                {str(execution.id): "COMPLETED"},
                [str(cfg.id)],
                harness_run=False,
            )

        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "run_limit_reached"
        assert pm.call_count == 0
        assert tm.call_count == 0

    def test_no_max_credits_allowed(self):
        run_test_id = uuid.uuid4()
        execution = _make_execution(run_test_id)
        cfg = _make_eval_config(run_test_id)
        run_job = SimpleNamespace(
            id=uuid.uuid4(), max_credits=None, limit_reached_at=None
        )

        with (
            _patch_regrade_orm(execution, [cfg], 100, run_job) as (pm, tm),
            patch(
                "simulate.services.harness_usage.is_cloud_billing_active",
                return_value=True,
            ),
        ):
            count = RR.regrade_run_evals(
                execution.run_test,
                [str(execution.id)],
                {str(execution.id): "COMPLETED"},
                [str(cfg.id)],
                harness_run=True,
            )

        assert count == 100
        assert pm.call_count == 1
        assert tm.call_count == 1
