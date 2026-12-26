"""PG16 integration tests for GET/PUT /model-hub/experiments/v2/<id>/ results projection."""

from __future__ import annotations

import json
import uuid
from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_membership import Level, OrganizationMembership
from accounts.models.user import OrganizationRoles, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.choices import CellStatus, SourceChoices, StatusType
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.models.experiments import (
    ExperimentDatasetTable,
    ExperimentPromptConfig,
    ExperimentRun,
    ExperimentsTable,
)
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.services.dataset_snapshot import create_dataset_snapshot
from model_hub.services.native_run_binding import bind_native_run
from model_hub.services.results_catalog import ResultsReadError
from model_hub.services.run_metadata_public import RUN_WRITE_METADATA_KEY
from tfc.middleware.workspace_context import workspace_context


def _make_dataset_and_version(organization, workspace, user, *, name_prefix="proj"):
    dataset = Dataset.no_workspace_objects.create(
        name=f"{name_prefix}-ds-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        user=user,
    )
    col = Column.no_workspace_objects.create(
        dataset=dataset,
        name="prompt_input",
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    row = Row.no_workspace_objects.create(dataset=dataset, order=0)
    Cell.no_workspace_objects.create(
        dataset=dataset, row=row, column=col, value="hello world"
    )
    version = DatasetVersion.no_workspace_objects.create(
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        content_hash=f"hash-{uuid.uuid4().hex[:12]}",
        created_by=user,
    )
    return dataset, version


def _make_native_run(
    dataset,
    experiment,
    snapshot,
    user,
    *,
    name: str,
    recorded: bool = True,
    run_status: str = ExperimentRun.Status.COMPLETED,
):
    with workspace_context(
        dataset.workspace, organization=dataset.organization, user=user
    ):
        tpl = PromptTemplate.no_workspace_objects.create(
            name=f"tpl-{uuid.uuid4().hex[:8]}",
            organization=dataset.organization,
            workspace=dataset.workspace,
        )
        ver = PromptVersion.no_workspace_objects.create(
            original_template=tpl,
            template_version="v1",
            prompt_config_snapshot={
                "messages": [
                    {"role": "user", "content": [{"type": "text", "text": "Hello"}]}
                ],
                "configuration": {},
            },
            variable_names={},
        )
        variant = ExperimentDatasetTable.no_workspace_objects.create(
            name=name,
            experiment=experiment,
        )
        ExperimentPromptConfig.no_workspace_objects.create(
            experiment_dataset=variant,
            prompt_version=ver,
            prompt_template=tpl,
            name=name,
            model="gpt-4o-mini",
            model_params={"temperature": 0.2},
        )
        output_column = Column.no_workspace_objects.create(
            dataset=snapshot,
            name=f"out-{uuid.uuid4().hex[:8]}",
            data_type="text",
            source=SourceChoices.EXPERIMENT.value,
            source_id=str(variant.id),
        )
        variant.columns.add(output_column)
        run = bind_native_run(
            dataset=dataset,
            experiment=experiment,
            variant=variant,
            output_column=output_column,
            created_by=user,
            execution_id=uuid.uuid4(),
            effective_settings={"trials": 1, "concurrency": 1},
        )
        metadata = dict(run.metadata or {})
        metadata["name"] = name
        envelope = dict(metadata.get(RUN_WRITE_METADATA_KEY) or {})
        envelope["recording"] = {"recorded": recorded}
        metadata[RUN_WRITE_METADATA_KEY] = envelope
        ExperimentRun.no_workspace_objects.filter(pk=run.id).update(
            status=run_status,
            metadata=metadata,
        )
        run.refresh_from_db()
        return run


def _make_experiment_with_snapshot(dataset, user, *, name_prefix="exp"):
    with workspace_context(
        dataset.workspace, organization=dataset.organization, user=user
    ):
        experiment = ExperimentsTable.no_workspace_objects.create(
            name=f"{name_prefix}-{uuid.uuid4().hex[:6]}",
            dataset=dataset,
            user=user,
            status=StatusType.COMPLETED.value,
        )
        snapshot, _cols, _rows = create_dataset_snapshot(
            dataset, experiment, native_identity=True
        )
        return experiment, snapshot


@pytest.mark.django_db
class TestExperimentV2DetailResultsProjection:
    """GET /model-hub/experiments/v2/<id>/ returns inline canonical runs projection."""

    def test_get_returns_inline_runs_projection_and_excludes_sibling_experiment(
        self, auth_client, organization, workspace, user
    ):
        dataset, _version = _make_dataset_and_version(organization, workspace, user)
        experiment, snap_main = _make_experiment_with_snapshot(
            dataset, user, name_prefix="exp-main"
        )
        sibling, snap_sibling = _make_experiment_with_snapshot(
            dataset, user, name_prefix="exp-sibling"
        )

        run_1 = _make_native_run(
            dataset, experiment, snap_main, user, name="Run One", recorded=True
        )
        run_2 = _make_native_run(
            dataset,
            experiment,
            snap_main,
            user,
            name="Run Two Unrecorded",
            recorded=False,
        )
        # Sibling experiment run on same dataset must never leak into this experiment detail.
        _make_native_run(
            dataset, sibling, snap_sibling, user, name="Sibling Run", recorded=True
        )

        resp = auth_client.get(f"/model-hub/experiments/v2/{experiment.id}/")
        assert resp.status_code == status.HTTP_200_OK, resp.content
        result = resp.json()["result"]

        assert result["id"] == str(experiment.id)
        assert result["dataset_id"] == str(dataset.id)
        assert result["runs_total"] == 2
        assert result["runs_has_more"] is False
        assert result["runs_next"] is None
        assert result["runs_availability"] == {
            "available": True,
            "status": 200,
            "reason": None,
        }
        assert [r["run_id"] for r in result["runs"]] == [str(run_2.id), str(run_1.id)]
        assert result["runs"][0]["recorded"] is False
        assert result["runs"][1]["recorded"] is True
        assert all(r["experiment_id"] == str(experiment.id) for r in result["runs"])
        assert "config" in result["runs"][0]

    def test_results_that_only_the_cells_hold_open_in_the_original_results_view(
        self, auth_client, organization, workspace, user
    ):
        from model_hub.services.experiment_submit import mark_results_in_cells

        dataset, _version = _make_dataset_and_version(organization, workspace, user)
        experiment, snapshot = _make_experiment_with_snapshot(dataset, user)
        _make_native_run(dataset, experiment, snapshot, user, name="Recorded")
        url = f"/model-hub/experiments/v2/{experiment.id}/"
        assert auth_client.get(url).json()["result"]["opens_in_full_results"] is True

        template = EvalTemplate.no_workspace_objects.create(
            name=f"built-in-{uuid.uuid4().hex[:8]}", owner="system"
        )
        metric = UserEvalMetric.no_workspace_objects.create(
            name=template.name,
            template=template,
            dataset=snapshot,
            source_id=str(experiment.id),
            user=user,
            organization=organization,
            workspace=workspace,
        )
        experiment.user_eval_template_ids.add(metric)

        # Added, not run: the recorded runs are still all there is to show.
        assert auth_client.get(url).json()["result"]["opens_in_full_results"] is True

        # Work that no recorded run holds is only in the original tables.
        mark_results_in_cells(experiment.pk)
        result = auth_client.get(url).json()["result"]
        assert result["opens_in_full_results"] is False
        # The older runs stay readable: the page alone decides to leave them out.
        assert result["runs_total"] == 1

    def test_get_supports_bounded_pagination_and_rejects_invalid_query_params(
        self, auth_client, organization, workspace, user
    ):
        dataset, _version = _make_dataset_and_version(organization, workspace, user)
        experiment, snapshot = _make_experiment_with_snapshot(
            dataset, user, name_prefix="exp-paged"
        )
        r1 = _make_native_run(dataset, experiment, snapshot, user, name="R1")
        r2 = _make_native_run(dataset, experiment, snapshot, user, name="R2")
        r3 = _make_native_run(dataset, experiment, snapshot, user, name="R3")

        page1 = auth_client.get(
            f"/model-hub/experiments/v2/{experiment.id}/",
            {"limit": 2, "offset": 0},
        )
        assert page1.status_code == status.HTTP_200_OK, page1.content
        d1 = page1.json()["result"]
        assert d1["runs_total"] == 3
        assert d1["runs_has_more"] is True
        assert d1["runs_next"] == 2
        assert [r["run_id"] for r in d1["runs"]] == [str(r3.id), str(r2.id)]

        page2 = auth_client.get(
            f"/model-hub/experiments/v2/{experiment.id}/",
            {"limit": 2, "offset": 2},
        )
        assert page2.status_code == status.HTTP_200_OK, page2.content
        d2 = page2.json()["result"]
        assert d2["runs_total"] == 3
        assert d2["runs_has_more"] is False
        assert d2["runs_next"] is None
        assert [r["run_id"] for r in d2["runs"]] == [str(r1.id)]

        for bad_params in (
            {"limit": 0},
            {"limit": 501},
            {"offset": -1},
            {"offset": 1000001},
            {"unknown_param": "1"},
        ):
            bad_resp = auth_client.get(
                f"/model-hub/experiments/v2/{experiment.id}/", bad_params
            )
            assert bad_resp.status_code == status.HTTP_400_BAD_REQUEST, (
                bad_params,
                bad_resp.content,
            )

    def test_preexisting_experiment_without_canonical_runs_returns_empty_catalog(
        self, auth_client, organization, workspace, user
    ):
        dataset, _version = _make_dataset_and_version(organization, workspace, user)
        legacy_snapshot = Dataset.no_workspace_objects.create(
            name=f"snap-{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            user=user,
        )
        legacy_exp = ExperimentsTable.no_workspace_objects.create(
            name=f"legacy-exp-{uuid.uuid4().hex[:6]}",
            dataset=dataset,
            snapshot_dataset=legacy_snapshot,
            user=user,
            status=StatusType.COMPLETED.value,
        )
        other_exp, other_snap = _make_experiment_with_snapshot(
            dataset, user, name_prefix="v2-exp"
        )
        _make_native_run(dataset, other_exp, other_snap, user, name="Other Exp Run")

        resp = auth_client.get(f"/model-hub/experiments/v2/{legacy_exp.id}/")
        assert resp.status_code == status.HTTP_200_OK, resp.content
        result = resp.json()["result"]

        assert result["id"] == str(legacy_exp.id)
        assert result["dataset_id"] == str(dataset.id)
        assert result["snapshot_dataset_id"] == str(legacy_snapshot.id)
        assert result["runs"] == []
        assert result["runs_total"] == 0
        assert result["runs_has_more"] is False
        assert result["runs_next"] is None
        assert result["runs_availability"] == {
            "available": True,
            "status": 200,
            "reason": None,
        }

    def test_cross_workspace_cross_org_and_deleted_dataset_return_404(
        self, auth_client, organization, workspace, user
    ):
        other_workspace = Workspace.objects.create(
            name=f"Other WS {uuid.uuid4().hex[:6]}",
            organization=organization,
            is_default=False,
            created_by=user,
        )
        WorkspaceMembership.objects.create(
            user=user,
            workspace=other_workspace,
            role="admin",
            is_active=True,
        )
        # Cross-workspace experiment (same org, different non-default workspace)
        other_ws_ds, _ = _make_dataset_and_version(
            organization, other_workspace, user, name_prefix="other-ws"
        )
        other_ws_exp, other_ws_snap = _make_experiment_with_snapshot(
            other_ws_ds, user, name_prefix="other-ws-exp"
        )
        _make_native_run(
            other_ws_ds, other_ws_exp, other_ws_snap, user, name="Other WS"
        )

        ws_resp = auth_client.get(f"/model-hub/experiments/v2/{other_ws_exp.id}/")
        assert ws_resp.status_code == status.HTTP_404_NOT_FOUND

        # Cross-org experiment
        other_org = Organization.objects.create(
            name=f"Other Org {uuid.uuid4().hex[:6]}",
        )
        other_user = User.objects.create_user(
            email=f"other-{uuid.uuid4().hex[:6]}@example.com",
            password="test-password-123!",
            organization=other_org,
            role=OrganizationRoles.ADMIN,
            is_active=True,
        )
        OrganizationMembership.objects.create(
            user=other_user,
            organization=other_org,
            role=OrganizationRoles.ADMIN,
            level=Level.ADMIN,
            is_active=True,
        )
        foreign_ws = Workspace.objects.create(
            name="Foreign WS",
            organization=other_org,
            is_default=True,
            created_by=other_user,
        )
        WorkspaceMembership.objects.create(
            user=other_user,
            workspace=foreign_ws,
            role="admin",
            is_active=True,
        )
        foreign_ds, _ = _make_dataset_and_version(
            other_org, foreign_ws, other_user, name_prefix="foreign"
        )
        foreign_exp, foreign_snap = _make_experiment_with_snapshot(
            foreign_ds, other_user, name_prefix="foreign-exp"
        )
        _make_native_run(
            foreign_ds, foreign_exp, foreign_snap, other_user, name="Foreign"
        )

        org_resp = auth_client.get(f"/model-hub/experiments/v2/{foreign_exp.id}/")
        assert org_resp.status_code == status.HTTP_404_NOT_FOUND

        # Deleted dataset in caller's own workspace -> 404
        deleted_ds, _ = _make_dataset_and_version(
            organization, workspace, user, name_prefix="deleted"
        )
        deleted_ds_exp = ExperimentsTable.no_workspace_objects.create(
            name=f"deleted-ds-exp-{uuid.uuid4().hex[:6]}",
            dataset=deleted_ds,
            user=user,
            status=StatusType.COMPLETED.value,
        )
        Dataset.no_workspace_objects.filter(pk=deleted_ds.id).update(deleted=True)

        del_resp = auth_client.get(f"/model-hub/experiments/v2/{deleted_ds_exp.id}/")
        assert del_resp.status_code == status.HTTP_404_NOT_FOUND

    def test_get_propagates_results_read_error_and_put_degrades_cleanly(
        self, auth_client, organization, workspace, user
    ):
        dataset, _version = _make_dataset_and_version(organization, workspace, user)
        col = Column.no_workspace_objects.create(
            dataset=dataset,
            name="input",
            data_type="text",
            source=SourceChoices.OTHERS.value,
        )
        experiment = ExperimentsTable.no_workspace_objects.create(
            name=f"exp-err-{uuid.uuid4().hex[:6]}",
            dataset=dataset,
            column=col,
            user=user,
            status=StatusType.COMPLETED.value,
        )

        with patch(
            "model_hub.services.results_catalog.experiment_runs_detail",
            side_effect=ResultsReadError("Catalog temporarily unavailable", 503),
        ):
            get_resp = auth_client.get(f"/model-hub/experiments/v2/{experiment.id}/")
            assert get_resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
            assert "Catalog temporarily unavailable" in str(get_resp.json())

            put_resp = auth_client.put(
                f"/model-hub/experiments/v2/{experiment.id}/",
                {"column_id": None},
                format="json",
            )
            assert put_resp.status_code == status.HTTP_200_OK, put_resp.content
            put_result = put_resp.json()["result"]
            assert put_result["column_id"] is None
            assert put_result["runs"] is None
            assert put_result["runs_total"] is None
            assert put_result["runs_has_more"] is None
            assert put_result["runs_next"] is None
            assert put_result["runs_availability"] == {
                "available": False,
                "status": 503,
                "reason": "Catalog temporarily unavailable",
            }

    def test_wizard_created_v2_experiment_empty_catalog_serves_classic_v2_stats(
        self, auth_client, organization, workspace, user
    ):
        dataset, _version = _make_dataset_and_version(
            organization, workspace, user, name_prefix="wizard"
        )
        base_col = Column.no_workspace_objects.create(
            dataset=dataset,
            name="baseline_output",
            data_type="text",
            source=SourceChoices.OTHERS.value,
        )
        source_row = Row.no_workspace_objects.filter(dataset=dataset).first()
        assert source_row is not None
        Cell.no_workspace_objects.create(
            dataset=dataset,
            row=source_row,
            column=base_col,
            value="baseline answer",
            value_infos=json.dumps(
                {
                    "metadata": {
                        "usage": {
                            "prompt_tokens": 10,
                            "completion_tokens": 5,
                            "total_tokens": 15,
                        },
                        "response_time": 0.4,
                    }
                }
            ),
            status=CellStatus.PASS.value,
        )

        with workspace_context(workspace, organization=organization, user=user):
            tpl = PromptTemplate.no_workspace_objects.create(
                name=f"wizard-tpl-{uuid.uuid4().hex[:6]}",
                organization=organization,
                workspace=workspace,
            )
            ver = PromptVersion.no_workspace_objects.create(
                original_template=tpl,
                template_version="v1",
                is_draft=False,
                prompt_config_snapshot={
                    "messages": [
                        {
                            "role": "user",
                            "content": [{"type": "text", "text": "Summarize"}],
                        }
                    ],
                    "configuration": {},
                },
                variable_names={},
            )
            eval_template = EvalTemplate.objects.create(
                name=f"Accuracy-{uuid.uuid4().hex[:6]}",
                organization=organization,
                workspace=workspace,
                criteria="Evaluate: {{output}}",
                model="gpt-4",
                config={"output": "score", "eval_type_id": "Contains"},
            )

        payload = {
            "name": f"Wizard Summary Exp {uuid.uuid4().hex[:6]}",
            "dataset_id": str(dataset.id),
            "column_id": str(base_col.id),
            "experiment_type": "llm",
            "prompt_config": [
                {
                    "name": "Prompt A",
                    "prompt_id": str(tpl.id),
                    "prompt_version": str(ver.id),
                    "model": "gpt-4o-mini",
                    "model_params": {"temperature": 0.2},
                    "configuration": {},
                }
            ],
            "user_eval_metrics": [
                {
                    "name": "Accuracy",
                    "template_id": str(eval_template.id),
                    "config": {"mapping": {}},
                }
            ],
        }

        # As over more rows than a snapshot of recorded runs holds.
        with (
            patch(
                "model_hub.services.experiment_run_scope.fits_native_snapshot",
                return_value=False,
            ),
            patch(
                "tfc.temporal.experiments.start_experiment_v2_workflow",
                return_value="wf-wizard-1",
            ),
        ):
            create_resp = auth_client.post(
                "/model-hub/experiments/v2/",
                payload,
                format="json",
            )
        assert create_resp.status_code == status.HTTP_200_OK, create_resp.content
        created = create_resp.json()["result"]
        exp_id = created["id"]

        # Detail read returns snapshot_dataset_id + empty canonical run catalog
        detail_resp = auth_client.get(f"/model-hub/experiments/v2/{exp_id}/")
        assert detail_resp.status_code == status.HTTP_200_OK, detail_resp.content
        detail = detail_resp.json()["result"]
        assert detail["snapshot_dataset_id"] is not None
        assert detail["runs"] == []
        assert detail["runs_total"] == 0
        assert detail["runs_has_more"] is False
        assert detail["runs_next"] is None
        assert detail["runs_availability"] == {
            "available": True,
            "status": 200,
            "reason": None,
        }

        # Populate completed prompt output + eval score cells on the snapshot
        experiment = ExperimentsTable.no_workspace_objects.select_related(
            "snapshot_dataset", "column"
        ).get(id=exp_id)
        snapshot = experiment.snapshot_dataset
        assert snapshot is not None
        snap_row = Row.no_workspace_objects.filter(dataset=snapshot).first()
        assert snap_row is not None
        edt = ExperimentDatasetTable.no_workspace_objects.get(experiment=experiment)

        prompt_col = edt.columns.filter(
            source=SourceChoices.EXPERIMENT.value, deleted=False
        ).first()
        assert prompt_col is not None
        Cell.no_workspace_objects.update_or_create(
            dataset=snapshot,
            row=snap_row,
            column=prompt_col,
            defaults={
                "value": "candidate answer",
                "value_infos": json.dumps(
                    {
                        "metadata": {
                            "usage": {
                                "prompt_tokens": 100,
                                "completion_tokens": 50,
                                "total_tokens": 150,
                            },
                            "response_time": 1.25,
                        }
                    }
                ),
                "status": CellStatus.PASS.value,
            },
        )

        eval_metric = experiment.user_eval_template_ids.first()
        assert eval_metric is not None
        eval_col = (
            Column.no_workspace_objects.filter(
                dataset=snapshot,
                source=SourceChoices.EXPERIMENT_EVALUATION.value,
                source_id__startswith=str(edt.id),
                deleted=False,
            )
            .exclude(name__endswith="-reason")
            .first()
        )
        if eval_col is None:
            eval_col = Column.no_workspace_objects.create(
                dataset=snapshot,
                name=f"Accuracy-{edt.name}",
                data_type="text",
                source=SourceChoices.EXPERIMENT_EVALUATION.value,
                source_id=f"{edt.id}-sourceid-{eval_metric.id}",
            )
            edt.columns.add(eval_col)
        Cell.no_workspace_objects.update_or_create(
            dataset=snapshot,
            row=snap_row,
            column=eval_col,
            defaults={
                "value": "0.85",
                "status": CellStatus.PASS.value,
            },
        )

        stats_resp = auth_client.get(f"/model-hub/experiments/v2/{exp_id}/stats/")
        assert stats_resp.status_code == status.HTTP_200_OK, stats_resp.content
        stats_result = stats_resp.json()["result"]
        table_data = stats_result["table_data"]
        names = [row["experiment_dataset_name"] for row in table_data]

        # Base column (already remapped into snapshot_dataset) AND variant row
        assert "baseline_output" in names
        assert edt.name in names

        variant_row = next(
            row for row in table_data if row["experiment_dataset_name"] == edt.name
        )
        assert variant_row["prompt_token"] == 100
        assert variant_row["completion_token"] == 50
        assert variant_row["total_token"] == 150
        assert variant_row["average_response_time"] == 1.25
        assert variant_row["Accuracy"] == pytest.approx(85.0)
        assert any(col["name"] == "Accuracy" for col in stats_result["column_config"])

    def test_v2_stats_enforces_tenancy_soft_delete_and_snapshot_requirement(
        self, auth_client, organization, workspace, user
    ):
        dataset, _version = _make_dataset_and_version(
            organization, workspace, user, name_prefix="stats-iso"
        )
        # Snapshot-less legacy experiment falls back to v1 stats and returns 200
        no_snap_exp = ExperimentsTable.no_workspace_objects.create(
            name=f"no-snap-{uuid.uuid4().hex[:6]}",
            dataset=dataset,
            user=user,
            status=StatusType.COMPLETED.value,
        )
        no_snap_resp = auth_client.get(
            f"/model-hub/experiments/v2/{no_snap_exp.id}/stats/"
        )
        assert no_snap_resp.status_code == status.HTTP_200_OK
        no_snap_result = no_snap_resp.json()["result"]
        assert "column_config" in no_snap_result
        assert "table_data" in no_snap_result

        # Soft-deleted experiment returns 404
        exp, _snap = _make_experiment_with_snapshot(
            dataset, user, name_prefix="stats-del"
        )
        ExperimentsTable.no_workspace_objects.filter(pk=exp.id).update(deleted=True)
        del_resp = auth_client.get(f"/model-hub/experiments/v2/{exp.id}/stats/")
        assert del_resp.status_code == status.HTTP_404_NOT_FOUND

        # Cross-workspace experiment (same org, different non-default workspace) returns 404
        other_workspace = Workspace.objects.create(
            name=f"Stats Other WS {uuid.uuid4().hex[:6]}",
            organization=organization,
            is_default=False,
            created_by=user,
        )
        WorkspaceMembership.objects.create(
            user=user,
            workspace=other_workspace,
            role="admin",
            is_active=True,
        )
        other_ws_ds, _ = _make_dataset_and_version(
            organization, other_workspace, user, name_prefix="stats-other-ws"
        )
        other_ws_exp, _ = _make_experiment_with_snapshot(
            other_ws_ds, user, name_prefix="stats-other-ws-exp"
        )
        ws_resp = auth_client.get(f"/model-hub/experiments/v2/{other_ws_exp.id}/stats/")
        assert ws_resp.status_code == status.HTTP_404_NOT_FOUND

        # Foreign organization experiment returns 404
        other_org = Organization.objects.create(
            name=f"Stats Foreign Org {uuid.uuid4().hex[:6]}"
        )
        other_user = User.objects.create_user(
            email=f"stats-foreign-{uuid.uuid4().hex[:8]}@example.com",
            password="testpassword123",
            name="Foreign User",
            organization=other_org,
        )
        OrganizationMembership.objects.create(
            user=other_user,
            organization=other_org,
            role=OrganizationRoles.ADMIN,
            level=Level.ADMIN,
            is_active=True,
        )
        other_ws = Workspace.objects.create(
            name="Stats Foreign WS",
            organization=other_org,
            is_default=True,
            created_by=other_user,
        )
        foreign_ds, _ = _make_dataset_and_version(
            other_org, other_ws, other_user, name_prefix="stats-foreign"
        )
        foreign_exp, _ = _make_experiment_with_snapshot(
            foreign_ds, other_user, name_prefix="stats-foreign-exp"
        )
        foreign_resp = auth_client.get(
            f"/model-hub/experiments/v2/{foreign_exp.id}/stats/"
        )
        assert foreign_resp.status_code == status.HTTP_404_NOT_FOUND
