"""Usage of work that nothing runs a second time has an id of its own.

``emit`` keeps an event that Redis does not take only when it was given one.
Two runs are two pieces of work, so each has another id. The rest of these
places is covered in test_prompt_run_usage.py and sdk/tests/test_run_billed_eval.py.
"""

import asyncio
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytestmark = pytest.mark.requires_ee

USAGE = {"total_tokens": 12, "prompt_tokens": 8, "completion_tokens": 4}


@pytest.fixture
def events(monkeypatch):
    seen: list = []
    monkeypatch.setattr("ee.usage.services.emitter.emit", seen.append)
    monkeypatch.setattr(
        "ee.usage.services.config.BillingConfig.get",
        lambda: SimpleNamespace(calculate_ai_credits=lambda usd: float(usd) * 100),
    )
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *args, **kwargs: SimpleNamespace(allowed=True),
    )
    return seen


def evaluate_with_agent():
    from ai_tools.tools.evaluations.evaluate_with_agent import _charge_ai_credits

    _charge_ai_credits(
        SimpleNamespace(organization_id="org-1"),
        SimpleNamespace(source_id="span-1", input_scope="span"),
        [{"model": "gpt-4o", **USAGE}],
    )


def analyse_a_group_of_errors():
    from ee.agenthub.cluster_rca.falcon_bridge import _bill_cost_from_thread

    _bill_cost_from_thread(SimpleNamespace(id="org-1"), 0.25)


def _prompt_runner(module, generator):
    """The outside of a prompt runner: the organization, the provider's key and
    the generator."""
    return (
        patch.object(
            module.Organization.objects, "get", return_value=SimpleNamespace(id="org-1")
        ),
        patch.object(module, "close_old_connections"),
        patch.object(module, "log_and_deduct_cost_for_api_request", None),
        patch.object(module, "PromptGenerator", return_value=generator),
        patch("model_hub.utils.prompt_generate_llm.configure_prompt_generator_llm"),
    )


def _generator():
    return SimpleNamespace(
        llm=SimpleNamespace(cost={"total_cost": 0.01}, token_usage=USAGE),
        _generate_prompt_async=AsyncMock(),
        _improve_prompt_async=AsyncMock(),
    )


def _socket():
    socket = MagicMock(direct_job=None)
    for name in (
        "notify_process_started",
        "send_error_message",
        "send_all_completed_message",
        "send_generate_prompt_error_message",
        "send_improve_prompt_error_message",
    ):
        setattr(socket, name, AsyncMock())
    return socket


def generate_a_prompt():
    from model_hub.utils import async_generate_prompt_runner as runner

    one, two, three, four, five = _prompt_runner(runner, _generator())
    with one, two, three, four, five:
        asyncio.run(
            runner.generate_prompt_async(
                description="Write a prompt",
                generation_id="generation-1",
                organization_id="org-1",
                user_id="user-1",
                uid=None,
                workspace=None,
                ws_manager=_socket(),
            )
        )


def improve_a_prompt():
    from model_hub.utils import async_improve_prompt_runner as runner

    one, two, three, four, five = _prompt_runner(runner, _generator())
    with one, two, three, four, five:
        asyncio.run(
            runner.improve_prompt_async(
                original_prompt="Answer",
                improvement_suggestions="Shorter",
                examples=None,
                improve_id="improve-1",
                organization_id="org-1",
                user_id="user-1",
                uid=None,
                workspace=None,
                ws_manager=_socket(),
            )
        )


def run_a_prompt_over_the_socket():
    from model_hub.utils import async_prompt_runner as runner

    model = MagicMock()
    model.litellm_response_async = AsyncMock(
        return_value=("answer", {"metadata": {"usage": USAGE}})
    )
    execution = SimpleNamespace(
        id="execution-1",
        template_version="v1",
        prompt_config_snapshot={
            "messages": [{"role": "user", "content": "Hello"}],
            "configuration": {"model": "gpt-4o-mini"},
        },
        placeholders=None,
        variable_names={},
        output=[],
        metadata=[],
        is_draft=False,
        updated_at=None,
        save=MagicMock(),
    )
    with (
        patch.object(
            runner.Organization.objects, "get", return_value=SimpleNamespace(id="org-1")
        ),
        patch.object(runner, "RunPrompt", return_value=model),
        patch.object(runner, "log_and_deduct_cost_for_api_request", None),
        patch.object(runner, "close_old_connections"),
    ):
        asyncio.run(
            runner.run_template_async(
                template=SimpleNamespace(id="template-1"),
                execution=execution,
                organization_id="org-1",
                version_to_run="v1",
                is_run="prompt",
                run_index=None,
                workspace=None,
                ws_manager=_socket(),
            )
        )


def store_the_file_of_a_new_dataset():
    from model_hub.views.datasets.create import file_upload

    with (
        patch.object(file_upload, "get_storage_client"),
        patch.object(file_upload, "ensure_bucket"),
        patch("tfc.utils.storage_client.get_object_url", return_value="http://file"),
    ):
        file_upload.upload_file_to_minio(
            BytesIO(b"a,b\n1,2\n"), "datasets/org-1/file.csv", org_id="org-1"
        )


def store_the_file_of_a_knowledge_base():
    from tfc.utils import storage

    with (
        patch.object(storage, "get_storage_client"),
        patch.object(storage, "put_private_object", return_value="bucket"),
        patch.object(storage, "get_object_url", return_value="http://file"),
    ):
        storage.upload_file_to_s3(
            file_bytes=b"text",
            file_name="file.txt",
            kb_id="kb-1",
            file_id="file-1",
            org_id="org-1",
        )


@pytest.mark.parametrize(
    "work",
    [
        evaluate_with_agent,
        analyse_a_group_of_errors,
        generate_a_prompt,
        improve_a_prompt,
        run_a_prompt_over_the_socket,
        store_the_file_of_a_new_dataset,
        store_the_file_of_a_knowledge_base,
    ],
    ids=lambda work: work.__name__,
)
def test_each_run_has_an_id_of_its_own(work, events):
    work()
    work()
    given = {e.event_id for e in events if "event_id" in e.model_fields_set}
    assert len(given) == len(events) == 2


@pytest.mark.django_db
def test_each_evaluation_of_a_prompt_has_an_id_of_its_own(
    organization, workspace, prompt_template, prompt_version, events, monkeypatch
):
    from model_hub.models.choices import OwnerChoices
    from model_hub.models.evals_metric import EvalTemplate
    from model_hub.views import prompt_template as views
    from model_hub.views.eval_runner import EvaluationRunner

    class Evaluator:
        cost: dict = {}
        token_usage: dict = {}

        def run(self, **kwargs):
            result = {
                "data": {"result": "Passed"},
                "failure": False,
                "reason": "ok",
                "runtime": 1,
                "model": "turing_large",
                "metrics": [],
                "metadata": {"usage": USAGE},
            }
            return SimpleNamespace(eval_results=[result])

    template = EvalTemplate.no_workspace_objects.create(
        name="single-run-fixture",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "output": "Pass/Fail",
            "eval_type_id": "DeterministicEvaluator",
            "required_keys": ["input"],
            "custom_eval": False,
        },
        criteria="Grade {{input}}",
        model="turing_large",
    )
    monkeypatch.setattr(
        EvaluationRunner, "_create_eval_instance", lambda self, **kw: Evaluator()
    )
    monkeypatch.setattr(EvaluationRunner, "format_output", lambda self, **kw: "Passed")
    monkeypatch.setattr(views, "log_and_deduct_cost_for_api_request", None)
    monkeypatch.setattr(views, "model_to_dict", lambda obj: {})
    monkeypatch.setattr(
        "model_hub.services.ground_truth_service.GroundTruthService.inject_context",
        lambda *args, **kwargs: None,
    )
    evaluation = SimpleNamespace(
        eval_template=template,
        config={},
        mapping={"input": "input_prompt"},
        kb_id=None,
        prompt_template=prompt_template,
    )
    for _ in range(2):
        views.PromptTemplateViewSet().run_evaluation(
            evaluation,
            "Response",
            [{"role": "user", "content": "Question"}],
            {},
            organization.id,
            template=prompt_template,
        )
    given = {e.event_id for e in events if "event_id" in e.model_fields_set}
    assert len(given) == len(events) == 2
