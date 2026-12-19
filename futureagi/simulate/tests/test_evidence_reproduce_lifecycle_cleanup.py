"""Tests for evidence reproduce job cancellation and in-flight verdict cleanup."""

from __future__ import annotations

import ast
import importlib
import importlib.util
import sys
import types
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


def _has_real_django() -> bool:
    existing = sys.modules.get("django")
    if existing is not None:
        return getattr(existing, "__spec__", None) is not None
    return importlib.util.find_spec("django") is not None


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


def _stub_common_standalone_deps() -> None:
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
    models_mod = _ensure_pkg("simulate.models")

    class _ImportStatus:
        DRAFTING = "drafting"
        READY = "ready"
        FAILED = "failed"
        CANCELED = "canceled"

    class _SourceKind:
        OBSERVE = "observe"
        SESSION = "session"
        CALL = "call"
        TRACE = "trace"
        DATASET = "dataset"
        TRANSCRIPT = "transcript"
        ERROR_FEED = "error_feed"
        FAILING_CASE = "failing_case"

    class _CaseStatus:
        PENDING = "pending"
        QUEUED = "queued"
        DRAFTED = "drafted"
        BLOCKED = "blocked"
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

    if not hasattr(models_mod, "EvidenceImport"):
        models_mod.EvidenceImport = SimpleNamespace(
            Status=_ImportStatus,
            SourceKind=_SourceKind,
            StopReason=SimpleNamespace(USER="user", USAGE_LIMIT="usage_limit"),
            Goal=SimpleNamespace(REPRODUCE="reproduce", PREVENT="prevent"),
            StartingData=SimpleNamespace(SYNTHETIC="synthetic", REAL="real"),
            no_workspace_objects=MagicMock(),
            objects=MagicMock(),
        )
    pii_mod = _ensure_pkg("tracer.utils.pii_scrubber")
    if not hasattr(pii_mod, "REDACTION_TOKENS"):
        pii_mod.REDACTION_TOKENS = ("<PERSON>",)
    if not hasattr(models_mod, "EvidenceImportCase"):
        models_mod.EvidenceImportCase = SimpleNamespace(
            Status=_CaseStatus,
            no_workspace_objects=MagicMock(),
            objects=MagicMock(),
        )
    if not hasattr(models_mod, "EvidenceReproduceRun"):
        models_mod.EvidenceReproduceRun = SimpleNamespace(
            no_workspace_objects=MagicMock(),
        )
    if not hasattr(models_mod, "HostedHarnessJob"):
        models_mod.HostedHarnessJob = SimpleNamespace(
            State=_JobState,
            no_workspace_objects=MagicMock(),
        )
    if not hasattr(models_mod, "AgentFixIssueJob"):
        models_mod.AgentFixIssueJob = SimpleNamespace(
            no_workspace_objects=MagicMock(),
        )


def _load_standalone_module(mod_name: str, src_path: Path):
    if _has_real_django():
        return importlib.import_module(mod_name)

    existing = sys.modules.get(mod_name)
    if existing is not None and getattr(existing, "__file__", None) == str(src_path):
        return existing

    _stub_common_standalone_deps()

    tree = ast.parse(src_path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module.startswith(
                (
                    "simulate.",
                    "futureagi.",
                    "django.",
                    "model_hub.",
                    "tracer.",
                    "common.",
                    "utils.",
                    "core.",
                )
            ):
                mod = _ensure_pkg(node.module)
                for alias in node.names:
                    if alias.name != "*" and not hasattr(mod, alias.name):
                        setattr(mod, alias.name, MagicMock())

    ev_imp_sel = sys.modules.get("simulate.selectors.evidence_import")
    if ev_imp_sel is not None and not isinstance(
        getattr(ev_imp_sel, "DRAFT_BATCH", None), int
    ):
        ev_imp_sel.DRAFT_BATCH = 20

    spec = importlib.util.spec_from_file_location(mod_name, src_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(mod_name, None)
        raise
    return mod


def _import_reproduce_module():
    return _load_standalone_module(
        "simulate.services.evidence_reproduce",
        Path(__file__).resolve().parents[1] / "services" / "evidence_reproduce.py",
    )


def _import_review_module():
    return _load_standalone_module(
        "simulate.selectors.evidence_review",
        Path(__file__).resolve().parents[1] / "selectors" / "evidence_review.py",
    )


def _import_evidence_import_module():
    return _load_standalone_module(
        "simulate.services.evidence_import",
        Path(__file__).resolve().parents[1] / "services" / "evidence_import.py",
    )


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

    import_model = SimpleNamespace(no_workspace_objects=qs_import)
    run_model = SimpleNamespace(no_workspace_objects=qs_runs)

    with (
        patch.object(er, "EvidenceImport", import_model),
        patch.object(er, "EvidenceReproduceRun", run_model),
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

    import_model = SimpleNamespace(no_workspace_objects=qs_import)
    case_model = SimpleNamespace(
        Status=er.EvidenceImportCase.Status, no_workspace_objects=qs_cases
    )
    run_model = SimpleNamespace(no_workspace_objects=qs_runs)

    with (
        patch.object(er, "EvidenceImport", import_model),
        patch.object(er, "EvidenceImportCase", case_model),
        patch.object(er, "EvidenceReproduceRun", run_model),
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

    import_model = SimpleNamespace(no_workspace_objects=qs_import)
    case_model = SimpleNamespace(
        Status=er.EvidenceImportCase.Status, no_workspace_objects=qs_cases
    )
    run_model = SimpleNamespace(no_workspace_objects=qs_runs)

    with (
        patch.object(er, "EvidenceImport", import_model),
        patch.object(er, "EvidenceImportCase", case_model),
        patch.object(er, "EvidenceReproduceRun", run_model),
        patch.object(er, "_cancel_run_safe") as cancel_mock,
    ):
        er.advance_reproduce("imp-1")

    cancel_mock.assert_called_once_with(str(orphaned_chunk.run.id))


def test_evidence_review_counts_reproducing_only_for_drafted_cases() -> None:
    rev = _import_review_module()
    case_status = rev.EvidenceImportCase.Status
    now = datetime(2026, 12, 19, tzinfo=UTC)

    def _make_case(cid: str, status: str, repro: dict | None) -> SimpleNamespace:
        return SimpleNamespace(
            id=cid,
            status=status,
            reproduction=repro,
            source_id=f"src-{cid}",
            source_ref=f"ref-{cid}",
            source_unit="session",
            source_issue_id=None,
            source_run_id=None,
            source_scenario_key=f"scen-{cid}",
            reason_code="",
            reason="",
            scenario_name=f"Scenario {cid}",
            shows="",
            variant=0,
            variant_of_id=None,
            merged_into_id=None,
        )

    imp = SimpleNamespace(
        id="imp-rev-1",
        source_kind="observe",
        project_id="proj-1",
        dataset_id=None,
        agent_version_id=None,
        organization_id="org-1",
        workspace_id="ws-1",
        created_at=now,
        drafting_job_id=None,
        drafting_batches_done=1,
        drafting_stopped_at=None,
        drafting_stopped_reason="",
        reproduce_trials=3,
        goal="goal",
        starting_data={},
        suite="default",
        tags=[],
        environment=SimpleNamespace(id="env-1", agent_version_id=None),
    )

    non_drafted_cases = [
        _make_case("c1", case_status.ADDED, {"status": "running"}),
        _make_case("c2", case_status.REJECTED, {"status": "pending"}),
        _make_case("c3", case_status.ADDED, {"status": "reproduced"}),
    ]

    qs_cases = MagicMock()
    qs_cases.filter.return_value = qs_cases
    qs_cases.defer.return_value = qs_cases
    qs_cases.order_by.return_value = non_drafted_cases

    qs_job = MagicMock()
    qs_job.filter.return_value = qs_job
    qs_job.select_related.return_value = qs_job
    qs_job.order_by.return_value = qs_job
    qs_job.first.return_value = None

    case_model = SimpleNamespace(Status=case_status, no_workspace_objects=qs_cases)
    job_model = SimpleNamespace(no_workspace_objects=qs_job)

    with (
        patch.object(rev, "EvidenceImportCase", case_model),
        patch.object(rev, "AgentFixIssueJob", job_model),
        patch.object(
            rev, "readable_import_cases", side_effect=lambda _i, c, *_a, **_kw: c
        ),
        patch.object(rev, "_source_issue_map", return_value={}),
        patch.object(rev, "in_flight_case_ids", return_value=set()),
        patch.object(rev, "_names", return_value={}),
        patch.object(rev, "_source_name", return_value="Observe"),
        patch.object(rev, "is_production", return_value=True),
        patch.object(rev, "is_simulated", return_value=False),
        patch.object(rev, "STOPPED_MESSAGES", {}),
        patch("simulate.selectors.agent_fix_issue.launch_defaults", return_value={}),
    ):
        result_settled = rev.import_review(imp, epoch_blocker=None)

    assert result_settled["reproducing"] is False
    assert result_settled["reproduce_progress"] == {
        "total": 1,
        "done": 1,
        "reproduced": 1,
        "not_reproduced": 0,
        "inconclusive": 0,
        "failed": 0,
    }

    qs_cases.order_by.return_value = [
        *non_drafted_cases,
        _make_case("c4", case_status.DRAFTED, {"status": "running"}),
    ]
    with (
        patch.object(rev, "EvidenceImportCase", case_model),
        patch.object(rev, "AgentFixIssueJob", job_model),
        patch.object(
            rev, "readable_import_cases", side_effect=lambda _i, c, *_a, **_kw: c
        ),
        patch.object(rev, "_source_issue_map", return_value={}),
        patch.object(rev, "in_flight_case_ids", return_value=set()),
        patch.object(rev, "_names", return_value={}),
        patch.object(rev, "_source_name", return_value="Observe"),
        patch.object(rev, "is_production", return_value=True),
        patch.object(rev, "is_simulated", return_value=False),
        patch.object(rev, "STOPPED_MESSAGES", {}),
        patch("simulate.selectors.agent_fix_issue.launch_defaults", return_value={}),
    ):
        result_active = rev.import_review(imp, epoch_blocker=None)

    assert result_active["reproducing"] is True
    assert result_active["reproduce_progress"]["total"] == 2
    assert result_active["reproduce_progress"]["done"] == 1


def test_evidence_import_clears_inflight_reproduction_on_case_transitions() -> None:
    ei = _import_evidence_import_module()
    now = datetime(2026, 12, 19, tzinfo=UTC)

    qs_objects = MagicMock()
    qs_filtered = MagicMock()
    qs_objects.filter.return_value = qs_filtered
    case_model = SimpleNamespace(
        Status=ei.EvidenceImportCase.Status, objects=qs_objects
    )

    with patch.object(ei, "EvidenceImportCase", case_model):
        ei._clear_pending_reproduction([], now)
        qs_objects.filter.assert_not_called()

        ei._clear_pending_reproduction(["c1", "c2"], now)
        qs_objects.filter.assert_called_once_with(
            id__in=["c1", "c2"],
            reproduction__status__in=("pending", "running"),
        )
        qs_filtered.update.assert_called_once_with(reproduction=None, updated_at=now)

    imp = SimpleNamespace(id="imp-1", environment_id="env-1")
    locked_cases = [SimpleNamespace(id="keep-1"), SimpleNamespace(id="drop-2")]
    qs_merge = MagicMock()
    qs_merge.filter.return_value = qs_merge
    case_model_merge = SimpleNamespace(
        Status=ei.EvidenceImportCase.Status, objects=qs_merge
    )

    with (
        patch.object(ei, "EvidenceImportCase", case_model_merge),
        patch.object(ei.transaction, "atomic", return_value=nullcontext()),
        patch.object(ei, "lock_import_environment", MagicMock()),
        patch.object(ei, "_locked_cases", return_value=locked_cases),
        patch.object(ei.timezone, "now", return_value=now),
        patch.object(ei, "_clear_pending_reproduction") as clear_mock,
    ):
        ei.merge_cases(imp, ["keep-1", "drop-2"], keep="keep-1")

    clear_mock.assert_called_once_with(["drop-2"], now)
