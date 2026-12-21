"""Unit tests for refusing recording evaluations on no-recording environments."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from model_hub.services import eval_group as eval_group_service
from simulate.views import run_test as run_test_views


class TestAddEvalConfigRecordingRefusal:
    def test_refuses_recording_eval_on_no_recordings_environment(self, monkeypatch):
        run_test_id = uuid4()
        org = SimpleNamespace(id=uuid4())
        run_test = SimpleNamespace(id=run_test_id, organization=org)

        monkeypatch.setattr(
            run_test_views, "get_object_or_404", lambda *_a, **_kw: run_test
        )
        monkeypatch.setattr(
            run_test_views, "run_test_workspace_filter", lambda _req: {}
        )
        monkeypatch.setattr(
            "model_hub.utils.eval_knowledge_base.validate_eval_configs_knowledge_bases",
            lambda *_a, **_kw: None,
        )
        monkeypatch.setattr(
            run_test_views, "harness_artifact_level", lambda _id: "minimal"
        )
        create_spy = MagicMock()
        monkeypatch.setattr(
            run_test_views.SimulateEvalConfig.objects, "create", create_spy
        )

        request = SimpleNamespace(
            organization=org,
            workspace=None,
            user=SimpleNamespace(organization=org),
            validated_data={
                "evaluations_config": [
                    {
                        "template_id": str(uuid4()),
                        "name": "Audio Quality",
                        "mapping": {"input_audio": "voice_recording"},
                    }
                ]
            },
        )

        response = run_test_views.AddEvalConfigView.post.__wrapped__(
            run_test_views.AddEvalConfigView(), request, run_test_id
        )

        assert response.status_code == 400
        assert "recording" in str(response.data).lower()
        create_spy.assert_not_called()

    def test_allows_non_recording_eval_on_no_recordings_environment(self, monkeypatch):
        run_test_id = uuid4()
        template_id = uuid4()
        org = SimpleNamespace(id=uuid4())
        run_test = SimpleNamespace(id=run_test_id, organization=org)
        template = SimpleNamespace(id=template_id, config={}, name="helpfulness")
        created_row = SimpleNamespace(
            id=uuid4(),
            name="Helpfulness",
            eval_template=template,
            run_test=run_test,
        )

        monkeypatch.setattr(
            run_test_views, "get_object_or_404", lambda *_a, **_kw: run_test
        )
        monkeypatch.setattr(
            run_test_views, "run_test_workspace_filter", lambda _req: {}
        )
        monkeypatch.setattr(
            "model_hub.utils.eval_knowledge_base.validate_eval_configs_knowledge_bases",
            lambda *_a, **_kw: None,
        )
        monkeypatch.setattr(
            run_test_views, "harness_artifact_level", lambda _id: "minimal"
        )
        monkeypatch.setattr(
            run_test_views.SimulateEvalConfig.objects, "filter", lambda **_kw: []
        )
        monkeypatch.setattr(
            run_test_views.EvalTemplate.no_workspace_objects,
            "get",
            lambda *_a, **_kw: template,
        )
        monkeypatch.setattr(
            run_test_views, "visible_eval_template_query", lambda *_a, **_kw: {}
        )
        monkeypatch.setattr(
            run_test_views, "with_hosted_call_context", lambda _rt, cfg, *_a: cfg
        )
        monkeypatch.setattr(
            run_test_views, "normalize_eval_runtime_config", lambda _t, c: c
        )
        create_spy = MagicMock(return_value=created_row)
        monkeypatch.setattr(
            run_test_views.SimulateEvalConfig.objects, "create", create_spy
        )
        monkeypatch.setattr(
            run_test_views,
            "AddEvalConfigsResponseSerializer",
            lambda data: SimpleNamespace(data=data),
        )

        request = SimpleNamespace(
            organization=org,
            workspace=None,
            user=SimpleNamespace(organization=org),
            validated_data={
                "evaluations_config": [
                    {
                        "template_id": str(template_id),
                        "name": "Helpfulness",
                        "mapping": {"input": "transcript"},
                    }
                ]
            },
        )

        response = run_test_views.AddEvalConfigView.post.__wrapped__(
            run_test_views.AddEvalConfigView(), request, run_test_id
        )

        assert response.status_code == 201
        create_spy.assert_called_once()


class TestApplyEvalGroupRecordingRefusal:
    def test_refuses_recording_eval_before_bulk_create(self, monkeypatch):
        org = SimpleNamespace(id=uuid4())
        run_test = SimpleNamespace(id=uuid4(), organization=org)
        eval_group = SimpleNamespace(id=uuid4(), name="Voice Pack")
        template = SimpleNamespace(id=uuid4(), name="audio_quality", config={})

        monkeypatch.setattr(eval_group_service, "get_current_organization", lambda: org)
        monkeypatch.setattr(
            eval_group_service.RunTest.objects, "get", lambda **_kw: run_test
        )
        monkeypatch.setattr(
            "simulate.services.harness_evals.harness_artifact_level",
            lambda _id: "minimal",
        )
        monkeypatch.setattr(
            eval_group_service,
            "_get_eval_templates_for_group",
            lambda *_a, **_kw: [template],
        )
        monkeypatch.setattr(
            eval_group_service.SimulateEvalConfig.objects, "filter", lambda **_kw: []
        )
        monkeypatch.setattr(
            eval_group_service,
            "fetch_specific_mapping_for_specific_eval_template",
            lambda _m, _t: {"input_audio": "call.voice_recording"},
        )
        bulk_spy = MagicMock()
        monkeypatch.setattr(
            eval_group_service.SimulateEvalConfig.objects, "bulk_create", bulk_spy
        )

        with pytest.raises(ValueError, match="recording"):
            eval_group_service.apply_eval_group_to_simulate(
                eval_group=eval_group,
                filters={"simulate_id": str(run_test.id)},
                mapping={"input_audio": "call.voice_recording"},
                user=SimpleNamespace(organization=org),
                deselected_evals=[],
                workspace=None,
                params={},
            )

        bulk_spy.assert_not_called()

    def test_allows_recording_eval_when_recordings_are_kept(self, monkeypatch):
        org = SimpleNamespace(id=uuid4())
        run_test = SimpleNamespace(id=uuid4(), organization=org)
        eval_group = SimpleNamespace(id=uuid4(), name="Voice Pack")
        template = SimpleNamespace(id=uuid4(), name="audio_quality", config={})

        monkeypatch.setattr(eval_group_service, "get_current_organization", lambda: org)
        monkeypatch.setattr(
            eval_group_service.RunTest.objects, "get", lambda **_kw: run_test
        )
        monkeypatch.setattr(
            "simulate.services.harness_evals.harness_artifact_level",
            lambda _id: None,
        )
        monkeypatch.setattr(
            eval_group_service,
            "_get_eval_templates_for_group",
            lambda *_a, **_kw: [template],
        )
        bulk_spy = MagicMock(return_value=[SimpleNamespace(id=uuid4())])
        fake_config_cls = MagicMock(side_effect=lambda **kw: SimpleNamespace(**kw))
        fake_config_cls.objects = SimpleNamespace(
            filter=lambda **_kw: [],
            bulk_create=bulk_spy,
        )
        monkeypatch.setattr(
            eval_group_service, "SimulateEvalConfig", fake_config_cls
        )
        monkeypatch.setattr(
            eval_group_service,
            "fetch_specific_mapping_for_specific_eval_template",
            lambda _m, _t: {"input_audio": "call.voice_recording"},
        )
        monkeypatch.setattr(
            "simulate.services.harness_evals.with_hosted_call_context",
            lambda _rt, cfg, *_a: cfg,
        )
        monkeypatch.setattr(
            eval_group_service, "normalize_eval_runtime_config", lambda _t, c: c
        )
        monkeypatch.setattr(
            eval_group_service, "_filter_global_params_for_template", lambda _t, p: p
        )
        monkeypatch.setattr(
            eval_group_service,
            "SimulateEvalConfigSimpleSerializer",
            lambda rows, many=True: SimpleNamespace(data=[{"id": str(rows[0].id)}]),
        )

        result = eval_group_service.apply_eval_group_to_simulate(
            eval_group=eval_group,
            filters={"simulate_id": str(run_test.id)},
            mapping={"input_audio": "call.voice_recording"},
            user=SimpleNamespace(organization=org),
            deselected_evals=[],
            workspace=None,
            params={},
        )

        assert len(result) == 1
        bulk_spy.assert_called_once()
