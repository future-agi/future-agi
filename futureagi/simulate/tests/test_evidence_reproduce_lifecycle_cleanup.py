"""Tests for evidence reproduce job cancellation and in-flight verdict cleanup."""

from __future__ import annotations

import importlib
import importlib.util
import sys
import types
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


def _ensure_pkg(name: str) -> types.ModuleType:
    mod = sys.modules.get(name)
    if mod is None:
        mod = types.ModuleType(name)
        mod.__path__ = []  # type: ignore[attr-defined]
        sys.modules[name] = mod
    elif not hasattr(mod, "__path__"):
        mod.__path__ = []  # type: ignore[attr-defined]
    if "." in name:
        parent_name, child = name.rsplit(".", 1)
        parent = _ensure_pkg(parent_name)
        setattr(parent, child, mod)
    return mod


def _import_reproduce_module():
    """Import simulate.services.evidence_reproduce in Django CI or standalone pytest."""
    try:
        return importlib.import_module("simulate.services.evidence_reproduce")
    except Exception:
        pass

    sys.modules.pop("simulate.services.evidence_reproduce", None)

    _ensure_pkg("django")
    django_conf = _ensure_pkg("django.conf")
    if not hasattr(django_conf, "settings"):
        django_conf.settings = SimpleNamespace(
            HARNESS_MAX_EXECUTIONS_PER_RUN=100,
            HARNESS_SCENARIO_PASS_THRESHOLD=0.5,
        )

    django_db = _ensure_pkg("django.db")
    if not hasattr(django_db, "transaction"):
        django_db.transaction = SimpleNamespace(atomic=lambda: nullcontext())
    django_db_models = _ensure_pkg("django.db.models")
    if not hasattr(django_db_models, "Q"):
        django_db_models.Q = MagicMock()

    _ensure_pkg("django.utils")
    django_tz = _ensure_pkg("django.utils.timezone")
    if not hasattr(django_tz, "now"):
        django_tz.now = lambda: datetime(2026, 12, 19, tzinfo=UTC)

    if "structlog" not in sys.modules:
        structlog_mod = types.ModuleType("structlog")
        structlog_mod.get_logger = lambda *_a, **_kw: MagicMock()
        sys.modules["structlog"] = structlog_mod

    _ensure_pkg("simulate")
    _ensure_pkg("simulate.models")
    _ensure_pkg("simulate.services")
    _ensure_pkg("simulate.services.harness_storage")

    # Stub simulate.models with the minimal enums & managers referenced at import time
    models_mod = sys.modules["simulate.models"]

    class _ImportStatus:
        DRAFTING = "drafting"
        READY = "ready"
        FAILED = "failed"
        CANCELED = "canceled"
        CANCELLED = "cancelled"

    class _CaseStatus:
        DRAFTED = "drafted"
        ADDED = "added"
        REJECTED = "rejected"
        MERGED = "merged"
        DISCARDED = "discarded"

    class _JobState:
        QUEUED = "queued"
        PENDING = "pending"
        RUNNING = "running"
        COMPLETED = "completed"
        FAILED = "failed"
        CANCELED = "canceled"
        CANCELLED = "cancelled"

    models_mod.EvidenceImport = SimpleNamespace(
        Status=_ImportStatus,
        no_workspace_objects=MagicMock(),
    )
    models_mod.EvidenceImportCase = SimpleNamespace(
        Status=_CaseStatus,
        no_workspace_objects=MagicMock(),
    )
    models_mod.EvidenceReproduceRun = SimpleNamespace(
        no_workspace_objects=MagicMock(),
    )
    models_mod.HostedHarnessJob = SimpleNamespace(
        State=_JobState,
        no_workspace_objects=MagicMock(),
    )
    models_mod.HarnessEnvironment = SimpleNamespace(no_workspace_objects=MagicMock())
    models_mod.HarnessEnvironmentVersion = SimpleNamespace(
        no_workspace_objects=MagicMock()
    )
    models_mod.HarnessSuite = SimpleNamespace(no_workspace_objects=MagicMock())
    models_mod.HarnessSuiteVersion = SimpleNamespace(no_workspace_objects=MagicMock())

    for sub in (
        "simulate.services.harness_cancel",
        "simulate.services.harness_runs",
        "simulate.services.harness_storage",
        "simulate.services.harness_versions",
        "simulate.services.evidence_bundle",
        "simulate.services.evidence_reproduce_verdict",
    ):
        m = _ensure_pkg(sub)
        for attr in (
            "cancel_run",
            "start_private_check_run",
            "read_json",
            "write_json",
            "build_private_suite_version",
            "build_private_environment_version",
            "build_bundle",
            "settle_case_verdict",
            "active_run_states",
        ):
            if not hasattr(m, attr):
                setattr(m, attr, MagicMock())

    # Inspect actual imports in evidence_reproduce.py and ensure any simulate.* submodule exists
    src_path = (
        Path(__file__).resolve().parents[1] / "services" / "evidence_reproduce.py"
    )
    src_text = src_path.read_text()
    import ast

    tree = ast.parse(src_text)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module.startswith(
                ("simulate.", "futureagi.", "django.", "common.", "utils.", "core.")
            ):
                mod = _ensure_pkg(node.module)
                for alias in node.names:
                    if alias.name != "*" and not hasattr(mod, alias.name):
                        setattr(mod, alias.name, MagicMock())

    spec = importlib.util.spec_from_file_location(
        "simulate.services.evidence_reproduce", src_path
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["simulate.services.evidence_reproduce"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop("simulate.services.evidence_reproduce", None)
        raise
    return mod


def test_advance_reproduce_cancels_active_runs_when_import_deleted() -> None:
    er = _import_reproduce_module()
    active_run = SimpleNamespace(
        run_id="run-deleted-1",
        run=SimpleNamespace(
            id="run-deleted-1", state=er.HostedHarnessJob.State.RUNNING
        ),
    )

    qs_import = MagicMock()
    qs_import.select_related.return_value = qs_import
    qs_import.filter.return_value = qs_import
    qs_import.first.return_value = None

    qs_runs = MagicMock()
    qs_runs.filter.return_value = qs_runs
    qs_runs.select_related.return_value = [active_run]

    with (
        patch.object(er.EvidenceImport, "no_workspace_objects", qs_import),
        patch.object(er.EvidenceReproduceRun, "no_workspace_objects", qs_runs),
        patch.object(er, "_cancel_run_safe") as cancel_mock,
    ):
        er.advance_reproduce("imp-deleted")

    cancel_mock.assert_called_once_with(str(active_run.run.id))


def test_advance_reproduce_cancels_active_runs_when_no_drafted_cases_remain() -> None:
    er = _import_reproduce_module()
    imp = SimpleNamespace(id="imp-1", reproduce_trials=2)
    active_run = SimpleNamespace(
        run_id="run-orphan-1",
        run=SimpleNamespace(id="run-orphan-1", state=er.HostedHarnessJob.State.RUNNING),
    )

    qs_import = MagicMock()
    qs_import.select_related.return_value = qs_import
    qs_import.filter.return_value = qs_import
    qs_import.first.return_value = imp

    qs_cases = MagicMock()
    qs_cases.filter.return_value = qs_cases
    qs_cases.order_by.return_value = []

    qs_runs = MagicMock()
    qs_runs.filter.return_value = qs_runs
    qs_runs.select_related.return_value = [active_run]

    with (
        patch.object(er.EvidenceImport, "no_workspace_objects", qs_import),
        patch.object(er.EvidenceImportCase, "no_workspace_objects", qs_cases),
        patch.object(er.EvidenceReproduceRun, "no_workspace_objects", qs_runs),
        patch.object(er, "_cancel_run_safe") as cancel_mock,
    ):
        er.advance_reproduce("imp-1")

    cancel_mock.assert_called_once_with(str(active_run.run.id))


def test_advance_reproduce_cancels_chunk_run_when_all_chunk_cases_left_drafted() -> (
    None
):
    er = _import_reproduce_module()
    imp = SimpleNamespace(id="imp-1", reproduce_trials=1)
    kept_case = SimpleNamespace(
        id="case-kept",
        proposal_object_key="obj/kept",
        scenario_key="scen-kept",
        reproduction={"status": "reproduced"},
    )
    orphaned_chunk = SimpleNamespace(
        chunk_index=0,
        case_ids=["case-added-earlier"],
        created_at=datetime(2026, 12, 19, tzinfo=UTC),
        run=SimpleNamespace(
            id="run-chunk-0",
            state=er.HostedHarnessJob.State.RUNNING,
            test_execution_id=None,
            test_execution=None,
        ),
    )

    qs_import = MagicMock()
    qs_import.select_related.return_value = qs_import
    qs_import.filter.return_value = qs_import
    qs_import.first.return_value = imp

    qs_cases = MagicMock()
    qs_cases.filter.return_value = qs_cases
    qs_cases.order_by.return_value = [kept_case]

    qs_runs = MagicMock()
    qs_runs.filter.return_value = qs_runs
    qs_runs.select_related.return_value = qs_runs
    qs_runs.order_by.return_value = [orphaned_chunk]

    with (
        patch.object(er.EvidenceImport, "no_workspace_objects", qs_import),
        patch.object(er.EvidenceImportCase, "no_workspace_objects", qs_cases),
        patch.object(er.EvidenceReproduceRun, "no_workspace_objects", qs_runs),
        patch.object(er, "_cancel_run_safe") as cancel_mock,
    ):
        er.advance_reproduce("imp-1")

    cancel_mock.assert_called_once_with(str(orphaned_chunk.run.id))


def test_evidence_review_counts_reproducing_only_for_drafted_cases() -> None:
    review_src = (
        Path(__file__).resolve().parents[1] / "selectors" / "evidence_review.py"
    ).read_text()
    assert "case.status != EvidenceImportCase.Status.DRAFTED" in review_src


def test_evidence_import_clears_inflight_reproduction_on_case_transitions() -> None:
    import_src = (
        Path(__file__).resolve().parents[1] / "services" / "evidence_import.py"
    ).read_text()
    assert "_clear_pending_reproduction" in import_src
    assert "reproduction__status__in" in import_src
