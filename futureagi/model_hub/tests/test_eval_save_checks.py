"""What a new evaluation may hold, and what is refused with the reason."""

import uuid

import pytest

from model_hub.models.evals_metric import EvalTemplate

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

CREATE = "/model-hub/eval-templates/create-v2/"
RULE = "Never pass a text that names a competitor."


@pytest.fixture
def save(auth_client):
    def post(**fields):
        payload = {
            "name": f"polite-{uuid.uuid4().hex[:8]}",
            "eval_type": "llm",
            "instructions": "Is {{answer}} polite?",
            "model": "turing_large",
            "output_type": "pass_fail",
            **fields,
        }
        return auth_client.post(CREATE, payload, format="json")

    return post


@pytest.mark.parametrize("eval_type", ["llm", "agent"])
def test_criteria_that_only_test_a_variable_can_be_saved(save, eval_type):
    response = save(
        eval_type=eval_type,
        template_format="jinja",
        instructions="{% if escalated %}Pass.{% else %}Fail.{% endif %}",
    )

    assert response.status_code == 200, response.data
    template = EvalTemplate.objects.get(id=response.data["result"]["id"])
    assert template.config["required_keys"] == ["escalated"]


@pytest.mark.parametrize("template_format", ["jinja", "mustache"])
def test_criteria_without_any_variable_are_still_refused(save, template_format):
    response = save(template_format=template_format, instructions="Is it polite?")

    assert response.status_code == 400
    assert "at least one template variable" in str(response.data)


@pytest.mark.parametrize("role", ["system", "user"])
def test_an_agent_evaluation_refuses_a_rule_that_it_would_drop(save, role):
    """It was saved, and the judge never saw the rule."""
    messages = [{"role": role, "content": RULE}]

    response = save(eval_type="agent", messages=messages)

    assert response.status_code == 400
    assert "`instructions`" in str(response.data) and role in str(response.data)
    assert save(eval_type="llm", messages=messages).status_code == 200


def test_messages_that_say_nothing_new_are_no_reason_to_refuse(save):
    messages = [
        {"role": "system", "content": " Is {{answer}} polite?\n"},
        {"role": "user", "content": ""},
    ]

    for one in (messages, [], None):
        assert save(eval_type="agent", messages=one).status_code == 200


def test_an_agent_evaluation_refuses_the_rule_when_it_is_changed_too(save, auth_client):
    template = save(eval_type="agent").data["result"]["id"]
    url = f"/model-hub/eval-templates/{template}/update/"
    messages = [{"role": "system", "content": RULE}]

    refused = auth_client.put(url, {"messages": messages}, format="json")
    taken = auth_client.put(
        url,
        {"messages": messages, "instructions": f"{RULE} {{{{answer}}}}"},
        format="json",
    )

    assert refused.status_code == 400 and "`instructions`" in str(refused.data)
    assert taken.status_code == 200, taken.data
