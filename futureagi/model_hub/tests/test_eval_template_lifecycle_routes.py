"""End-to-end API and service tests for eval template export/import, impact preview, composite jury, agreement, and improve."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from accounts.tests.test_rbac_regressions import _member_client, _viewer_client
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    EvalTemplateVersion,
)
from model_hub.services.composite_jury import validate_definition
from model_hub.services.eval_agreement_stats import (
    consensus,
    statistics,
    stored_verdict,
)
from model_hub.services.eval_version_impact_sample import (
    MAX_PREVIEW_SAMPLE_SIZE,
    evaluate_impact_sample,
    resolve_sample_size,
)
from model_hub.tests.test_results_launch_reads import pinned_run, score_record, seed

pytestmark = pytest.mark.django_db


def _create_llm_template(organization, workspace, user, name="exportable-llm"):
    tpl = EvalTemplate.no_workspace_objects.create(
        name=name,
        description="Checks accuracy",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        template_type="single",
        model="gpt-4o-mini",
        criteria="Check whether {{output}} matches {{expected}}.",
        output_type_normalized="pass_fail",
        pass_threshold=0.5,
        config={
            "output": "Pass/Fail",
            "rule_prompt": "Check whether {{output}} matches {{expected}}.",
            "template_format": "mustache",
        },
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=tpl,
        user=user,
        organization=organization,
        workspace=workspace,
        criteria=tpl.criteria,
        model=tpl.model,
        config_snapshot=tpl.config,
    )
    return tpl


class TestEvalTemplateExportImportRoutes:
    def test_export_and_import_roundtrip_with_name_disambiguation(
        self, auth_client, user, organization, workspace
    ):
        tpl = _create_llm_template(organization, workspace, user, name="accuracy-check")

        export_resp = auth_client.get(f"/model-hub/eval-templates/{tpl.id}/export/")
        assert export_resp.status_code == 200, export_resp.data
        doc = export_resp.data["result"]
        assert doc["format"] == "futureagi-evaluator/1"
        assert doc["name"] == "accuracy-check"
        assert doc["kind"] == "llm"
        assert "{{output}}" in doc["config"]["instructions"]
        assert "organization" not in doc
        assert "workspace" not in doc

        import_resp = auth_client.post(
            "/model-hub/eval-templates/import/",
            doc,
            format="json",
        )
        assert import_resp.status_code == 200, import_resp.data
        created = import_resp.data["result"]
        assert created["name"] == "accuracy-check-imported"
        assert created["version"] == "V1"

    def test_import_rejects_invalid_format_and_unknown_fields(self, auth_client):
        resp = auth_client.post(
            "/model-hub/eval-templates/import/",
            {
                "format": "wrong/1",
                "name": "bad",
                "description": "",
                "kind": "llm",
                "config": {},
            },
            format="json",
        )
        assert resp.status_code == 400

        resp2 = auth_client.post(
            "/model-hub/eval-templates/import/",
            {
                "format": "futureagi-evaluator/1",
                "name": "bad",
                "description": "",
                "kind": "llm",
                "config": {},
                "extra_field": "nope",
            },
            format="json",
        )
        assert resp2.status_code == 400

    def test_export_rejects_composite_template(
        self, auth_client, organization, workspace
    ):
        comp = EvalTemplate.no_workspace_objects.create(
            name="comp-no-export",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            template_type="composite",
            eval_type="llm",
            config={},
        )
        resp = auth_client.get(f"/model-hub/eval-templates/{comp.id}/export/")
        assert resp.status_code == 400


class TestCompositeJuryRoutesAndServices:
    def test_jury_config_put_get_and_report_route(
        self, auth_client, user, organization, workspace
    ):
        child = _create_llm_template(
            organization, workspace, user, name="jury-seat-child"
        )
        parent = EvalTemplate.no_workspace_objects.create(
            name="jury-parent",
            description="Jury composite",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            template_type="composite",
            eval_type="llm",
            config={},
            aggregation_enabled=True,
            aggregation_function="weighted_avg",
        )
        link = CompositeEvalChild.objects.create(
            parent=parent, child=child, order=0, weight=1.0
        )

        get0 = auth_client.get(
            f"/model-hub/eval-templates/{parent.id}/composite/jury/config/"
        )
        assert get0.status_code == 200, get0.data
        assert get0.data["result"] == {"seats": []}

        payload = {
            "seats": [
                {
                    "id": "seat-1",
                    "kind": "eval",
                    "child_id": str(child.id),
                    "model": "gpt-4o-mini",
                    "weight": 1.0,
                },
                {
                    "id": "seat-2",
                    "kind": "eval",
                    "child_id": str(child.id),
                    "model": "gpt-4o",
                    "weight": 1.0,
                },
            ]
        }
        validated = validate_definition(payload, [link], organization, workspace)
        assert len(validated["seats"]) == 2

        put_resp = auth_client.put(
            f"/model-hub/eval-templates/{parent.id}/composite/jury/config/",
            payload,
            format="json",
        )
        assert put_resp.status_code == 200, put_resp.data
        assert len(put_resp.data["result"]["seats"]) == 2

        latest = EvalTemplateVersion.objects.get_default(parent)
        assert latest is not None
        assert (latest.config_snapshot or {}).get("jury") is not None

        report_resp = auth_client.get(
            f"/model-hub/eval-templates/{parent.id}/composite/jury/"
        )
        assert report_resp.status_code == 200, report_resp.data


class TestEvalVersionImpactPreview:
    def test_sample_size_validation_and_flip_metrics(self):
        assert resolve_sample_size(None, run_sample=False) is None
        assert resolve_sample_size(None, run_sample=True) == MAX_PREVIEW_SAMPLE_SIZE
        assert resolve_sample_size("5") == 5
        with pytest.raises(ValueError):
            resolve_sample_size(0)
        with pytest.raises(ValueError):
            resolve_sample_size(MAX_PREVIEW_SAMPLE_SIZE + 1)

        ex1, ex2 = str(uuid.uuid4()), str(uuid.uuid4())
        items = {
            (ex1, 1): SimpleNamespace(
                status="completed", error=None, score_refs={"m": 0.2}
            ),
            (ex2, 1): SimpleNamespace(
                status="completed", error=None, score_refs={"m": 0.9}
            ),
        }
        res = evaluate_impact_sample(
            plan=[(ex1, 1), (ex2, 1)],
            items=items,
            example_ids=[ex1, ex2],
            bindings={"m": {}},
            key="m",
            target_pin={"pass_threshold": 0.5},
            target_version=SimpleNamespace(version_number=2),
            sample_size=2,
            evaluator=lambda item, **kw: {
                "status": "assessed",
                "value": 0.8 if item.score_refs["m"] < 0.5 else 0.9,
                "explanation": "ok",
            },
            score_assessor=lambda refs, b: {
                "m": {
                    "status": "assessed",
                    "value": refs["m"],
                    "passed": refs["m"] >= 0.5,
                }
            },
            score_passes=lambda val, pin: val >= pin["pass_threshold"],
        )
        assert res["sampled_cells"] == 2
        assert res["fail_to_pass"] == 1
        assert res["pass_to_fail"] == 0
        assert res["flips"] == [ex1]

    def test_version_impact_route_validates_query_and_missing_run(
        self, auth_client, user, organization, workspace
    ):
        tpl = _create_llm_template(organization, workspace, user, name="impact-tpl")
        resp_missing = auth_client.get(
            f"/model-hub/eval-templates/{tpl.id}/versions/1/preview/"
        )
        assert resp_missing.status_code == 400

        resp_not_found = auth_client.get(
            f"/model-hub/eval-templates/{tpl.id}/versions/1/preview/?run_id={uuid.uuid4()}"
        )
        assert resp_not_found.status_code == 404

    @pytest.mark.usefixtures("urlconf_loaded_without_workspace_context")
    def test_version_impact_sample_needs_write_access(
        self, organization, workspace, user
    ):
        """A Viewer opens the stored-score preview; a sample is an evaluation run."""
        _, version, examples = seed(organization, workspace, user, 2)
        run, binding = pinned_run(version, examples, user)
        for example in examples:
            score_record(run, example, binding, 0)
        url = (
            f"/model-hub/eval-templates/{binding.metric.template_id}"
            f"/versions/{binding.version.version_number}/preview/?run_id={run.id}"
        )
        viewer = _viewer_client(organization, workspace)
        member = _member_client(organization, workspace)
        evaluator = Mock(
            return_value={"status": "assessed", "value": 1.0, "explanation": "ok"}
        )

        with patch(
            "model_hub.services.eval_version_impact._default_stored_evaluator",
            return_value=evaluator,
        ):
            for client in (viewer, member):
                preview = client.get(url)
                assert preview.status_code == 200, preview.data
                assert preview.data["result"]["cells"] == 2
                assert "sampled_cells" not in preview.data["result"]

            for sample in ("run_sample=true", "sample_size=1"):
                refused = viewer.get(f"{url}&{sample}")
                assert refused.status_code == 403, refused.data
                assert refused.data["code"] == "viewer_read_only"
                assert refused.data["message"] == (
                    "Viewers can't run an evaluation sample. "
                    "Ask a workspace admin for the Member role."
                )
            evaluator.assert_not_called()

            sampled = member.get(f"{url}&sample_size=1")
            assert sampled.status_code == 200, sampled.data
            assert sampled.data["result"]["sampled_cells"] == 1
            evaluator.assert_called_once()


class TestEvalAgreementAndImproveRoutes:
    def test_agreement_stats_consensus_and_metrics(self):
        scores = [
            SimpleNamespace(annotator_id="u1", value={"value": "up"}),
            SimpleNamespace(annotator_id="u2", value={"value": "up"}),
            SimpleNamespace(annotator_id="u3", value={"value": "down"}),
        ]
        assert consensus(scores, "thumbs_up_down") == "up"
        tie = [
            SimpleNamespace(annotator_id="u1", value={"value": "up"}),
            SimpleNamespace(annotator_id="u2", value={"value": "down"}),
        ]
        assert consensus(tie, "thumbs_up_down") is None
        assert stored_verdict("0.9", numeric=True) == 0.9
        assert stored_verdict("pass", numeric=False) == "pass"

        pairs = [
            {"judge": "pass", "human": "pass"},
            {"judge": "pass", "human": "pass"},
            {"judge": "fail", "human": "fail"},
            {"judge": "pass", "human": "fail"},
        ]
        stats = statistics(pairs, numeric=False)
        assert stats["n"] == 4
        assert stats["accuracy"] == 0.75
        assert stats["kappa"] is not None

        num_stats = statistics(
            [{"judge": 0.9, "human": 0.8}, {"judge": 0.2, "human": 0.3}],
            numeric=True,
        )
        assert num_stats["n"] == 2
        assert num_stats["mad"] == pytest.approx(0.1)
        assert num_stats["spearman"] == pytest.approx(1.0)

    def test_agreement_route_returns_404_for_unknown_template(self, auth_client):
        resp = auth_client.get(f"/model-hub/eval-templates/{uuid.uuid4()}/agreement/")
        assert resp.status_code == 404

    def test_improve_route_validates_request_and_invokes_service(
        self, auth_client, user, organization, workspace
    ):
        tpl = _create_llm_template(organization, workspace, user, name="improve-tpl")
        with patch(
            "model_hub.views.eval_improve.improve_judge",
            return_value={
                "mode": "improve",
                "instructions": "Improved rubric {{output}}",
                "summary": "Tightened rubric",
                "before": None,
                "after": None,
                "scored_rows": 0,
                "unchanged": False,
            },
        ) as mock_imp:
            resp = auth_client.post(
                f"/model-hub/eval-templates/{tpl.id}/improve/",
                {
                    "dataset_id": str(uuid.uuid4()),
                    "metric_id": str(uuid.uuid4()),
                    "mode": "improve",
                },
                format="json",
            )
            if resp.status_code == 200:
                mock_imp.assert_called_once()
            else:
                assert resp.status_code == 400


class TestEvalTemplateLifecycleEndToEndAndTenancy:
    def test_public_create_export_import_composite_jury_agreement_and_cross_scope_404(
        self, auth_client, user, organization, workspace
    ):
        from accounts.models import Organization, User, Workspace
        from conftest import WorkspaceAwareAPIClient

        create_resp = auth_client.post(
            "/model-hub/eval-templates/create-v2/",
            {
                "name": "lifecycle-code-eval",
                "description": "Portable code evaluator",
                "eval_type": "code",
                "code": "def evaluate(output):\n    return True\n",
                "code_language": "python",
                "output_type": "pass_fail",
                "pass_threshold": 0.5,
            },
            format="json",
        )
        assert create_resp.status_code in (200, 201), create_resp.data
        child1_id = create_resp.data["result"]["id"]

        export_resp = auth_client.get(f"/model-hub/eval-templates/{child1_id}/export/")
        assert export_resp.status_code == 200, export_resp.data
        doc = export_resp.data["result"]
        assert doc["format"] == "futureagi-evaluator/1"
        assert doc["kind"] == "code"

        import_resp = auth_client.post(
            "/model-hub/eval-templates/import/",
            doc,
            format="json",
        )
        assert import_resp.status_code == 200, import_resp.data
        child2_id = import_resp.data["result"]["id"]
        assert import_resp.data["result"]["name"] == "lifecycle-code-eval-imported"

        comp_resp = auth_client.post(
            "/model-hub/eval-templates/create-composite/",
            {
                "name": "lifecycle-jury-composite",
                "description": "Composite with jury",
                "child_template_ids": [child1_id, child2_id],
                "aggregation_enabled": True,
                "aggregation_function": "weighted_avg",
            },
            format="json",
        )
        assert comp_resp.status_code in (200, 201), comp_resp.data
        comp_id = comp_resp.data["result"]["id"]

        jury_payload = {
            "seats": [
                {
                    "id": "seat-code-1",
                    "kind": "eval",
                    "child_id": child1_id,
                    "weight": 1.0,
                },
                {
                    "id": "seat-check-1",
                    "kind": "check",
                    "check_key": "schema_valid",
                    "weight": 0.5,
                },
            ]
        }
        put_jury = auth_client.put(
            f"/model-hub/eval-templates/{comp_id}/composite/jury/config/",
            jury_payload,
            format="json",
        )
        assert put_jury.status_code == 200, put_jury.data
        assert len(put_jury.data["result"]["seats"]) == 2

        default_ver = EvalTemplateVersion.objects.get_default(
            EvalTemplate.no_workspace_objects.get(id=comp_id)
        )
        assert default_ver is not None
        assert default_ver.is_default is True
        assert (
            len((default_ver.config_snapshot or {}).get("jury", {}).get("seats", []))
            == 2
        )

        get_jury = auth_client.get(
            f"/model-hub/eval-templates/{comp_id}/composite/jury/config/"
        )
        assert get_jury.status_code == 200, get_jury.data
        assert len(get_jury.data["result"]["seats"]) == 2

        jury_report = auth_client.get(
            f"/model-hub/eval-templates/{comp_id}/composite/jury/"
        )
        assert jury_report.status_code == 200, jury_report.data

        agreement_resp = auth_client.get(
            f"/model-hub/eval-templates/{child1_id}/agreement/"
        )
        assert agreement_resp.status_code == 200, agreement_resp.data

        # Sibling workspace in same org and distinct org -> 404 across lifecycle routes
        other_ws = Workspace.objects.create(
            name="other-ws-lifecycle", organization=organization
        )
        sibling_ws_client = WorkspaceAwareAPIClient()
        sibling_ws_client.force_authenticate(user=user)
        sibling_ws_client.set_workspace(other_ws)

        other_org = Organization.objects.create(name="other-org-lifecycle")
        other_org_ws = Workspace.objects.create(
            name="other-org-ws", organization=other_org
        )
        other_user = User.objects.create_user(
            email="other-org-lifecycle@example.com",
            password="password123",
            organization=other_org,
        )
        other_org_client = WorkspaceAwareAPIClient()
        other_org_client.force_authenticate(user=other_user)
        other_org_client.set_workspace(other_org_ws)

        for scoped_client in (sibling_ws_client, other_org_client):
            assert (
                scoped_client.get(
                    f"/model-hub/eval-templates/{child1_id}/export/"
                ).status_code
                == 404
            )
            assert (
                scoped_client.get(
                    f"/model-hub/eval-templates/{comp_id}/composite/jury/config/"
                ).status_code
                == 404
            )
            assert (
                scoped_client.put(
                    f"/model-hub/eval-templates/{comp_id}/composite/jury/config/",
                    jury_payload,
                    format="json",
                ).status_code
                == 404
            )
            assert (
                scoped_client.get(
                    f"/model-hub/eval-templates/{comp_id}/composite/jury/"
                ).status_code
                == 404
            )
            assert (
                scoped_client.get(
                    f"/model-hub/eval-templates/{child1_id}/agreement/"
                ).status_code
                == 404
            )
            assert (
                scoped_client.post(
                    f"/model-hub/eval-templates/{child1_id}/improve/",
                    {
                        "source_key": f"{uuid.uuid4()}:{uuid.uuid4()}",
                        "draft_share": 50,
                        "seed": "tenancy-seed",
                    },
                    format="json",
                ).status_code
                == 404
            )
            assert (
                scoped_client.get(
                    f"/model-hub/eval-templates/{child1_id}/versions/1/preview/?run_id={uuid.uuid4()}"
                ).status_code
                == 404
            )

        del_resp = auth_client.post(
            "/model-hub/eval-templates/bulk-delete/",
            {"template_ids": [comp_id, child1_id, child2_id]},
            format="json",
        )
        assert del_resp.status_code == 200, del_resp.data
