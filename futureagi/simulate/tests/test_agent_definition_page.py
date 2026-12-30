"""The Definition tab shows readable prompts and a flow entry; every other reader
of a stored agent gets the document exactly as it was read."""

import json

import pytest
from django.utils import timezone

from simulate.models import AgentDefinition, AgentVersion
from simulate.services.agent_definition_page import (
    agent_definition_answer,
    flow_entry,
    readable_prompt,
)
from simulate.services.agent_setup import (
    StoredAgentAnswer,
    store_agent,
    stored_agent,
    stored_agent_answer,
)
from simulate.services.harness_versioning.assembly import stored_agent_document
from simulate.tests.test_agent_setup_service import hosted_agent, source_agent

RAW_PROMPT = (
    '"You are a senior Billing & Revenue Operations specialist.\\n"'
    ' + _load_skill("refund-policy") + '
    '"\\nAlways check account status and 90-day credit limits before issuing credits."'
)
READABLE_PROMPT = (
    "You are a senior Billing & Revenue Operations specialist.\n"
    "[Skill: refund-policy]\n"
    "Always check account status and 90-day credit limits before issuing credits."
)


@pytest.fixture
def version(db, organization, workspace):
    definition = AgentDefinition.objects.create(
        agent_name="Harbor Hotels",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="SDK-provisioned text agent",
        organization=organization,
        workspace=workspace,
    )
    return definition.create_version(
        description="", commit_message="first", status="active"
    )


def _unit(unit_id, *transitions):
    return {"id": unit_id, "transitions": list(transitions)}


@pytest.mark.parametrize(
    "prompt",
    [
        RAW_PROMPT,
        '"You are billing.\\n" + SYSTEM_PROMPT',
        'BASE_PROMPT + "\\nBe brief."',
        'load_skill("refunds")',
    ],
)
def test_only_the_definition_page_gets_the_readable_prompt(version, prompt):
    agent = source_agent()
    agent["behaviour"][0]["instructions"] = prompt
    store_agent(agent_version_id=version.id, agent=agent, sdk_version="0.4.0")

    shown = agent_definition_answer(version).agent["behaviour"][0]["instructions"]
    assert shown == readable_prompt(prompt) != prompt

    assert stored_agent(version.id)["behaviour"][0]["instructions"] == prompt
    assert stored_agent_answer(version).agent["behaviour"][0]["instructions"] == prompt
    assert stored_agent_document(version.id) == (
        json.dumps(
            {
                "sdk_version": "0.4.0",
                "agent": {
                    **agent,
                    "extension": {
                        "framework": None,
                        "source": None,
                        "model_source": None,
                        "tool_binding": None,
                    },
                },
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    )
    row = AgentVersion.no_workspace_objects.get(id=version.id)
    assert row.description == prompt
    assert row.configuration_snapshot["description"] == prompt


def test_the_endpoint_serves_the_readable_prompt_and_the_entry(auth_client, version):
    agent = source_agent(
        behaviour=[
            {
                "id": "billing",
                "shape": "external",
                "instructions": RAW_PROMPT,
                "tools": [],
                "transitions": [],
            },
            {
                "id": "supervisor",
                "shape": "external",
                "instructions": None,
                "tools": ["get_booking"],
                "transitions": ["billing"],
            },
        ]
    )
    store_agent(agent_version_id=version.id, agent=agent, sdk_version="0.4.0")

    response = auth_client.get(
        f"/simulate/agent-definitions/{version.agent_definition_id}"
        f"/versions/{version.id}/agent/"
    )

    assert response.status_code == 200, response.content
    body = response.json()["agent"]
    assert [unit["instructions"] for unit in body["behaviour"]] == [
        READABLE_PROMPT,
        None,
    ]
    assert body["flow_entry"] == "supervisor"


def test_an_imported_agent_keeps_its_prompt_as_written(monkeypatch):
    agent = hosted_agent()
    agent["behaviour"][0]["instructions"] = RAW_PROMPT
    answer = StoredAgentAnswer(
        agent=agent, sdk_version="0.4.0", stored_at=timezone.now(), setup_stale=False
    )
    monkeypatch.setattr(
        "simulate.services.agent_definition_page.stored_agent_answer",
        lambda _version: answer,
    )

    shown = agent_definition_answer(AgentVersion()).agent

    assert shown["behaviour"][0]["instructions"] == RAW_PROMPT
    assert shown["flow_entry"] == "main"


@pytest.mark.parametrize(
    ("behaviour", "entry"),
    [
        pytest.param([], None, id="no agents"),
        pytest.param([_unit("billing")], "billing", id="one agent"),
        pytest.param(
            [_unit("a", "b"), _unit("b", "c"), _unit("c")], "a", id="chain of steps"
        ),
        pytest.param(
            [_unit("main", "a", "b"), _unit("a", "main"), _unit("b")],
            "main",
            id="main hands off to workers",
        ),
        pytest.param([_unit("main"), _unit("b")], "main", id="main without hand-offs"),
        pytest.param(
            [_unit("billing"), _unit("technical"), _unit("account")],
            None,
            id="workers whose supervisor was not read",
        ),
        pytest.param(
            [_unit("billing", "escalations"), _unit("escalations"), _unit("account")],
            None,
            id="one worker with one hand-off",
        ),
        pytest.param(
            [_unit("billing", "technical"), _unit("technical", "billing")],
            None,
            id="workers handing off to each other",
        ),
        pytest.param(
            [
                _unit("billing"),
                _unit("supervisor", "billing", "technical"),
                _unit("technical"),
            ],
            "supervisor",
            id="supervisor listed second",
        ),
        pytest.param(
            [
                _unit("concierge", "billing", "technical"),
                _unit("billing", "concierge"),
                _unit("technical", "concierge"),
            ],
            "concierge",
            id="only hub",
        ),
        pytest.param(
            [_unit("billing"), _unit("intake", "billing", "faq"), _unit("faq")],
            "intake",
            id="only source",
        ),
        pytest.param(
            [_unit("triage"), _unit("billing"), _unit("support_router")],
            None,
            id="two entry names and no hand-offs",
        ),
        pytest.param(
            [_unit("main", "ghost", "main", "a", "a"), _unit("b"), _unit("a")],
            "main",
            id="unknown, own and repeated hand-offs",
        ),
    ],
)
def test_flow_entry(behaviour, entry):
    assert flow_entry(behaviour) == entry


def test_readable_prompt_handles_multiline_adjacent_parenthesized_and_join():
    multiline_without_parens = (
        '"You are a senior Billing & Revenue Operations specialist.\\n"\n'
        '    "Handle invoices and refunds.\\n"\n'
        '    + _load_skill("refund-policy")\n'
        '    + "\\nAlways check account status."'
    )
    assert readable_prompt(multiline_without_parens) == (
        "You are a senior Billing & Revenue Operations specialist.\n"
        "Handle invoices and refunds.\n"
        "[Skill: refund-policy]\n"
        "Always check account status."
    )

    parenthesized = '(\n    "Line 1\\n"\n    "\\t- Rule 2"\n)'
    assert readable_prompt(parenthesized) == "Line 1\n\t- Rule 2"

    joined = '"\\n\\n".join(["Intro.", _load_skill("refund-policy"), "Outro."])'
    assert readable_prompt(joined) == "Intro.\n\n[Skill: refund-policy]\n\nOutro."


def test_readable_prompt_handles_long_concat_chain_and_deep_nesting_safely():
    long_chain = '"a" + ' * 1500 + '"b"'
    assert readable_prompt(long_chain) == "a" * 1500 + "b"

    deeply_nested = "(" * 2000 + '"a"' + ")" * 2000
    assert readable_prompt(deeply_nested) in ("a", deeply_nested)


@pytest.mark.parametrize(
    "prompt",
    [
        None,
        "",
        "   ",
        "You are a senior Billing specialist.\nAlways check account status.",
        '# Role\nHandle "refunds" + "credits".\nUse `status == "open"` + check `amount > 0`.',
        '"Always greet the customer warmly."',
        '"Refund" and "credit" requests need verification.',
        'Example: "a" + "b" returns "ab".',
        '{"role": "system", "content": "You help customers."}',
        "billing_agent",
        "1 + 2",
        "foo + bar",
        '"Unterminated\\n + _load_skill("refund-policy")',
    ],
)
def test_readable_prompt_leaves_normal_prompts_untouched(prompt):
    assert readable_prompt(prompt) == prompt
