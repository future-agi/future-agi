"""Usage events emitted across model_hub and scenario-generation paths name their workspace."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import uuid4

import pandas as pd
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

pytest.importorskip("ee.usage.services.emitter")

from model_hub.models.choices import (  # noqa: E402
    DatasetSourceChoices,
    OwnerChoices,
)
from model_hub.models.develop_dataset import Dataset, KnowledgeBaseFile  # noqa: E402
from model_hub.models.evals_metric import EvalTemplate  # noqa: E402
from tfc.constants.api_calls import APICallStatusChoices  # noqa: E402

pytestmark = pytest.mark.requires_ee


def test_error_localization_usage_names_workspace():
    from model_hub.tasks.user_evaluation import _emit_localization_usage

    emitted = []
    task = SimpleNamespace(
        id=uuid4(),
        organization=SimpleNamespace(id=uuid4()),
        workspace_id="ws-loc-1",
        metadata={},
    )
    localizer = SimpleNamespace(cost={"total_cost": 0.02}, error_agent=None)

    with patch("ee.usage.services.emitter.emit", side_effect=emitted.append):
        _emit_localization_usage(task, localizer)

    assert len(emitted) == 1
    assert emitted[0].properties["workspace_id"] == "ws-loc-1"


def test_version_evaluation_count_run_names_workspace():
    from model_hub.services.version_evaluations import _count_run

    emitted = []
    result = SimpleNamespace(
        evaluator=object(),
        model_used="gpt-4o",
        cost={"total_cost": 0.01},
        token_usage={},
    )
    template = SimpleNamespace(
        id=uuid4(),
        eval_type="llm",
        config={"eval_type_id": "CustomPromptEvaluator"},
    )

    with patch("ee.usage.services.emitter.emit", side_effect=emitted.append):
        _count_run(result, template, "gpt-4o", "org-1", "ws-ver-1")

    assert len(emitted) == 1
    assert emitted[0].properties["workspace_id"] == "ws-ver-1"


def test_eval_improve_count_judge_runs_names_workspace():
    from model_hub.services.eval_improve import _count_judge_runs

    emitted = []
    evaluator = SimpleNamespace(_managed_route_active=lambda: False)
    runs = [
        (
            evaluator,
            {"cost": 0.0, "tokens": {}},
            {"cost": 0.01, "tokens": {}, "unpriced": False},
        )
    ]
    template = SimpleNamespace(
        id=uuid4(),
        eval_type="llm",
        config={"eval_type_id": "CustomPromptEvaluator"},
    )
    org = SimpleNamespace(id="org-1")
    workspace = SimpleNamespace(id="ws-imp-1")

    with patch("ee.usage.services.emitter.emit", side_effect=emitted.append):
        _count_judge_runs(runs, template, "gpt-4o", org, workspace)

    assert len(emitted) == 1
    assert emitted[0].properties["workspace_id"] == "ws-imp-1"


def test_async_generate_and_improve_prompt_runners_name_workspace():
    from model_hub.utils import (
        async_generate_prompt_runner as gen_mod,
    )
    from model_hub.utils import (
        async_improve_prompt_runner as imp_mod,
    )

    org = SimpleNamespace(id="org-1")
    ws_gen = SimpleNamespace(id="ws-gen-1")
    ws_imp = SimpleNamespace(id="ws-imp-1")
    call_log = SimpleNamespace(status=APICallStatusChoices.PROCESSING.value)
    ws_manager = SimpleNamespace(
        send_generate_prompt_error_message=AsyncMock(),
        send_improve_prompt_error_message=AsyncMock(),
    )

    class _FakePromptGenerator:
        def __init__(self):
            self.llm = SimpleNamespace(cost={"total_cost": 0.02}, token_usage={})

        async def _generate_prompt_async(self, **_kwargs):
            return None

        async def _improve_prompt_async(self, **_kwargs):
            return None

    def _inline_async(fn):
        async def _call(*args, **kwargs):
            return fn(*args, **kwargs)

        return _call

    emitted = []
    with (
        patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True),
        ),
        patch(
            "model_hub.utils.prompt_generate_llm.configure_prompt_generator_llm",
            return_value=None,
        ),
        patch.object(gen_mod, "database_sync_to_async", side_effect=_inline_async),
        patch.object(imp_mod, "database_sync_to_async", side_effect=_inline_async),
        patch.object(gen_mod, "direct_job", return_value=None),
        patch.object(imp_mod, "direct_job", return_value=None),
        patch.object(gen_mod.Organization.objects, "get", return_value=org),
        patch.object(imp_mod.Organization.objects, "get", return_value=org),
        patch.object(gen_mod, "PromptGenerator", _FakePromptGenerator),
        patch.object(imp_mod, "PromptGenerator", _FakePromptGenerator),
        patch.object(
            gen_mod, "log_and_deduct_cost_for_api_request", return_value=call_log
        ),
        patch.object(
            imp_mod, "log_and_deduct_cost_for_api_request", return_value=call_log
        ),
        patch.object(gen_mod, "close_old_connections"),
        patch.object(imp_mod, "close_old_connections"),
    ):
        asyncio.run(
            gen_mod.generate_prompt_async(
                description="Write a greeting",
                generation_id="gen-1",
                organization_id="org-1",
                user_id="user-1",
                uid="uid-1",
                workspace=ws_gen,
                ws_manager=ws_manager,
            )
        )
        asyncio.run(
            imp_mod.improve_prompt_async(
                original_prompt="Hi",
                improvement_suggestions="Be concise",
                examples=[],
                improve_id="imp-1",
                organization_id="org-1",
                user_id="user-1",
                uid="uid-1",
                workspace=ws_imp,
                ws_manager=ws_manager,
            )
        )

    assert len(emitted) == 2
    assert emitted[0].properties["workspace_id"] == "ws-gen-1"
    assert emitted[1].properties["workspace_id"] == "ws-imp-1"


@pytest.mark.django_db(transaction=True)
def test_synthetic_dataset_usage_names_workspace(organization, workspace):
    from model_hub.tasks import develop_dataset as task_mod

    dataset = Dataset.objects.create(
        name="Synthetic WS Dataset",
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.BUILD.value,
    )
    df = pd.DataFrame({"input": ["hello"]})

    class _FakeAgent:
        def __init__(self, **_kwargs):
            self.llm = SimpleNamespace(cost={"total_cost": 0.03}, token_usage={})

        def generate_and_validate(self, *_args, **_kwargs):
            return df

        def should_continue(self):
            return True

        def update_current_creation(self, *_args, **_kwargs):
            return None

    emitted = []
    with (
        patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True),
        ),
        patch.object(task_mod, "SyntheticDataAgent", _FakeAgent),
        patch.object(
            task_mod,
            "EvalRecommender",
            return_value=SimpleNamespace(
                recommend_evals=lambda: {"recommended_evals": []}
            ),
        ),
        patch.object(task_mod, "SyntheticTaskManager", return_value=MagicMock()),
        patch.object(task_mod, "save_from_job"),
        patch.object(
            task_mod,
            "log_and_deduct_cost_for_api_request",
            return_value=SimpleNamespace(
                status=APICallStatusChoices.PROCESSING.value, save=Mock()
            ),
        ),
    ):
        task_mod.create_synthetic_dataset(
            validated_data={
                "dataset": {
                    "name": dataset.name,
                    "description": "desc",
                    "objective": "obj",
                    "patterns": [],
                },
                "constraints": [],
                "columns": [
                    {"name": "input", "data_type": "text", "description": "desc"}
                ],
                "num_rows": 1,
            },
            dataset_id=str(dataset.id),
            organization_id=str(organization.id),
            creating_synthetic_dataset=True,
        )

    assert len(emitted) == 1
    assert emitted[0].properties["workspace_id"] == str(workspace.id)


def test_run_eval_func_workspace_precedence_and_none_handling():
    from model_hub.views.utils import evals as evals_mod

    template = SimpleNamespace(
        id=uuid4(),
        name="judge-template",
        eval_type="llm",
        model="gpt-4o",
        config={"eval_type_id": "CustomPromptEvaluator"},
    )
    org = SimpleNamespace(id=uuid4())
    evaluator = SimpleNamespace(
        cost={"total_cost": 0.01},
        token_usage={},
        run=lambda **_kw: SimpleNamespace(
            eval_results=[{"data": "Passed", "failure": False, "reason": "ok"}]
        ),
    )

    def _run(**extra_kwargs):
        emitted = []
        fresh_call_log = SimpleNamespace(
            log_id=uuid4(),
            status=APICallStatusChoices.PROCESSING.value,
            config="{}",
            save=Mock(),
        )
        with (
            patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
            patch(
                "ee.usage.services.metering.check_usage",
                return_value=SimpleNamespace(allowed=True),
            ),
            patch.object(
                evals_mod,
                "_prepare_eval_template_for_call",
                return_value=(template, None, False),
            ),
            patch.object(
                evals_mod,
                "_resolve_preview_examples_for_run",
                return_value=None,
            ),
            patch(
                "model_hub.services.ground_truth_service.GroundTruthService.inject_context",
                return_value=None,
            ),
            patch.object(
                evals_mod,
                "log_and_deduct_cost_for_api_request",
                return_value=fresh_call_log,
            ),
            patch.object(
                evals_mod.EvaluationRunner,
                "_create_eval_instance",
                return_value=evaluator,
            ),
            patch.object(
                evals_mod.EvaluationRunner,
                "map_fields",
                return_value={"input": "hello"},
            ),
        ):
            evals_mod.run_eval_func(
                config={},
                mappings={"input": "hello"},
                template=template,
                org=org,
                model="gpt-4o",
                source="simulate",
                **extra_kwargs,
            )
        assert len(emitted) == 1
        return emitted[0]

    # Workspace given -> named on event.
    ev_given = _run(workspace=SimpleNamespace(id="ws-arg"))
    assert ev_given.properties["workspace_id"] == "ws-arg"

    # Caller's own usage_properties["workspace_id"] wins.
    ev_override = _run(
        workspace=SimpleNamespace(id="ws-arg"),
        usage_properties={"workspace_id": "ws-caller"},
    )
    assert ev_override.properties["workspace_id"] == "ws-caller"

    # workspace=None leaves the key out rather than writing "None".
    ev_none = _run(workspace=None)
    assert "workspace_id" not in ev_none.properties


@pytest.mark.django_db
def test_case_generator_log_generation_cost_names_workspace(organization, workspace):
    from ee.agenthub.scenario_graph.services import case_generator

    emitted = []
    df = pd.DataFrame({"prompt": ["hello world"]})
    with (
        patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
        patch(
            "ee.usage.utils.usage_entries.log_and_deduct_cost_for_api_request",
            return_value=None,
        ),
    ):
        case_generator._log_generation_cost(
            df,
            {
                "organization_id": str(organization.id),
                "workspace_id": str(workspace.id),
            },
            actual_cost=0.04,
            usage_event_id=str(uuid4()),
        )

    assert len(emitted) == 1
    assert emitted[0].properties["workspace_id"] == str(workspace.id)


@pytest.mark.django_db
def test_prompt_template_run_evaluation_names_workspace_for_normal_and_jev(
    organization, workspace
):
    from ee.jev.tests.test_metering import instance as jev_instance
    from model_hub.models.run_prompt import PromptTemplate, PromptVersion
    from model_hub.views import prompt_template as pt_views

    eval_template = EvalTemplate.objects.create(
        name="pt-ws-eval",
        owner=OwnerChoices.USER.value,
        organization=organization,
        workspace=workspace,
        eval_type="llm",
        model="turing_large",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "required_keys": ["output"],
            "output": "Pass/Fail",
        },
    )
    prompt_tpl = PromptTemplate.objects.create(
        name="pt-ws-prompt",
        organization=organization,
        workspace=workspace,
    )
    PromptVersion.objects.create(
        original_template=prompt_tpl,
        template_version="v1",
        is_default=True,
    )
    evaluation = SimpleNamespace(
        id=uuid4(),
        name="pt-eval",
        eval_template=eval_template,
        prompt_template=prompt_tpl,
        config={"mapping": {"output": "response"}},
        mapping={"output": "response"},
        model="turing_large",
        kb_id=None,
    )
    raw_result = SimpleNamespace(
        eval_results=[
            {
                "data": "Passed",
                "failure": False,
                "reason": "ok",
                "metadata": {"usage": {"prompt_tokens": 10, "completion_tokens": 5}},
            }
        ]
    )

    def _run_with(eval_obj):
        emitted = []
        call_log = SimpleNamespace(
            log_id=uuid4(),
            status=APICallStatusChoices.PROCESSING.value,
            config="{}",
            save=Mock(),
        )
        eval_obj.run = Mock(return_value=raw_result)
        with (
            patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
            patch(
                "ee.usage.services.metering.check_usage",
                return_value=SimpleNamespace(allowed=True),
            ),
            patch.object(pt_views, "model_to_dict", return_value={}),
            patch.object(
                pt_views,
                "log_and_deduct_cost_for_api_request",
                return_value=call_log,
            ),
            patch.object(
                pt_views.EvaluationRunner,
                "_create_eval_instance",
                return_value=eval_obj,
            ),
            patch.object(
                pt_views.EvaluationRunner,
                "map_fields",
                return_value={"output": "hi"},
            ),
            patch.object(
                pt_views.PromptTemplateViewSet,
                "_setup_eval_params",
                return_value={"output": "hi"},
            ),
        ):
            pt_views.PromptTemplateViewSet().run_evaluation(
                evaluation=evaluation,
                response="hi",
                messages=[],
                variable_combination={},
                organization_id=organization.id,
                template=prompt_tpl,
            )
        return emitted

    normal_events = _run_with(
        SimpleNamespace(cost={"total_cost": 0.01}, token_usage={})
    )
    assert len(normal_events) == 1
    assert normal_events[0].properties["workspace_id"] == str(workspace.id)

    jev_events = _run_with(jev_instance())
    assert len(jev_events) >= 1
    assert all(ev.properties["workspace_id"] == str(workspace.id) for ev in jev_events)


@pytest.mark.django_db
def test_knowledge_base_create_and_add_files_name_workspace(
    auth_client, organization, workspace, user, django_capture_on_commit_callbacks
):
    from accounts.models.workspace import Workspace
    from model_hub.views import develop_dataset as dd_views

    emitted = []
    allowed = MagicMock(allowed=True, reason="")
    with (
        patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
        patch(
            "ee.usage.services.entitlements.Entitlements.can_create",
            return_value=allowed,
        ),
        patch(
            "ee.usage.services.entitlements.Entitlements.check_feature",
            return_value=allowed,
        ),
        patch.object(
            dd_views.CreateKnowledgeBaseView,
            "validate_all_files",
            return_value={"valid": True, "files_with_issues": []},
        ),
        patch.object(
            dd_views.CreateKnowledgeBaseView,
            "_upload_file_to_s3_background",
            return_value="https://example.com/file.txt",
        ),
        patch.object(dd_views, "schedule_kb_ingestion_on_commit"),
    ):
        # Even when the stored KB row has workspace=None (the uploaded-file path),
        # creation files KB storage under the request's workspace.
        with (
            patch("tfc.utils.signals.get_current_workspace", return_value=None),
            django_capture_on_commit_callbacks(execute=True),
        ):
            create_resp = auth_client.post(
                "/model-hub/knowledge-base/",
                {
                    "name": "ws-create-kb",
                    "file": [
                        SimpleUploadedFile(
                            "doc1.txt",
                            b"hello knowledge base",
                            content_type="text/plain",
                        )
                    ],
                },
                format="multipart",
            )
        assert create_resp.status_code == 200, create_resp.content
        kb = KnowledgeBaseFile.no_workspace_objects.get(
            name="ws-create-kb", organization=organization
        )
        assert kb.workspace_id is None
        assert len(emitted) == 1
        assert emitted[0].properties["workspace_id"] == str(workspace.id)

        # Adding files to a KB that has its own workspace uses the row's workspace,
        # even when the request itself carries a different workspace.
        row_ws = Workspace.no_workspace_objects.create(
            name="KB Row Workspace",
            organization=organization,
            is_active=True,
            created_by=user,
        )
        KnowledgeBaseFile.no_workspace_objects.filter(pk=kb.pk).update(workspace=row_ws)
        kb.refresh_from_db()
        emitted.clear()
        with (
            patch.object(
                KnowledgeBaseFile.objects,
                "filter",
                return_value=KnowledgeBaseFile.no_workspace_objects.filter(pk=kb.pk),
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            patch_resp = auth_client.patch(
                "/model-hub/knowledge-base/",
                {
                    "kb_id": str(kb.id),
                    "file": [
                        SimpleUploadedFile(
                            "doc2.txt", b"second document", content_type="text/plain"
                        )
                    ],
                },
                format="multipart",
            )
        assert patch_resp.status_code == 200, patch_resp.content
        assert len(emitted) == 1
        assert emitted[0].properties["workspace_id"] == str(row_ws.id)


@pytest.mark.parametrize(
    ("run_ws", "dataset_ws", "expected"),
    [("ws-run", "ws-ds", "ws-run"), (None, "ws-ds", "ws-ds")],
)
def test_dataset_run_prompt_names_runs_or_datasets_workspace(
    run_ws, dataset_ws, expected
):
    from model_hub.views import run_prompt as rp_views

    runner = rp_views.RunPrompts.__new__(rp_views.RunPrompts)
    runner.run_prompt_id = "rp-1"
    runner.run_token = None
    runner._fence = None
    runner._ownership_guard = None
    runner.is_editing = False
    runner.tools_config = None
    org = SimpleNamespace(id="org-1")
    dataset = SimpleNamespace(
        id="ds-1",
        workspace_id=dataset_ws,
        workspace=SimpleNamespace(id=dataset_ws),
    )
    runner.run_prompt_model = SimpleNamespace(
        organization=org,
        dataset=dataset,
        workspace_id=run_ws,
        messages=[{"role": "user", "content": "hi"}],
        model="gpt-4o-mini",
        temperature=0.0,
        frequency_penalty=0.0,
        presence_penalty=0.0,
        top_p=1.0,
        response_format=None,
        tool_choice=None,
        output_format=None,
        run_prompt_config={},
    )
    row = SimpleNamespace(id="row-1", dataset=dataset)
    column = SimpleNamespace(id="col-1")
    api_call_log_row = SimpleNamespace(
        id="log-1",
        log_id="log-uuid-1",
        status=APICallStatusChoices.PROCESSING.value,
    )
    fake_run_prompt = MagicMock()
    fake_run_prompt.litellm_response.return_value = (
        "Hello back",
        {
            "data": {"response": "Hello back"},
            "metadata": {"usage": {"prompt_tokens": 5}},
        },
    )
    emitted = []
    callbacks = []

    with (
        patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
        patch.object(
            rp_views,
            "log_and_deduct_cost_for_api_request",
            return_value=api_call_log_row,
        ),
        patch.object(
            rp_views,
            "populate_placeholders",
            return_value=[{"role": "user", "content": "hi"}],
        ),
        patch.object(
            rp_views, "remove_empty_text_from_messages", side_effect=lambda msgs: msgs
        ),
        patch.object(rp_views, "RunPrompt", return_value=fake_run_prompt),
        patch.object(rp_views.Cell.objects, "filter") as cell_filter,
        patch.object(
            rp_views.Cell.objects, "create", return_value=SimpleNamespace(id="cell-1")
        ),
        patch.object(rp_views.RunPrompts, "_should_stop", return_value=False),
        patch.object(rp_views, "_persist_run_prompt_api_call_status"),
        patch.object(rp_views, "close_old_connections"),
        patch.object(
            rp_views.transaction,
            "on_commit",
            side_effect=lambda fn, **_kw: callbacks.append(fn),
        ),
    ):
        cell_filter.return_value.order_by.return_value.first.return_value = None
        runner.process_row(row, column, edit_mode=False)
        for cb in callbacks:
            cb()

    assert len(emitted) == 1
    assert emitted[0].properties["workspace_id"] == expected
