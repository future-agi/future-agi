"""W10-EXPERIMENTS-DATASETS-L01: catalog groups match immutable reader plans."""

import pytest

from model_hub.models.dataset_versions import DatasetVersion
from model_hub.serializers.results_runs import CanonicalRunSerializer
from model_hub.services import results_catalog
from model_hub.services.experiment_run_writes import _RUN_KEY, RunWriteError
from model_hub.tests.test_results_launch_reads import read, result, run_for, seed

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


def test_catalog_separates_subset_retry_without_losing_original_runs(
    auth_client, organization, workspace, user
):
    dataset, version, examples = seed(organization, workspace, user, count=2)
    original = run_for(version, examples, ordinal=1)
    compatible = run_for(version, list(reversed(examples)), ordinal=2)
    retry = run_for(version, examples[:1], ordinal=3)
    other_subset = run_for(version, examples[1:], ordinal=4)

    # Reordered identities remain a valid plan, not unavailable provenance.
    original_plan = original.metadata[_RUN_KEY]["plan"]
    compatible_plan = compatible.metadata[_RUN_KEY]["plan"]
    assert compatible_plan["identities"] == list(reversed(original_plan["identities"]))
    assert compatible_plan["plan_hash"] == original_plan["plan_hash"]

    rows = result(read(auth_client, dataset, "dataset-results-runs"))["results"]
    groups = {row["run_id"]: row["comparison_group"] for row in rows}
    assert set(groups) == {
        str(run.id) for run in (original, compatible, retry, other_subset)
    }
    assert groups[str(original.id)] == groups[str(compatible.id)]
    assert len({groups[str(run.id)] for run in (original, retry, other_subset)}) == 3
    assert all(groups.values())
    serialized = CanonicalRunSerializer(rows, many=True).data
    assert {row["run_id"]: row["comparison_group"] for row in serialized} == groups

    # Group selection, not relaxing the reader, makes both histories readable.
    mixed = read(
        auth_client, dataset, runs=f"{original.id},{retry.id}", baseline="none"
    )
    assert mixed.status_code == 409
    result(read(auth_client, dataset, runs=str(retry.id), baseline="none"))
    result(
        read(
            auth_client, dataset, runs=f"{original.id},{compatible.id}", baseline="none"
        )
    )


def test_comparison_groups_include_version_trials_and_complete_evaluator_bindings(
    organization, workspace, user
):
    from uuid import uuid4

    from model_hub.services.experiment_run_creation import create_experiment_run
    from model_hub.services.experiment_run_writes import _planned
    from model_hub.tests.eval_version_rewrite import allow_content_rewrites
    from model_hub.tests.test_dataset_row_runs import metric

    dataset, version, examples = seed(organization, workspace, user, count=2)
    original = run_for(version, examples)
    more_trials = run_for(version, examples, ordinal=2, trials=2)
    other_version = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    version_run = run_for(other_version, examples, ordinal=3)

    def group(run):
        return results_catalog.project_run(run, counts={}, progress={})[
            "comparison_group"
        ]

    original_group = group(original)
    assert len({original_group, group(more_trials), group(version_run)}) == 3
    binding = metric(dataset, user)

    def admitted(threshold):
        # Saved EvalTemplateVersions are immutable (c86e3cf95eec); this setup
        # changes only the threshold on the SAME version, so the test still
        # proves the binding hashes pass_threshold, not just the version id.
        binding.version.pass_threshold = threshold
        with allow_content_rewrites():
            binding.version.save(update_fields=["pass_threshold"])
        return create_experiment_run(
            run_id=uuid4(),
            dataset_version=version,
            created_by=user,
            task_kind="external",
            expected_items=list(_planned(original)),
            evaluator_metrics=[binding.metric],
        )

    first_run = admitted(0.5)
    first_binding_group = group(first_run)
    assert first_binding_group != original_group
    assert group(admitted(0.9)) != first_binding_group
    assert group(first_run) == first_binding_group


def test_unavailable_plan_does_not_claim_a_compatible_group(
    organization, workspace, user, monkeypatch
):
    _, version, examples = seed(organization, workspace, user, count=2)
    run = run_for(version, examples)

    def unavailable(_run):
        raise RunWriteError("Immutable plan unavailable")

    monkeypatch.setattr(results_catalog, "_planned", unavailable)
    row = results_catalog.project_run(run, counts={}, progress={})
    assert row["comparison_group"] is None
    assert row["availability"]["provenance"]


def test_sdk_explicit_uploads_with_identical_content_share_group_and_compare_cleanly(
    auth_client, organization, workspace, user
):
    from uuid import uuid4

    from django.urls import reverse

    from model_hub.models.experiments import ExperimentRunItem
    from model_hub.services.dataset_version_service import (
        DatasetVersionItemInput,
        create_dataset_version,
    )
    from model_hub.services.experiment_run_creation import create_experiment_run
    from model_hub.tests.test_dataset_row_runs import metric

    dataset, _, _ = seed(organization, workspace, user, count=0)
    items = [
        DatasetVersionItemInput(
            external_id="sdk-row-1", input={"q": "alpha"}, expected={"a": "1"}
        ),
        DatasetVersionItemInput(
            external_id="sdk-row-2", input={"q": "beta"}, expected={"a": "2"}
        ),
    ]
    v1 = create_dataset_version(dataset=dataset, created_by=user, items=items)
    v2 = create_dataset_version(dataset=dataset, created_by=user, items=items)
    assert v1.id != v2.id
    assert v1.content_hash and v1.content_hash == v2.content_hash

    v3_changed = create_dataset_version(
        dataset=dataset,
        created_by=user,
        items=[
            items[0],
            DatasetVersionItemInput(
                external_id="sdk-row-2", input={"q": "beta-edited"}, expected={"a": "2"}
            ),
        ],
    )
    assert v3_changed.content_hash != v1.content_hash

    binding = metric(dataset, user)
    v1_ids = sorted(str(eid) for eid in v1.items.values_list("example_id", flat=True))
    v2_ids = sorted(str(eid) for eid in v2.items.values_list("example_id", flat=True))
    v3_ids = sorted(
        str(eid) for eid in v3_changed.items.values_list("example_id", flat=True)
    )
    assert v1_ids == v2_ids == v3_ids

    def _create_scored_run(version, ids, scores):
        run = create_experiment_run(
            run_id=uuid4(),
            dataset_version=version,
            created_by=user,
            task_kind="external",
            expected_items=[(eid, 1) for eid in ids],
            evaluator_metrics=[binding.metric],
        )
        ev_id = str(binding.version.id)
        m_id = str(binding.metric.id)
        for eid, score in zip(ids, scores, strict=True):
            ExperimentRunItem.no_workspace_objects.create(
                run=run,
                example_id=eid,
                trial_number=1,
                status="completed",
                output={"text": f"out-{score}"},
                score_refs=[
                    {
                        "metric_id": m_id,
                        "evaluator_version_id": ev_id,
                        "status": "assessed",
                        "value": score,
                    }
                ],
                latency_ms=100,
                cost=0.01,
            )
        return run

    run_v1 = _create_scored_run(v1, v1_ids, [0.4, 0.6])
    run_v2 = _create_scored_run(v2, v2_ids, [0.8, 0.9])
    run_v3 = _create_scored_run(v3_changed, v3_ids, [0.9, 0.9])

    # 1. Catalog assigns identical comparison_group to v1 & v2 runs, distinct for edited v3.
    rows = result(read(auth_client, dataset, "dataset-results-runs"))["results"]
    groups = {row["run_id"]: row["comparison_group"] for row in rows}
    assert groups[str(run_v1.id)] == groups[str(run_v2.id)]
    assert groups[str(run_v3.id)] != groups[str(run_v1.id)]

    # 2. Results compare/matrix read succeeds across v1 & v2, still refuses edited v3 (409).
    ok_results = read(
        auth_client, dataset, runs=f"{run_v1.id},{run_v2.id}", baseline=str(run_v1.id)
    )
    assert ok_results.status_code == 200, ok_results.content
    bad_results = read(
        auth_client, dataset, runs=f"{run_v1.id},{run_v3.id}", baseline=str(run_v1.id)
    )
    assert bad_results.status_code == 409, bad_results.content

    # 3. Persisted /experiment-runs/compare/ succeeds across v1 & v2, refuses edited v3 (400).
    compare_url = reverse("experiment-run-compare")
    ok_cmp = auth_client.post(
        compare_url,
        {
            "baseline_run_id": str(run_v1.id),
            "candidate_run_id": str(run_v2.id),
            "metric_id": str(binding.metric.id),
        },
        format="json",
    )
    assert ok_cmp.status_code == 200, ok_cmp.content
    assert ok_cmp.json()["result"]["comparison"]["comparable_count"] == 2

    bad_cmp = auth_client.post(
        compare_url,
        {
            "baseline_run_id": str(run_v1.id),
            "candidate_run_id": str(run_v3.id),
            "metric_id": str(binding.metric.id),
        },
        format="json",
    )
    assert bad_cmp.status_code == 400, bad_cmp.content

    # 4. Results Analysis (Summary & verdicts) accepts content-identical v1/v2,
    # while edited v3 stays refused (409) and incompatible in build_analysis.
    from model_hub.services.results_analysis import build_analysis

    ok_analysis = read(
        auth_client,
        dataset,
        "dataset-results-analysis",
        runs=f"{run_v1.id},{run_v2.id}",
        baseline=str(run_v1.id),
    )
    assert ok_analysis.status_code == 200, ok_analysis.content
    analysis_payload = result(ok_analysis)
    metric_entry = next(
        m for m in analysis_payload["metrics"] if m["key"] == str(binding.metric.id)
    )
    vs_base = next(
        c for c in metric_entry["vs_baseline"] if c["run_id"] == str(run_v2.id)
    )
    assert vs_base["availability"]["state"] == "available"
    assert vs_base["delta"] == pytest.approx(0.35)

    bad_analysis = read(
        auth_client,
        dataset,
        "dataset-results-analysis",
        runs=f"{run_v1.id},{run_v3.id}",
        baseline=str(run_v1.id),
    )
    assert bad_analysis.status_code == 409, bad_analysis.content

    v1_v3_direct = build_analysis(
        dataset,
        [run_v1, run_v3],
        {"example_ids": v1_ids, "examples_total": len(v1_ids), "complete": True},
        {"baseline": str(run_v1.id)},
    )
    bad_metric_entry = next(
        m for m in v1_v3_direct["metrics"] if m["key"] == str(binding.metric.id)
    )
    bad_vs_base = next(
        c for c in bad_metric_entry["vs_baseline"] if c["run_id"] == str(run_v3.id)
    )
    assert bad_vs_base["availability"]["state"] == "incompatible"
    assert bad_vs_base["delta"] is None
