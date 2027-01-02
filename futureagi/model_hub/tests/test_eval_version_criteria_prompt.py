"""A version saved with new criteria runs the prompt the editor shows.

The editor reads ``version.criteria``; the judge reads the prompt fields of
``config_snapshot``. A version created over the API with only ``criteria`` used
to keep the previous version's prompt in the snapshot.
"""

import uuid

import pytest

from evaluations.engine.instance import apply_version_overrides, prepare_eval_config
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.services.eval_template_as_of import (
    differing_graded_fields,
    template_as_of_version,
)

pytestmark = pytest.mark.django_db

OLD = "Pass when {{response}} is polite."
NEW = "Pass when {{answer}} cites {{source}}."


def _create(auth_client, eval_type="llm", **overrides):
    payload = {
        "name": f"criteria-prompt-{uuid.uuid4().hex[:8]}",
        "eval_type": eval_type,
        "instructions": OLD,
        "model": "turing_large",
        "output_type": "pass_fail",
        **overrides,
    }
    response = auth_client.post(
        "/model-hub/eval-templates/create-v2/", payload, format="json"
    )
    assert response.status_code == 200, response.data
    return response.data["result"]["id"]


def _save_version(auth_client, template_id, **body):
    response = auth_client.post(
        f"/model-hub/eval-templates/{template_id}/versions/create/",
        body,
        format="json",
    )
    assert response.status_code == 200, response.data
    return EvalTemplateVersion.objects.get(id=response.data["result"]["id"])


def _judge_config(version):
    """The prompt config the engine hands to the evaluator for ``version``."""
    template = template_as_of_version(
        EvalTemplate.objects.get(id=version.eval_template_id), version
    )
    config, criteria = prepare_eval_config(template, {}, model="turing_large")
    config, _ = apply_version_overrides(config, version, criteria)
    return config


@pytest.mark.parametrize("eval_type", ["llm", "agent"])
def test_criteria_only_version_runs_the_new_prompt(auth_client, eval_type):
    template_id = _create(auth_client, eval_type)
    first = EvalTemplateVersion.objects.get(eval_template_id=template_id)

    version = _save_version(auth_client, template_id, criteria=NEW)

    assert version.criteria == NEW
    assert version.config_snapshot["rule_prompt"] == NEW
    assert _judge_config(version)["rule_prompt"] == NEW
    assert OLD not in str(version.config_snapshot)
    assert version.config_snapshot["required_keys"] == ["answer", "source"]
    # The live row is the new default version, and the old version is intact.
    template = EvalTemplate.objects.get(id=template_id)
    assert differing_graded_fields(template, version) == []
    first.refresh_from_db()
    assert first.criteria == OLD
    assert _judge_config(first)["rule_prompt"] == OLD


def test_messages_that_mirror_the_old_prompt_follow_the_criteria(auth_client):
    """The editor stores the instructions as the system message too; the other
    turns are the author's own and stay."""
    turn = {"role": "user", "content": "Context: {{context}}"}
    template_id = _create(
        auth_client, messages=[{"role": "system", "content": OLD}, turn]
    )

    version = _save_version(auth_client, template_id, criteria=NEW)

    messages = [{"role": "system", "content": NEW}, turn]
    assert version.prompt_messages == messages
    assert version.config_snapshot["messages"] == messages
    assert version.config_snapshot["required_keys"] == ["answer", "context", "source"]
    judge = _judge_config(version)
    assert judge["system_prompt"] == NEW
    assert judge["rule_prompt"] == NEW
    assert judge["messages"] == messages


def test_messages_that_are_not_the_prompt_are_kept(auth_client):
    messages = [
        {"role": "system", "content": "You are a strict judge."},
        {"role": "user", "content": "{{response}}"},
    ]
    template_id = _create(auth_client, messages=messages)

    version = _save_version(auth_client, template_id, criteria=NEW)

    assert version.prompt_messages == messages
    judge = _judge_config(version)
    assert judge["system_prompt"] == "You are a strict judge."
    assert judge["rule_prompt"] == NEW


def test_context_roots_in_the_criteria_are_not_required_keys(auth_client):
    template_id = _create(auth_client, "agent")

    version = _save_version(
        auth_client, template_id, criteria="Judge {{trace.output}} for {{answer}}."
    )

    snapshot = version.config_snapshot
    assert snapshot["required_keys"] == ["answer"]
    assert snapshot["data_injection"] == {"trace_context": True}


def test_jinja_criteria_reads_its_own_variables(auth_client):
    template_id = _create(auth_client, template_format="jinja")

    version = _save_version(
        auth_client,
        template_id,
        criteria="{% if answer %}Judge {{ source | upper }}{% endif %}",
    )

    assert version.config_snapshot["required_keys"] == ["answer", "source"]


def test_repairs_a_version_saved_with_two_prompts(auth_client):
    """Saving the shown text again fixes an evaluator already out of step."""
    template_id = _create(auth_client)
    EvalTemplate.objects.filter(id=template_id).update(criteria=NEW)

    version = _save_version(auth_client, template_id, criteria=NEW)

    assert _judge_config(version)["rule_prompt"] == NEW


def test_an_explicit_rule_prompt_is_the_judges_prompt(auth_client):
    template_id = _create(auth_client)

    version = _save_version(
        auth_client,
        template_id,
        criteria="Short summary",
        config_snapshot={"rule_prompt": NEW},
    )

    assert version.criteria == "Short summary"
    assert _judge_config(version)["rule_prompt"] == NEW


def test_a_version_without_new_criteria_keeps_the_config(auth_client):
    template_id = _create(auth_client)
    before = EvalTemplate.objects.get(id=template_id).config

    version = _save_version(auth_client, template_id, model="turing_flash")

    assert version.config_snapshot == {**before, "model": "turing_flash"}


def test_code_eval_config_is_not_given_a_prompt(auth_client):
    code = "def evaluate(row):\n    return 1.0"
    template_id = _create(auth_client, "code", instructions="", code=code)

    version = _save_version(auth_client, template_id, criteria=code)

    assert "rule_prompt" not in version.config_snapshot
    assert version.config_snapshot["code"] == code


@pytest.mark.parametrize("name", ["trace", "session", "row", "span", "span.output"])
def test_llm_context_name_requires_an_agent(auth_client, name):
    response = auth_client.post(
        "/model-hub/eval-templates/create-v2/",
        {
            "name": "context-judge",
            "eval_type": "llm",
            "model": "turing_large",
            "output_type": "pass_fail",
            "instructions": "Judge {{" + name + "}}",
        },
        format="json",
    )
    assert response.status_code == 400
    assert "agent" in response.data["message"].lower()
    assert name.split(".")[0] in response.data["message"]
