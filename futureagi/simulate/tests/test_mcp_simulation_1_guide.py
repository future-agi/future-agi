"""Every JSON example in guide/simulation_1.yaml goes through the check its call meets:
an example the API refuses teaches the wrong call."""

import json
from pathlib import Path

import pytest
import yaml

import mcp_server
from mcp_server.generated_registry import registry
from simulate.serializers.harness_actors import (
    HarnessActorValidateSerializer,
    HarnessActorWriteSerializer,
)
from simulate.serializers.harness_job import (
    HarnessJobCreateSerializer,
    HarnessPreflightSerializer,
)
from simulate.serializers.requests.agent_connect import AgentConnectRequestSerializer
from simulate.serializers.requests.agent_definition import (
    AgentDefinitionCreateRequestSerializer,
    AgentDefinitionEditRequestSerializer,
    AgentDefinitionFilterSerializer,
)
from simulate.serializers.requests.agent_version import (
    AgentVersionChangeRequestSerializer,
)
from simulate.views.agent_code import PatchesQuerySerializer

GUIDE = yaml.safe_load(
    (Path(mcp_server.__file__).parent / "catalog/guide/simulation_1.yaml").read_text()
)
ID = "7b0f0a52-6a3c-4d3e-9a51-0f3e1a2b4c5d"
IDS = {"agent_id": ID, "version_id": ID, "environment_id": ID, "actor_id": "manager"}

CHAT_AGENT = {
    "agent_name": "Support",
    "agent_type": "text",
    "commit_message": "First version",
    "provider": "others",
    "websocket_url": "https://agent.example.com/v1/chat/completions",
    "description": "Answers refund questions.",
    "languages": ["en"],
}
# A registered agent, with the ids get_build_preflight gives.
REGISTERED = {
    "agent": {"connector": "auto"},
    "source": {"kind": "github", "repository": "acme/bot", "ref": "main"},
    "metadata": {"agent_definition_id": ID, "agent_version_id": ID},
    "artifacts": {"level": "full"},
}
HOSTED = {
    "agent": {
        "connector": "vapi",
        "mode": "connect_only",
        "config": {"assistant_id": "asst_1"},
    },
    "artifacts": {"level": "full"},
    "credential_values": {"VAPI_API_KEY": "key"},
}
# (serializer, a body the example is put into)
CALLS = {
    "list_agents": (AgentDefinitionFilterSerializer, {}),
    "create_agent": (AgentDefinitionCreateRequestSerializer, CHAT_AGENT),
    "update_agent": (AgentDefinitionEditRequestSerializer, {}),
    "connect_agent": (
        AgentConnectRequestSerializer,
        {"kind": "github", "repository": "acme/support-agent", "name": "Support"},
    ),
    "change_agent_version": (AgentVersionChangeRequestSerializer, {}),
    "get_agent_version_code_patches": (PatchesQuerySerializer, {}),
    "preflight_environment_build": (HarnessPreflightSerializer, HOSTED),
    "create_environment_build": (HarnessJobCreateSerializer, HOSTED),
    "validate_environment_actor": (
        HarnessActorValidateSerializer,
        {"op": "create", "changes": {"name": "Supervisor"}},
    ),
    "create_environment_actor": (
        HarnessActorWriteSerializer,
        {"changes": {"name": "Supervisor"}},
    ),
    "update_environment_actor": (
        HarnessActorWriteSerializer,
        {"changes": {"goal": "Approve"}},
    ),
}
KINDS = {
    "settings": "manual",
    "secret_values": "credentials",
    "remove_names": "credentials",
    "attach": "skills",
}
AGENTS_BY_KEY = {
    "RETELL_API_KEY": {"connector": "retell", "config": {"agent_id": "agent_1"}},
    "LIVEKIT_API_KEY": {
        "connector": "livekit",
        "config": {
            "agent_name": "support",
            "livekit_url": "wss://project.livekit.cloud",
            "target_system_prompt": "You answer refund questions.",
        },
    },
}


def _examples():
    decoder = json.JSONDecoder()
    for tool, words in GUIDE.items():
        texts = {"description": words["description"], **words.get("params", {})}
        for param, text in texts.items():
            at = 0
            while at < len(str(text)):
                try:
                    if text[at] not in "[{":
                        raise ValueError
                    example, at = decoder.raw_decode(text, at)
                except ValueError:
                    at += 1
                    continue
                yield tool, param, example


EXAMPLES = list(_examples())


def _body(tool, param, example):
    base = CALLS[tool][1]
    if tool.endswith("_environment_build"):
        if param == "description" or example == {"connector": "auto"}:
            return REGISTERED
        if param == "source":
            return {**REGISTERED, "source": example}
        if param == "metadata":
            return {**HOSTED, "metadata": example}
        if param == "browser":
            return {**REGISTERED, "browser": example}
        if param == "credential_values":
            key = next(iter(example))
            agent = AGENTS_BY_KEY.get(key, HOSTED["agent"])
            return {
                **HOSTED,
                "agent": {"mode": "connect_only", **agent},
                param: example,
            }
    if tool == "change_agent_version":
        return {"kind": KINDS[param], param: example}
    if param == "chat_transport":
        base = {**base, "websocket_url": "wss://agent.example.com/chat"}
    if param.startswith("changes."):
        return {"changes": {**base["changes"], param.split(".")[1]: example}}
    return {**base, param: example}


def _ids(example):
    return json.loads(json.dumps(example).replace("<uuid>", ID))


@pytest.mark.parametrize(
    ("tool", "param", "example"),
    EXAMPLES,
    ids=[f"{tool}-{param}" for tool, param, _ in EXAMPLES],
)
def test_an_example_is_accepted(tool, param, example):
    body = _body(tool, param, _ids(example))
    serializer = CALLS[tool][0](data=body)
    assert serializer.is_valid(), serializer.errors

    # What the MCP server checks before it calls the API.
    schema = registry.get(tool)
    required = schema.input_schema.get("required", [])
    needed = {name: IDS[name] for name in IDS if name in required}
    if "Idempotency-Key" in required:
        needed["Idempotency-Key"] = ID
    schema.validator.validate({**needed, **body})


def test_the_guide_has_examples_of_every_checked_tool():
    assert {tool for tool, _, _ in EXAMPLES} == set(CALLS)


@pytest.mark.parametrize(
    "agent, values",
    [
        ({"connector": "vapi", "config": {"assistant_id": "a"}}, {"VAPI_API_KEY": "k"}),
        ({"connector": "retell", "config": {"agent_id": "a"}}, {"RETELL_API_KEY": "k"}),
        (
            {"connector": "retell_chat", "config": {"agent_id": "a"}},
            {"RETELL_API_KEY": "k"},
        ),
        (
            AGENTS_BY_KEY["LIVEKIT_API_KEY"],
            {"LIVEKIT_API_KEY": "k", "LIVEKIT_API_SECRET": "s"},
        ),
        (
            {
                "connector": "phone",
                "config": {
                    "phone_number": "+14155550100",
                    "target_system_prompt": "You answer refund questions.",
                },
            },
            None,
        ),
        (
            {
                "connector": "http",
                "config": {
                    "url": "https://agent.example.com/v1/chat/completions",
                    "model": "gpt-4o-mini",
                },
            },
            None,
        ),
    ],
    ids=lambda one: one.get("connector") if isinstance(one, dict) else "",
)
def test_each_connector_takes_the_config_the_guide_names(agent, values):
    text = GUIDE["create_environment_build"]["params"]["agent.config"]
    assert all(name in text for name in agent["config"])
    body = {
        "agent": {**agent, "mode": "connect_only"},
        "artifacts": {"level": "full"},
        **({"credential_values": values} if values else {}),
    }
    for serializer in (HarnessPreflightSerializer, HarnessJobCreateSerializer):
        checked = serializer(data=body)
        assert checked.is_valid(), checked.errors


def test_an_actor_is_written_as_changes_alone():
    """The API wants exactly one of ``actor`` and ``changes``; the guide leaves one."""
    for tool in ("create_environment_actor", "update_environment_actor"):
        assert GUIDE[tool]["drop"] == ["actor"]
        assert GUIDE[tool]["require"] == ["changes"]
    assert not HarnessActorWriteSerializer(data={}).is_valid()
