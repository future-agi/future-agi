"""Unit tests for frozen experiment results snapshots and regression diffs."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

from model_hub.services import experiment_frozen_results as frozen_service
from model_hub.services.experiment_frozen_results import (
    FROZEN_SNAPSHOTS_KEY,
    FrozenResultsError,
    check_experiment_tenant_scope,
    compute_snapshot_digest,
    diff_against_frozen_snapshot,
    freeze_experiment_results,
    get_frozen_snapshot,
    list_frozen_snapshots,
    verify_snapshot_integrity,
)


@dataclass
class _StubDataset:
    id: object = field(default_factory=uuid4)
    organization_id: object = field(default_factory=uuid4)
    workspace_id: object = field(default_factory=uuid4)
    deleted: bool = False


@dataclass
class _StubExperiment:
    id: object = field(default_factory=uuid4)
    dataset: _StubDataset = field(default_factory=_StubDataset)
    name: str = "Support QA v2"
    run_metadata: dict = field(default_factory=dict)
    deleted: bool = False
    saved_fields: list = field(default_factory=list)

    @property
    def pk(self):
        return self.id

    @property
    def dataset_id(self):
        return self.dataset.id

    def save(self, update_fields=None):
        self.saved_fields.append(list(update_fields) if update_fields else None)


@dataclass
class _StubRun:
    id: object = field(default_factory=uuid4)
    experiment: _StubExperiment | None = None
    dataset_version_id: object = field(default_factory=uuid4)
    metadata: dict = field(default_factory=dict)
    status: str = "completed"
    deleted: bool = False

    @property
    def experiment_id(self):
        return self.experiment.id if self.experiment else None


def _sample_rows():
    return [
        {
            "example_id": "ex-1",
            "status": "completed",
            "input": {"question": "What is the refund window?"},
            "output": "30 days from purchase.",
            "expected": "30 days",
            "scores": {
                "accuracy": {"value": 0.90, "passed": True, "status": "assessed"},
                "faithfulness": {"value": 0.85, "passed": True, "status": "assessed"},
            },
        },
        {
            "example_id": "ex-2",
            "status": "completed",
            "input": {"question": "How do I cancel?"},
            "output": "Open Account -> Cancel.",
            "expected": "Open Settings -> Cancel.",
            "scores": {
                "accuracy": {"value": 0.60, "passed": False, "status": "assessed"},
                "faithfulness": {"value": 0.80, "passed": True, "status": "assessed"},
            },
        },
        {
            "example_id": "ex-3",
            "status": "completed",
            "input": {"question": "Where is my invoice?"},
            "output": "Check receipts tab.",
            "expected": "Check receipts tab.",
            "scores": {
                "accuracy": {"value": 0.95, "passed": True, "status": "assessed"},
                "faithfulness": {"value": 0.90, "passed": True, "status": "assessed"},
            },
        },
    ]


def _sample_metrics():
    return {
        "accuracy": {
            "label": "Accuracy",
            "score": 0.816667,
            "pass_rate": 0.666667,
            "direction": "higher",
            "count": 3,
        },
        "faithfulness": {
            "label": "Faithfulness",
            "score": 0.85,
            "pass_rate": 1.0,
            "direction": "higher",
            "count": 3,
        },
    }


def _freeze_run(experiment, run, *, rows, metrics=None, **kwargs):
    """Freeze ``run`` as if its stored run items produced ``rows`` and ``metrics``.

    A run-bound snapshot always takes its rows from the stored run items, never
    from the caller, so the extraction is stubbed here instead of passing rows.
    """
    with patch.object(
        frozen_service,
        "extract_run_rows_and_metrics",
        return_value=(rows, metrics),
    ):
        return freeze_experiment_results(experiment, run, **kwargs)


def test_freeze_creates_immutable_sha256_snapshot_and_preserves_sibling_metadata():
    exp = _StubExperiment(run_metadata={"native_snapshot": {"id": "snap-1"}})
    run = _StubRun(experiment=exp)
    rows = _sample_rows()
    metrics = _sample_metrics()
    actor = SimpleNamespace(id="u-1", name="Maya Chen", email="maya@example.com")

    snapshot = _freeze_run(
        exp,
        run,
        label="Release candidate v1",
        rows=rows,
        metrics=metrics,
        actor=actor,
    )

    assert snapshot["frozen"] is True
    assert snapshot["label"] == "Release candidate v1"
    assert snapshot["experiment_id"] == str(exp.id)
    assert snapshot["run_id"] == str(run.id)
    assert snapshot["dataset_version_id"] == str(run.dataset_version_id)
    assert snapshot["created_by"] == "Maya Chen"
    assert snapshot["row_count"] == 3
    assert len(snapshot["digest_sha256"]) == 64
    assert snapshot["short_sha"] == snapshot["digest_sha256"][:12]
    assert verify_snapshot_integrity(snapshot) is True
    assert exp.run_metadata["native_snapshot"] == {"id": "snap-1"}
    assert len(exp.run_metadata[FROZEN_SNAPSHOTS_KEY]) == 1
    assert exp.saved_fields == [["run_metadata"]]


def test_a_full_snapshot_list_refuses_a_new_snapshot_and_keeps_every_baseline():
    exp = _StubExperiment()
    run = _StubRun(experiment=exp)
    for index in range(frozen_service.MAX_SNAPSHOTS_PER_EXPERIMENT):
        _freeze_run(exp, run, rows=_sample_rows(), label=f"baseline {index}")
    kept = [s["snapshot_id"] for s in exp.run_metadata[FROZEN_SNAPSHOTS_KEY]]

    with pytest.raises(FrozenResultsError) as refused:
        _freeze_run(exp, run, rows=_sample_rows(), label="one too many")

    assert refused.value.status_code == 409
    assert [s["snapshot_id"] for s in exp.run_metadata[FROZEN_SNAPSHOTS_KEY]] == kept
    assert exp.run_metadata[FROZEN_SNAPSHOTS_KEY][0]["label"] == "baseline 0"


def test_mutating_live_rows_metrics_or_returned_copy_never_alters_frozen_snapshot():
    exp = _StubExperiment()
    run = _StubRun(experiment=exp)
    live_rows = _sample_rows()
    live_metrics = _sample_metrics()

    created = _freeze_run(
        exp,
        run,
        label="Baseline v1",
        rows=live_rows,
        metrics=live_metrics,
        actor=SimpleNamespace(name="Asha Rao"),
    )
    original_digest = created["digest_sha256"]

    # Mutate live inputs after freezing
    live_rows[0]["scores"]["accuracy"]["value"] = 0.05
    live_rows[0]["output"] = "TAMPERED LIVE OUTPUT"
    live_rows.append({"example_id": "ex-new", "scores": {"accuracy": 1.0}})
    live_metrics["accuracy"]["score"] = 0.12

    # Mutate the dict returned by freeze_experiment_results
    created["rows"][0]["scores"]["accuracy"]["value"] = 0.0
    created["metrics"]["accuracy"]["score"] = 0.0
    assert verify_snapshot_integrity(created) is False

    # Re-reading from the experiment returns the exact untouched frozen snapshot
    stored = get_frozen_snapshot(exp, created["snapshot_id"])
    assert stored is not None
    assert stored["digest_sha256"] == original_digest
    assert verify_snapshot_integrity(stored) is True
    assert stored["row_count"] == 3
    assert stored["rows"][0]["scores"]["accuracy"]["value"] == 0.90
    assert stored["rows"][0]["output"] == "30 days from purchase."
    assert stored["metrics"]["accuracy"]["score"] == 0.816667

    listed = list_frozen_snapshots(exp)
    assert len(listed) == 1
    assert listed[0]["digest_sha256"] == original_digest


def test_diff_classifies_regressed_improved_within_noise_added_and_removed():
    exp = _StubExperiment()
    run = _StubRun(experiment=exp)
    snapshot = _freeze_run(
        exp,
        run,
        label="Golden freeze",
        rows=_sample_rows(),
        metrics=_sample_metrics(),
    )

    candidate_rows = [
        # ex-1: accuracy drops from 0.90 -> 0.50 (regressed!), faithfulness +0.005 (noise)
        {
            "example_id": "ex-1",
            "status": "completed",
            "scores": {
                "accuracy": {"value": 0.50, "passed": False, "status": "assessed"},
                "faithfulness": {"value": 0.855, "passed": True, "status": "assessed"},
            },
        },
        # ex-2: accuracy improves from 0.60 -> 0.95 (improved!), faithfulness unchanged
        {
            "example_id": "ex-2",
            "status": "completed",
            "scores": {
                "accuracy": {"value": 0.95, "passed": True, "status": "assessed"},
                "faithfulness": {"value": 0.80, "passed": True, "status": "assessed"},
            },
        },
        # ex-3 removed (absent from candidate)
        # ex-4 added (absent from snapshot)
        {
            "example_id": "ex-4",
            "status": "completed",
            "scores": {
                "accuracy": {"value": 0.88, "passed": True, "status": "assessed"},
                "faithfulness": {"value": 0.92, "passed": True, "status": "assessed"},
            },
        },
    ]
    candidate_metrics = {
        "accuracy": {
            "label": "Accuracy",
            "score": 0.776667,
            "direction": "higher",
            "count": 3,
        },
        "faithfulness": {
            "label": "Faithfulness",
            "score": 0.858333,
            "direction": "higher",
            "count": 3,
        },
    }

    diff = diff_against_frozen_snapshot(
        snapshot,
        candidate_rows,
        candidate_metrics,
        noise_threshold=0.01,
    )

    assert diff["snapshot_id"] == snapshot["snapshot_id"]
    assert diff["snapshot_digest"] == snapshot["digest_sha256"]
    assert diff["frozen"] is True

    summary = diff["summary"]
    assert summary["regressed_count"] == 1
    assert summary["improved_count"] == 1
    assert summary["unchanged_count"] == 0
    assert summary["added_count"] == 1
    assert summary["removed_count"] == 1
    assert summary["total_rows"] == 4

    by_metric = {m["metric_key"]: m for m in diff["metric_deltas"]}
    assert by_metric["accuracy"]["status"] == "regressed"
    assert by_metric["accuracy"]["delta"] == pytest.approx(-0.04, abs=1e-5)
    assert by_metric["faithfulness"]["status"] == "within_noise"
    assert by_metric["faithfulness"]["delta"] == pytest.approx(0.008333, abs=1e-5)

    by_row = {r["example_id"]: r for r in diff["row_diffs"]}
    assert by_row["ex-1"]["regression_status"] == "regressed"
    assert by_row["ex-1"]["score_deltas"]["accuracy"] == pytest.approx(-0.40, abs=1e-5)
    assert by_row["ex-2"]["regression_status"] == "improved"
    assert by_row["ex-2"]["score_deltas"]["accuracy"] == pytest.approx(0.35, abs=1e-5)
    assert by_row["ex-3"]["regression_status"] == "removed"
    assert by_row["ex-4"]["regression_status"] == "added"


def test_diff_marks_within_noise_rows_unchanged_and_supports_lower_is_better_metrics():
    exp = _StubExperiment()
    run = _StubRun(experiment=exp)
    rows = [
        {
            "example_id": "ex-1",
            "scores": {
                "accuracy": {"value": 0.80, "passed": True, "status": "assessed"},
                "hallucination_rate": {
                    "value": 0.10,
                    "passed": True,
                    "status": "assessed",
                },
            },
        },
        {
            "example_id": "ex-2",
            "scores": {
                "accuracy": {"value": 0.80, "passed": True, "status": "assessed"},
                "hallucination_rate": {
                    "value": 0.25,
                    "passed": False,
                    "status": "assessed",
                },
            },
        },
    ]
    metrics = {
        "accuracy": {"label": "Accuracy", "score": 0.80, "direction": "higher"},
        "hallucination_rate": {
            "label": "Hallucination rate",
            "score": 0.175,
            "direction": "lower",
        },
    }
    snap = _freeze_run(exp, run, label="Noise test", rows=rows, metrics=metrics)

    # ex-1 moves within noise threshold (0.005 <= 0.01); ex-2 lowers hallucination rate (0.25 -> 0.05 = improved!)
    cand_rows = [
        {
            "example_id": "ex-1",
            "scores": {
                "accuracy": {"value": 0.805, "passed": True, "status": "assessed"},
                "hallucination_rate": {
                    "value": 0.104,
                    "passed": True,
                    "status": "assessed",
                },
            },
        },
        {
            "example_id": "ex-2",
            "scores": {
                "accuracy": {"value": 0.80, "passed": True, "status": "assessed"},
                "hallucination_rate": {
                    "value": 0.05,
                    "passed": True,
                    "status": "assessed",
                },
            },
        },
    ]
    diff = diff_against_frozen_snapshot(snap, cand_rows, noise_threshold=0.01)

    by_row = {r["example_id"]: r for r in diff["row_diffs"]}
    assert by_row["ex-1"]["regression_status"] == "unchanged"
    assert by_row["ex-2"]["regression_status"] == "improved"
    assert diff["summary"]["unchanged_count"] == 1
    assert diff["summary"]["improved_count"] == 1
    assert diff["summary"]["regressed_count"] == 0

    by_metric = {m["metric_key"]: m for m in diff["metric_deltas"]}
    assert by_metric["accuracy"]["status"] == "within_noise"
    assert by_metric["hallucination_rate"]["status"] == "improved"


def test_a_move_of_an_evaluator_without_a_direction_is_only_a_change():
    def rows(tone):
        return [
            {"example_id": "ex-1", "scores": {"tone": {"value": tone}}},
            {"example_id": "ex-2", "scores": {"tone": {"value": 0.5}}},
        ]

    metrics = {"tone": {"label": "Tone", "score": 0.4, "direction": None}}
    exp = _StubExperiment()
    snap = _freeze_run(exp, _StubRun(experiment=exp), rows=rows(0.3), metrics=metrics)
    assert snap["metrics"]["tone"]["direction"] is None
    assert verify_snapshot_integrity(snap)

    diff = diff_against_frozen_snapshot(snap, rows(0.9))
    assert [r["regression_status"] for r in diff["row_diffs"]] == [
        "changed",
        "unchanged",
    ]
    [tone] = diff["metric_deltas"]
    assert (tone["label"], tone["direction"], tone["status"]) == (
        "Tone",
        None,
        "changed",
    )
    summary = diff["summary"]
    assert summary["changed_count"] == summary["unchanged_count"] == 1
    assert summary["improved_count"] == summary["regressed_count"] == 0


def test_a_row_without_a_score_on_both_sides_has_no_delta():
    def rows(scores):
        return [{"example_id": "ex-1", "scores": scores}]

    scored = rows({"tone": {"value": 0.9, "passed": True, "status": "assessed"}})
    failed = rows({"tone": {"value": None, "passed": None, "status": "error"}})
    metrics = {"tone": {"label": "Tone", "score": 0.9, "direction": "higher"}}
    exp = _StubExperiment()
    snap = _freeze_run(exp, _StubRun(experiment=exp), rows=scored, metrics=metrics)

    for after in (failed, rows({})):
        [row] = diff_against_frozen_snapshot(snap, after)["row_diffs"]
        assert row["score_deltas"] == {"tone": None}
        assert row["delta"] is None
    # Scored on both sides and not moved.
    [row] = diff_against_frozen_snapshot(snap, scored)["row_diffs"]
    assert row["delta"] == 0.0


def test_digest_is_deterministic_across_key_order():
    payload_a = {"b": 2, "a": [{"y": 1, "x": 2}]}
    payload_b = {"a": [{"x": 2, "y": 1}], "b": 2}
    assert compute_snapshot_digest(payload_a) == compute_snapshot_digest(payload_b)


def test_tenant_and_workspace_scope_refuses_cross_tenant_and_cross_workspace_access():
    org_a, org_b = uuid4(), uuid4()
    ws_a, ws_b = uuid4(), uuid4()
    exp = _StubExperiment(
        dataset=_StubDataset(organization_id=org_a, workspace_id=ws_a)
    )

    # Matching org and workspace succeeds
    assert (
        check_experiment_tenant_scope(exp, organization_id=org_a, workspace_id=ws_a)
        is True
    )

    # Cross-org refused with 404
    with pytest.raises(FrozenResultsError) as exc_org:
        check_experiment_tenant_scope(exp, organization_id=org_b, workspace_id=ws_a)
    assert exc_org.value.status_code == 404

    # Cross-workspace refused with 404
    with pytest.raises(FrozenResultsError) as exc_ws:
        check_experiment_tenant_scope(exp, organization_id=org_a, workspace_id=ws_b)
    assert exc_ws.value.status_code == 404

    # Missing tenant context refused with 404
    with pytest.raises(FrozenResultsError) as exc_none:
        check_experiment_tenant_scope(exp, organization_id=None, workspace_id=ws_a)
    assert exc_none.value.status_code == 404

    # Soft-deleted experiment refused with 404
    deleted_exp = _StubExperiment(
        dataset=_StubDataset(organization_id=org_a, workspace_id=ws_a),
        deleted=True,
    )
    with pytest.raises(FrozenResultsError) as exc_del:
        check_experiment_tenant_scope(
            deleted_exp, organization_id=org_a, workspace_id=ws_a
        )
    assert exc_del.value.status_code == 404


def test_rejects_snapshot_tampering_and_negative_noise_threshold():
    exp = _StubExperiment()
    run = _StubRun(experiment=exp)
    snap = _freeze_run(exp, run, label="v1", rows=_sample_rows())
    tampered = deepcopy(snap)
    tampered["rows"][0]["scores"]["accuracy"]["value"] = 0.01

    assert verify_snapshot_integrity(tampered) is False
    with pytest.raises(FrozenResultsError):
        diff_against_frozen_snapshot(snap, _sample_rows(), noise_threshold=-0.5)


def test_views_enforce_tenant_scope_write_permissions_and_compare_diff(monkeypatch):
    from contextlib import nullcontext

    from django.http import Http404
    from rest_framework.exceptions import PermissionDenied

    from model_hub.views import experiment_frozen_results as view_mod

    org_a = SimpleNamespace(id=uuid4())
    org_b = SimpleNamespace(id=uuid4())
    ws_a = SimpleNamespace(id=uuid4(), is_default=False)
    ws_b = SimpleNamespace(id=uuid4(), is_default=False)

    exp = _StubExperiment(
        dataset=_StubDataset(organization_id=org_a.id, workspace_id=ws_a.id)
    )
    run_base = _StubRun(experiment=exp)
    run_cand = _StubRun(experiment=exp)

    editor_user = SimpleNamespace(
        id=uuid4(),
        name="Maya Chen",
        is_authenticated=True,
        can_write_to_workspace=lambda ws: ws.id == ws_a.id,
    )
    viewer_user = SimpleNamespace(
        id=uuid4(),
        name="Read Only",
        is_authenticated=True,
        can_write_to_workspace=lambda ws: False,
    )

    class _FakeQuerySet:
        def __init__(self, target):
            self._target = target

        def select_related(self, *args, **kwargs):
            return self

        def select_for_update(self, *args, **kwargs):
            return self

        def filter(self, *args, **kwargs):
            return self

        def first(self):
            return self._target

        def get(self, pk=None):
            if str(pk) == str(self._target.id):
                return self._target
            raise Http404("Experiment not found")

    monkeypatch.setattr(view_mod, "scoped_dataset_queryset", lambda req: [exp.dataset])
    monkeypatch.setattr(
        view_mod.ExperimentsTable,
        "no_workspace_objects",
        _FakeQuerySet(exp),
        raising=False,
    )
    monkeypatch.setattr(view_mod.transaction, "atomic", lambda: nullcontext())
    monkeypatch.setattr(
        view_mod,
        "_resolve_run",
        lambda e, rid: (
            run_base
            if str(rid) == str(run_base.id)
            else (
                run_cand
                if str(rid) == str(run_cand.id)
                else (_ for _ in ()).throw(Http404())
            )
        ),
    )

    cand_rows = [
        {
            "example_id": "ex-1",
            "status": "completed",
            "scores": {
                "accuracy": {"value": 0.40, "passed": False, "status": "assessed"},
                "faithfulness": {"value": 0.85, "passed": True, "status": "assessed"},
            },
        },
        {
            "example_id": "ex-2",
            "status": "completed",
            "scores": {
                "accuracy": {"value": 0.90, "passed": True, "status": "assessed"},
                "faithfulness": {"value": 0.80, "passed": True, "status": "assessed"},
            },
        },
        {
            "example_id": "ex-3",
            "status": "completed",
            "scores": {
                "accuracy": {"value": 0.95, "passed": True, "status": "assessed"},
                "faithfulness": {"value": 0.90, "passed": True, "status": "assessed"},
            },
        },
    ]
    monkeypatch.setattr(
        view_mod,
        "extract_run_rows_and_metrics",
        lambda run: (
            (cand_rows, None)
            if run.id == run_cand.id
            else (_sample_rows(), _sample_metrics())
        ),
    )

    # Freezing a run reads its stored items, so stub that extraction too.
    monkeypatch.setattr(
        frozen_service,
        "extract_run_rows_and_metrics",
        lambda run: (_sample_rows(), _sample_metrics()),
    )

    list_view = view_mod.ExperimentFrozenResultsListView()
    detail_view = view_mod.ExperimentFrozenResultsDetailView()

    # Cross-tenant GET refused with 404
    req_foreign_org = SimpleNamespace(
        method="GET",
        organization=org_b,
        workspace=ws_a,
        user=editor_user,
        query_params={},
        data={},
    )
    with pytest.raises(Http404):
        list_view.get(req_foreign_org, exp.id)

    # Cross-workspace GET refused with 404
    req_foreign_ws = SimpleNamespace(
        method="GET",
        organization=org_a,
        workspace=ws_b,
        user=editor_user,
        query_params={},
        data={},
    )
    with pytest.raises(Http404):
        list_view.get(req_foreign_ws, exp.id)

    # Read-only viewer POST refused with 403
    req_viewer_post = SimpleNamespace(
        method="POST",
        organization=org_a,
        workspace=ws_a,
        user=viewer_user,
        query_params={},
        data={"run_id": str(run_base.id), "label": "Denied freeze"},
    )
    with pytest.raises(PermissionDenied):
        list_view.post(req_viewer_post, exp.id)

    # Authorized editor POST creates immutable snapshot
    req_post = SimpleNamespace(
        method="POST",
        organization=org_a,
        workspace=ws_a,
        user=editor_user,
        query_params={},
        data={"run_id": str(run_base.id), "label": "Frozen baseline"},
    )
    post_res = list_view.post(req_post, exp.id)
    assert post_res.status_code == 201
    snap_id = post_res.data["result"]["snapshot_id"]
    assert post_res.data["result"]["frozen"] is True

    # GET list returns the frozen snapshot
    req_list = SimpleNamespace(
        method="GET",
        organization=org_a,
        workspace=ws_a,
        user=viewer_user,
        query_params={},
        data={},
    )
    list_res = list_view.get(req_list, exp.id)
    assert list_res.status_code == 200
    assert len(list_res.data["result"]["snapshots"]) == 1
    assert list_res.data["result"]["snapshots"][0]["snapshot_id"] == snap_id

    # GET detail with ?compare_run_id returns snapshot + regression diff
    req_diff = SimpleNamespace(
        method="GET",
        organization=org_a,
        workspace=ws_a,
        user=viewer_user,
        query_params={"compare_run_id": str(run_cand.id)},
        data={},
    )
    diff_res = detail_view.get(req_diff, exp.id, snap_id)
    assert diff_res.status_code == 200
    payload = diff_res.data["result"]
    assert payload["snapshot"]["snapshot_id"] == snap_id
    assert payload["compare_run_id"] == str(run_cand.id)
    assert payload["diff"]["summary"]["regressed_count"] == 1
    assert payload["diff"]["summary"]["improved_count"] == 1
    assert payload["diff"]["summary"]["unchanged_count"] == 1

    # Missing snapshot id returns 404
    miss_res = detail_view.get(req_list, exp.id, "frz_missing")
    assert miss_res.status_code == 404


def test_urls_mount_frozen_results_routes():
    from pathlib import Path

    from django.urls import path

    from model_hub.views.experiment_frozen_results import (
        ExperimentFrozenResultsDetailView,
        ExperimentFrozenResultsListView,
    )

    urls_src = (Path(__file__).resolve().parents[1] / "urls.py").read_text(
        encoding="utf-8"
    )
    assert '"experiments/v2/<uuid:experiment_id>/frozen-results/"' in urls_src
    assert (
        '"experiments/v2/<uuid:experiment_id>/frozen-results/<str:snapshot_id>/"'
        in urls_src
    )
    assert "ExperimentFrozenResultsListView.as_view()" in urls_src
    assert "ExperimentFrozenResultsDetailView.as_view()" in urls_src

    exp_id = uuid4()
    list_pattern = path(
        "experiments/v2/<uuid:experiment_id>/frozen-results/",
        ExperimentFrozenResultsListView.as_view(),
        name="experiment-frozen-results-list",
    )
    detail_pattern = path(
        "experiments/v2/<uuid:experiment_id>/frozen-results/<str:snapshot_id>/",
        ExperimentFrozenResultsDetailView.as_view(),
        name="experiment-frozen-results-detail",
    )
    list_match = list_pattern.resolve(f"experiments/v2/{exp_id}/frozen-results/")
    assert list_match is not None
    assert list_match.kwargs["experiment_id"] == exp_id

    detail_match = detail_pattern.resolve(
        f"experiments/v2/{exp_id}/frozen-results/frz_0123456789abcdef/"
    )
    assert detail_match is not None
    assert detail_match.kwargs["experiment_id"] == exp_id
    assert detail_match.kwargs["snapshot_id"] == "frz_0123456789abcdef"
