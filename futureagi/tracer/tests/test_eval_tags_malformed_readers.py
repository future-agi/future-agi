"""A project version eval tag with an unset type or value must not break the
span eval panel, the span eval runner or the manual re-run."""

import json
import uuid

import pytest

from model_hub.models.choices import StatusType
from tracer.models.custom_eval_config import CustomEvalConfig

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

PANEL_URL = "/tracer/observation-span/retrieve_loading/"
RUN_URL = "/tracer/custom-eval-config/run_evaluation/"


def _span_tag(config, span):
    return {
        "type": "OBSERVATION_SPAN_TYPE",
        "value": span.observation_type,
        "custom_eval_config_id": str(config.id),
    }


@pytest.mark.parametrize(
    "malformed",
    [{"type": None}, {"value": None}, {"type": "TRACE_TYPE"}],
    ids=["type-unset", "value-unset", "other-type"],
)
def test_panel_lists_good_evals_next_to_a_malformed_tag(
    auth_client,
    observation_span,
    project_version,
    custom_eval_config,
    eval_template,
    malformed,
):
    other_config = CustomEvalConfig.objects.create(
        name="Malformed tag eval",
        project=custom_eval_config.project,
        eval_template=eval_template,
        config={},
        mapping={},
        filters={},
    )
    observation_span.project_version = project_version
    observation_span.save(update_fields=["project_version"])
    project_version.eval_tags = [
        {**_span_tag(other_config, observation_span), **malformed},
        _span_tag(custom_eval_config, observation_span),
    ]
    project_version.save(update_fields=["eval_tags"])

    response = auth_client.get(PANEL_URL, {"observation_span_id": observation_span.id})

    assert response.status_code == 200, response.data
    assert set(response.data["result"]["evals_metrics"]) == {
        f"{custom_eval_config.id}**{observation_span.id}"
    }


def test_runner_still_runs_evals_after_a_tag_with_no_value(
    mocker, observation_span, custom_eval_config
):
    from tracer.utils.eval import eval_observation_span_runner

    mocker.patch(
        "tracer.services.clickhouse.v2.eval_loader.get_observation_span",
        return_value=observation_span,
    )
    evaluate = mocker.patch("tracer.utils.eval.evaluate_observation_span")
    no_value = {
        "type": "OBSERVATION_SPAN_TYPE",
        "value": None,
        "custom_eval_config_id": str(uuid.uuid4()),
    }
    tags = [no_value, _span_tag(custom_eval_config, observation_span)]

    eval_observation_span_runner._original_func(observation_span.id, tags)

    evaluate.assert_called_once_with(
        observation_span.id,
        str(custom_eval_config.id),
        project_id=observation_span.project_id,
    )
    observation_span.refresh_from_db()
    assert observation_span.eval_status == StatusType.COMPLETED.value


def test_rerun_refuses_a_tag_with_no_value(
    auth_client, custom_eval_config, project_version
):
    project_version.eval_tags = [
        {
            "type": "OBSERVATION_SPAN_TYPE",
            "value": None,
            "custom_eval_config_id": str(custom_eval_config.id),
        }
    ]
    project_version.save(update_fields=["eval_tags"])

    response = auth_client.post(
        RUN_URL,
        {
            "custom_eval_config_id": str(custom_eval_config.id),
            "project_version_id": str(project_version.id),
        },
        format="json",
    )

    # Was a 500 from calling .lower() on the missing value.
    assert response.status_code == 400, response.content
    assert "not found in the project version" in json.dumps(response.json())
