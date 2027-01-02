"""The workbench saves the error text of a failed call as the output of its row. That text
is no answer, so no evaluation may judge it."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import async_to_sync

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.run_prompt import PromptEvalConfig, PromptVersion
from model_hub.utils import async_prompt_runner
from model_hub.views.prompt_template import PromptTemplateViewSet

pytestmark = pytest.mark.django_db(transaction=True)
VIEW = "model_hub.views.prompt_template."
LIMIT = "Error code: 429 - rate limit reached"


def _run(prompt_template, version, workspace):
    """Two rows over the socket: the first is answered, the second call fails."""
    calls = iter([("about cats", {"metadata": {"usage": {"total_tokens": 3}}}), None])

    async def answer(**_):
        if (result := next(calls)) is None:
            raise RuntimeError(LIMIT)
        return result

    socket = MagicMock(
        stop_seen=False,
        notify_process_started=AsyncMock(),
        send_error_message=AsyncMock(),
        send_all_completed_message=AsyncMock(),
        is_streaming_stopped=AsyncMock(return_value=False),
    )
    model = SimpleNamespace(litellm_response_async=answer)
    with (
        patch.object(async_prompt_runner, "RunPrompt", lambda **_: model),
        patch.object(async_prompt_runner, "log_and_deduct_cost_for_api_request"),
    ):
        async_to_sync(async_prompt_runner.run_template_async)(
            template=prompt_template,
            execution=version,
            organization_id=workspace.organization_id,
            version_to_run=version.template_version,
            is_run="prompt",
            run_index=None,
            workspace=workspace,
            ws_manager=socket,
        )
    version.refresh_from_db()


@pytest.mark.parametrize("older", [False, True])
@pytest.mark.parametrize(("run_index", "judged"), [(1, []), (None, ["about cats"])])
def test_the_error_of_a_failed_row_is_not_judged(
    auth_client,
    organization,
    workspace,
    prompt_template,
    prompt_version,
    monkeypatch,
    run_index,
    judged,
    older,
):
    PromptVersion.no_workspace_objects.filter(pk=prompt_version.pk).update(
        prompt_config_snapshot={
            "messages": [{"role": "user", "content": "Say {{topic}}"}],
            "configuration": {"model": "gpt-4o-mini"},
        },
        variable_names={"topic": ["cats", "dogs"]},
        output=None,
        metadata=None,
    )
    version = PromptVersion.no_workspace_objects.get(pk=prompt_version.pk)
    _run(prompt_template, version, workspace)
    assert version.output == ["about cats", LIMIT]
    assert version.metadata[1] == {"error": LIMIT}
    if older:  # as it was saved until now
        version.metadata = [version.metadata[0], None]
        version.save(update_fields=["metadata"])

    template = EvalTemplate.no_workspace_objects.create(
        name="quality",
        owner=OwnerChoices.USER.value,
        organization=organization,
        workspace=workspace,
        config={"eval_type_id": "CustomPromptEvaluator", "output": "Pass/Fail"},
    )
    binding = PromptEvalConfig.no_workspace_objects.create(
        name="binding", prompt_template=prompt_template, eval_template=template
    )
    seen = []

    def judge(self, evaluation, response, *args, **kwargs):
        seen.append(response)
        return "Passed", {"output": "Passed", "reason": "", "metadata": {}}

    monkeypatch.setattr(PromptTemplateViewSet, "run_evaluation", judge)

    def run_now(_pool, func, *args, **kwargs):
        result = func(*args, **kwargs)
        return SimpleNamespace(result=lambda: result)

    monkeypatch.setattr(VIEW + "submit_with_retry", run_now)
    body = {
        "version_to_run": [version.template_version],
        "prompt_eval_config_ids": [str(binding.id)],
    }
    if run_index is not None:
        body["run_index"] = run_index
    url = f"/model-hub/prompt-templates/{prompt_template.id}/run-evals-on-multiple-versions/"
    response = auth_client.post(url, body, format="json")

    assert response.status_code == (200 if judged else 400), response.content
    assert seen == judged
