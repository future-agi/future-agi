import copy
import sys
import types
import uuid

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext

from accounts.models.workspace import Workspace
from simulate.models import AgentDefinition, AgentVersion, ProviderCredentials
from simulate.models.agent_setup import (
    AgentBehaviourUnit,
    AgentTelephony,
    AgentTool,
    AgentVersionSetup,
)
from simulate.services import agent_setup as service
from simulate.services.agent_definition import sync_provider_credentials
from simulate.services.agent_setup import (
    AgentNotFound,
    AgentStoreError,
    agent_summary,
    clean_extracted_prompt,
    setup_outcome,
    store_agent,
    store_setup_failure,
    stored_agent,
    stored_agent_answer,
)
from simulate.services.types.agent_definition import ProviderCredentialsInput
from tfc.middleware.workspace_context import set_workspace_context

HASH_A = "sh1:" + "a" * 64
HASH_B = "sh1:" + "b" * 64


def source_agent(**overrides):
    agent = {
        "schema_version": "1.0",
        "type": "chat",
        "kind": "source",
        "name": "harbor_hotels",
        "provider_ref": None,
        "behaviour": [
            {
                "id": "main",
                "shape": "external",
                "instructions": "You are the booking assistant for Harbor Hotels.",
                "tools": ["get_booking"],
                "transitions": [],
            }
        ],
        "tools": [
            {
                "name": "get_booking",
                "description": "Look up a booking by its id.",
                "kind": "builtin",
                "parameters": {
                    "type": "object",
                    "properties": {"booking_id": {}},
                    "required": ["booking_id"],
                },
                "endpoint": None,
            }
        ],
        "model": None,
        "voice": None,
        "telephony": [],
        "supports": [],
        "direction_answer": None,
        "gaps": ["flow_not_described"],
        "instrumentation": "traceai",
        "extension": {"contract": {"agent": "harbor_hotels", "api_key": "[redacted]"}},
        "setup_hash": HASH_A,
    }
    agent.update(overrides)
    return agent


def hosted_agent(**overrides):
    agent = {
        "schema_version": "1.0",
        "type": "voice",
        "kind": "hosted",
        "name": "Support line",
        "provider_ref": {"provider": "vapi", "id": "asst_1", "version": "3"},
        "behaviour": [
            {
                "id": "main",
                "shape": "single_prompt",
                "instructions": "You are a support agent.",
                "tools": ["lookup_order", "search_kb"],
                "transitions": ["billing"],
            },
            {
                "id": "billing",
                "shape": "flow_node",
                "instructions": None,
                "tools": [],
                "transitions": [],
            },
        ],
        "tools": [
            {
                "name": "lookup_order",
                "description": "Find an order",
                "kind": "http",
                "parameters": {
                    "type": "object",
                    "properties": {"order_id": {"type": "string"}},
                },
                "endpoint": {"url": "https://tools.example.com/lookup"},
            },
            {
                "name": "search_kb",
                "description": None,
                "kind": "mcp",
                "parameters": None,
                "endpoint": None,
            },
        ],
        "model": {
            "provider": "openai",
            "name": "gpt-4o",
            "temperature": 0.3,
            "max_tokens": 250,
        },
        "voice": {
            "provider": "11labs",
            "voice_id": "marissa",
            "language": "en",
            "speed": 1.0,
        },
        "telephony": [
            {
                "number": "+15550100",
                "provider": "twilio",
                "direction_supported": ["inbound", "outbound"],
            },
            {"number": "+15550101", "provider": None, "direction_supported": []},
        ],
        "supports": ["inbound", "outbound"],
        "direction_answer": None,
        "gaps": [],
        "instrumentation": "none",
        "extension": {"assistant": {"name": "Support line"}},
        "setup_hash": HASH_A,
    }
    agent.update(overrides)
    return agent


class ProviderListNotPublished(Exception):
    pass


class ProviderListVersionNotFound(Exception):
    pass


@pytest.fixture
def provider_list(monkeypatch):
    module = types.ModuleType("simulate.services.provider_list")
    module.ProviderListNotPublished = ProviderListNotPublished
    module.ProviderListVersionNotFound = ProviderListVersionNotFound
    module.listed = {"vapi"}
    module.published = True
    module.calls = 0

    def read_provider_list(*, sdk_version=None):
        module.calls += 1
        if not module.published:
            raise ProviderListNotPublished("not published")
        return types.SimpleNamespace(
            providers={name: object() for name in module.listed}
        )

    module.read_provider_list = read_provider_list
    monkeypatch.setitem(sys.modules, "simulate.services.provider_list", module)
    return module


@pytest.fixture
def definition(db, organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="Harbor Hotels",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="SDK-provisioned text agent",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def version(definition):
    return definition.create_version(
        description="", commit_message="first", status="active"
    )


@pytest.fixture
def hosted_definition(db, organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="Support line",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        inbound=True,
        description="Support",
        provider="vapi",
        assistant_id="asst_1",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def hosted_version(hosted_definition):
    return hosted_definition.create_version(
        description="", commit_message="connect", status="active"
    )


def _rows():
    return (
        AgentVersionSetup.all_objects.count(),
        AgentBehaviourUnit.all_objects.count(),
        AgentTool.all_objects.count(),
        AgentTelephony.all_objects.count(),
    )


def _without_extension(agent):
    return {key: value for key, value in agent.items() if key != "extension"}


@pytest.mark.django_db
def test_source_agent_round_trips(version):
    agent = source_agent()

    assert (
        store_agent(agent_version_id=version.id, agent=agent, sdk_version="0.2.3")
        == "stored"
    )

    assert stored_agent(version.id, with_raw_setup=True) == agent
    assert stored_agent(version.id) == _without_extension(agent)


@pytest.mark.django_db
def test_the_page_sees_the_framework_and_folder_but_not_the_contract(version):
    from simulate.serializers.response.agent_setup import StoredAgentResponseSerializer

    agent = source_agent(
        extension={
            "contract": {"agent": "harbor_hotels", "api_key": "[redacted]"},
            "framework": {"name": "other", "version": None, "label": "Haystack"},
            "source": {"subfolder": "agents/harbor"},
        }
    )
    store_agent(agent_version_id=version.id, agent=agent, sdk_version="0.3.0")

    shown = StoredAgentResponseSerializer(stored_agent_answer(version)).data

    assert shown["agent"]["extension"] == {
        "framework": {"name": "other", "version": None, "label": "Haystack"},
        "source": {"subfolder": "agents/harbor"},
        "model_source": None,
        "tool_binding": None,
    }
    assert "contract" not in str(shown)
    assert "[redacted]" not in str(shown)


@pytest.mark.django_db
def test_a_document_read_before_frameworks_shows_neither(version):
    from simulate.serializers.response.agent_setup import StoredAgentResponseSerializer

    store_agent(agent_version_id=version.id, agent=source_agent(), sdk_version="0.2.3")

    shown = StoredAgentResponseSerializer(stored_agent_answer(version)).data

    assert shown["agent"]["extension"] == {
        "framework": None,
        "source": None,
        "model_source": None,
        "tool_binding": None,
    }


def _shown_model_source(version, part, **overrides):
    from simulate.serializers.response.agent_setup import StoredAgentResponseSerializer

    extension = {"contract": {"agent": "harbor_hotels"}}
    if part is not None:
        extension["model_source"] = part
    store_agent(
        agent_version_id=version.id,
        agent=source_agent(extension=extension, **overrides),
        sdk_version="0.4.0",
    )
    shown = StoredAgentResponseSerializer(stored_agent_answer(version)).data
    return shown["agent"]


@pytest.mark.django_db
def test_the_page_sees_the_setting_the_model_is_read_from(version):
    agent = _shown_model_source(
        version,
        {"setting": "ANTHROPIC_MODEL", "path": "agent.py", "line": 19},
        model={
            "name": "vertex_ai/gemini-3.7-flash",
            "provider": None,
            "temperature": None,
            "max_tokens": None,
        },
    )

    assert agent["extension"]["model_source"] == {
        "setting": "ANTHROPIC_MODEL",
        "path": "agent.py",
        "line": 19,
    }
    assert agent["model"]["name"] == "vertex_ai/gemini-3.7-flash"


@pytest.mark.django_db
def test_the_page_sees_a_setting_with_no_default_and_no_model(version):
    agent = _shown_model_source(version, {"setting": "OPENAI_MODEL"})

    assert agent["model"] is None
    assert agent["extension"]["model_source"] == {
        "setting": "OPENAI_MODEL",
        "path": None,
        "line": None,
    }


@pytest.mark.django_db
def test_the_page_sees_nothing_of_model_source_when_the_document_has_none(version):
    agent = _shown_model_source(version, None)

    assert agent["extension"]["model_source"] is None


@pytest.mark.parametrize(
    "part",
    [
        "ANTHROPIC_MODEL",
        ["ANTHROPIC_MODEL"],
        {},
        {"path": "agent.py", "line": 19},
        {"setting": None},
        {"setting": 7},
        {"setting": ""},
        {"setting": "1MODEL"},
        {"setting": "ANTHROPIC-MODEL"},
        {"setting": "ANTHROPIC MODEL"},
        {"setting": "MODEL\n"},
        {"setting": "MODÈLE"},
        {"setting": "$(id)"},
        {"setting": "A" * 256},
    ],
    ids=[
        "text",
        "list",
        "empty",
        "no_setting",
        "null_setting",
        "number_setting",
        "blank_setting",
        "starts_with_a_digit",
        "dash",
        "space",
        "newline",
        "not_ascii",
        "shell",
        "too_long",
    ],
)
@pytest.mark.django_db
def test_a_malformed_model_source_is_not_shown(version, part):
    agent = _shown_model_source(version, part)

    assert agent["extension"]["model_source"] is None


@pytest.mark.parametrize(
    "path, line",
    [
        (7, "19"),
        (["agent.py"], 19.0),
        ({"p": 1}, True),
        ("", -1),
        # The kit's "no line": not a line the page may print as path:0.
        ("", 0),
        (None, None),
    ],
)
@pytest.mark.django_db
def test_a_malformed_path_or_line_is_dropped_and_the_setting_kept(version, path, line):
    agent = _shown_model_source(
        version, {"setting": "_MODEL_2", "path": path, "line": line}
    )

    assert agent["extension"]["model_source"] == {
        "setting": "_MODEL_2",
        "path": None,
        "line": None,
    }


@pytest.mark.django_db
def test_only_the_three_model_source_fields_are_shown(version):
    agent = _shown_model_source(
        version,
        {
            "setting": "A" * 255,
            "path": "src/agent.py",
            "line": 1,
            "value": "claude-opus",
            "default": "secret",
        },
    )

    assert agent["extension"]["model_source"] == {
        "setting": "A" * 255,
        "path": "src/agent.py",
        "line": 1,
    }
    assert "claude-opus" not in str(agent)


@pytest.mark.django_db
def test_hosted_agent_with_every_column_round_trips(hosted_version, provider_list):
    agent = hosted_agent()

    assert (
        store_agent(
            agent_version_id=hosted_version.id, agent=agent, sdk_version="0.2.3"
        )
        == "stored"
    )

    assert stored_agent(hosted_version.id, with_raw_setup=True) == agent
    assert _rows() == (1, 2, 2, 2)


@pytest.mark.django_db
def test_an_imported_agent_shows_its_model_as_before(hosted_version, provider_list):
    from simulate.serializers.response.agent_setup import StoredAgentResponseSerializer

    store_agent(
        agent_version_id=hosted_version.id, agent=hosted_agent(), sdk_version="0.2.3"
    )

    shown = StoredAgentResponseSerializer(stored_agent_answer(hosted_version)).data

    assert shown["agent"]["model"] == hosted_agent()["model"]
    assert shown["agent"]["extension"]["model_source"] is None


@pytest.mark.django_db
def test_an_imported_agent_never_shows_a_model_source_it_was_stored_with(
    hosted_version, provider_list
):
    """Only an agent read from its code has a setting it reads its model from;
    the API gives none for any other kind, whatever the document holds."""
    from simulate.serializers.response.agent_setup import StoredAgentResponseSerializer

    store_agent(
        agent_version_id=hosted_version.id,
        agent=hosted_agent(
            extension={
                "model_source": {
                    "setting": "ANTHROPIC_MODEL",
                    "path": "agent.py",
                    "line": 19,
                }
            }
        ),
        sdk_version="0.2.3",
    )

    shown = StoredAgentResponseSerializer(stored_agent_answer(hosted_version)).data

    assert shown["agent"]["extension"]["model_source"] is None
    assert "ANTHROPIC_MODEL" not in str(shown)


@pytest.mark.django_db
def test_tool_binding_is_projected_and_filtered_for_source_agents(version):
    from simulate.serializers.response.agent_setup import StoredAgentResponseSerializer

    agent = source_agent(
        tools=[
            {
                "name": "verify_requester",
                "description": "Verify requester.",
                "kind": "builtin",
                "parameters": None,
                "endpoint": None,
            },
            {
                "name": "get_leave_balance",
                "description": "Get leave balance.",
                "kind": "builtin",
                "parameters": None,
                "endpoint": None,
            },
        ],
        behaviour=[
            {
                "id": "main",
                "shape": "external",
                "instructions": "Help employees.",
                "tools": ["verify_requester", "get_leave_balance"],
                "transitions": [],
            }
        ],
        extension={
            "contract": {"agent": "hr_desk"},
            "tool_binding": {
                "tools": [
                    {
                        "name": "verify_requester",
                        "binding": "factory_created",
                        "path": "src/tools.ts",
                        "line": 12,
                        "secret_extra": "dropped",
                    },
                    {
                        "name": "get_leave_balance",
                        "binding": "bound",
                        "path": "../etc/passwd",
                        "line": 2_000_000,
                    },
                    {
                        "name": "unknown_tool",
                        "binding": "factory_created",
                        "path": "src/tools.ts",
                        "line": 99,
                    },
                    {
                        "name": "verify_requester",
                        "binding": "not_a_real_code",
                        "path": "src/tools.ts",
                        "line": 50,
                    },
                ]
            },
        },
    )
    assert (
        store_agent(agent_version_id=version.id, agent=agent, sdk_version="0.4.0")
        == "stored"
    )

    shown = StoredAgentResponseSerializer(stored_agent_answer(version)).data
    assert shown["agent"]["extension"]["tool_binding"] == {
        "tools": [
            {
                "name": "verify_requester",
                "binding": "factory_created",
                "path": "src/tools.ts",
                "line": 12,
            },
            {
                "name": "get_leave_balance",
                "binding": "bound",
                "path": None,
                "line": None,
            },
        ]
    }
    assert "secret_extra" not in str(shown)


@pytest.mark.django_db
def test_tool_binding_is_null_when_absent_malformed_or_not_from_source(
    version, hosted_version, provider_list
):
    from simulate.serializers.response.agent_setup import StoredAgentResponseSerializer

    # Absent on source agent
    store_agent(agent_version_id=version.id, agent=source_agent(), sdk_version="0.4.0")
    shown = StoredAgentResponseSerializer(stored_agent_answer(version)).data
    assert shown["agent"]["extension"]["tool_binding"] is None

    # Present on hosted agent -> never shown
    store_agent(
        agent_version_id=hosted_version.id,
        agent=hosted_agent(
            extension={
                "tool_binding": {
                    "tools": [
                        {
                            "name": "lookup_order",
                            "binding": "factory_created",
                            "path": "src/tools.ts",
                            "line": 12,
                        }
                    ]
                }
            }
        ),
        sdk_version="0.4.0",
    )
    shown_hosted = StoredAgentResponseSerializer(
        stored_agent_answer(hosted_version)
    ).data
    assert shown_hosted["agent"]["extension"]["tool_binding"] is None


@pytest.mark.django_db
def test_an_older_guest_without_instrumentation_is_stored_as_none(version):
    agent = source_agent()
    agent.pop("instrumentation")

    store_agent(agent_version_id=version.id, agent=agent, sdk_version="0.2.3")

    assert stored_agent(version.id)["instrumentation"] == "none"


def _invalid(mutate):
    agent = source_agent()
    mutate(agent)
    return agent


SHAPE_REFUSALS = {
    "unknown_top_level_key": lambda a: a.update(owner="me"),
    "unknown_nested_key": lambda a: a["behaviour"][0].update(owner="me"),
    "missing_field": lambda a: a.pop("gaps"),
    "source_with_provider_ref": lambda a: a.update(
        provider_ref={"provider": "vapi", "id": "x"}
    ),
    "hosted_without_provider_ref": lambda a: a.update(kind="hosted"),
    "empty_behaviour": lambda a: a.update(behaviour=[]),
    "repeated_unit_id": lambda a: a["behaviour"].append(
        copy.deepcopy(a["behaviour"][0])
    ),
    "unit_id_pattern": lambda a: a["behaviour"][0].update(id="Main Unit"),
    "unit_tool_unknown": lambda a: a["behaviour"][0]["tools"].append("nope"),
    "unknown_type": lambda a: a.update(type="email"),
    "unknown_kind": lambda a: a.update(kind="robot"),
    "unknown_shape": lambda a: a["behaviour"][0].update(shape="loop"),
    "unknown_tool_kind": lambda a: a["tools"][0].update(kind="grpc"),
    "unknown_gap": lambda a: a.update(gaps=["unknown"]),
    "unknown_instrumentation": lambda a: a.update(instrumentation="langfuse"),
    "supports_unsorted": lambda a: a.update(supports=["outbound", "inbound"]),
    "supports_repeated": lambda a: a.update(supports=["inbound", "inbound"]),
    "schema_version": lambda a: a.update(schema_version="2.0"),
    "setup_hash_format": lambda a: a.update(setup_hash="sh1:xyz"),
    "setup_hash_trailing_newline": lambda a: a.update(setup_hash=HASH_A + "\n"),
    "name_too_long": lambda a: a.update(name="x" * 256),
    "parameters_not_object": lambda a: a["tools"][0].update(parameters=[1]),
    "boolean_as_number": lambda a: a.update(model={"name": "m", "temperature": True}),
    "extension_not_object": lambda a: a.update(extension=[]),
    "max_tokens_over_the_column": lambda a: a.update(
        model={"name": "m", "max_tokens": 2**31}
    ),
    "max_tokens_below_the_column": lambda a: a.update(
        model={"name": "m", "max_tokens": -(2**31) - 1}
    ),
    "nul_in_instructions": lambda a: a["behaviour"][0].update(instructions="a\x00b"),
    "nul_in_name": lambda a: a.update(name="a\x00b"),
    "nul_in_tool_description": lambda a: a["tools"][0].update(description="a\x00b"),
    "nul_in_extension_value": lambda a: a["extension"].update(note="a\x00b"),
    "nul_in_extension_key": lambda a: a["extension"].update({"a\x00b": 1}),
    "nul_after_an_escaped_backslash": lambda a: a["extension"].update(note="\\\x00"),
}


@pytest.mark.django_db
@pytest.mark.parametrize("mutate", SHAPE_REFUSALS.values(), ids=SHAPE_REFUSALS.keys())
def test_store_repeats_the_sdk_shape_checks(version, provider_list, mutate):
    with pytest.raises(AgentStoreError) as raised:
        store_agent(
            agent_version_id=version.id, agent=_invalid(mutate), sdk_version="0.2.3"
        )

    assert raised.value.code == "agent_invalid"
    assert _rows() == (0, 0, 0, 0)
    assert provider_list.calls == 0


@pytest.mark.django_db
def test_store_accepts_the_text_backslash_u0000_and_the_largest_column_int(version):
    agent = source_agent(model={"name": "m", "max_tokens": 2**31 - 1})
    agent["extension"]["note"] = "\\u0000 is only text here"

    outcome = store_agent(agent_version_id=version.id, agent=agent, sdk_version="0.2.3")

    assert outcome == "stored"


@pytest.mark.django_db
@pytest.mark.parametrize("sdk_version", ["", "x" * 33, 3])
def test_store_refuses_a_bad_sdk_version(version, sdk_version):
    with pytest.raises(AgentStoreError) as raised:
        store_agent(
            agent_version_id=version.id, agent=source_agent(), sdk_version=sdk_version
        )

    assert raised.value.code == "agent_invalid"


@pytest.mark.django_db
def test_store_accepts_null_parameters_null_model_and_extension_keys_of_its_own(
    version,
):
    agent = source_agent()
    agent["tools"][0]["parameters"] = None
    agent["extension"] = {"contract": {"anything": {"nested": [1, 2]}}, "extra": True}

    assert (
        store_agent(agent_version_id=version.id, agent=agent, sdk_version="0.2.3")
        == "stored"
    )


@pytest.mark.django_db
def test_store_rejects_in_order(version, monkeypatch):
    monkeypatch.setattr(service, "AGENT_MAX_BYTES", 10)
    with pytest.raises(AgentStoreError) as raised:
        store_agent(
            agent_version_id=uuid.uuid4(),
            agent=_invalid(lambda a: a.update(type="x")),
            sdk_version="0.2.3",
        )
    assert raised.value.code == "agent_too_large"

    monkeypatch.setattr(service, "AGENT_MAX_BYTES", 1_048_576)
    with pytest.raises(AgentStoreError) as raised:
        store_agent(
            agent_version_id=uuid.uuid4(),
            agent=_invalid(lambda a: a.update(type="x")),
            sdk_version="0.2.3",
        )
    assert raised.value.code == "agent_version_not_found"

    with pytest.raises(AgentStoreError) as raised:
        store_agent(
            agent_version_id=version.id, agent=float("nan"), sdk_version="0.2.3"
        )
    assert raised.value.code == "agent_invalid"
    assert _rows() == (0, 0, 0, 0)


@pytest.mark.django_db
def test_store_refuses_a_deleted_version(version):
    version.delete()

    with pytest.raises(AgentStoreError) as raised:
        store_agent(
            agent_version_id=version.id, agent=source_agent(), sdk_version="0.2.3"
        )

    assert raised.value.code == "agent_version_not_found"


@pytest.mark.django_db
def test_source_agent_never_reads_the_provider_list(version, monkeypatch):
    monkeypatch.delitem(sys.modules, "simulate.services.provider_list", raising=False)

    assert (
        store_agent(
            agent_version_id=version.id, agent=source_agent(), sdk_version="0.2.3"
        )
        == "stored"
    )


@pytest.mark.django_db
def test_hosted_agent_needs_a_published_provider_list(hosted_version, provider_list):
    provider_list.published = False

    with pytest.raises(AgentStoreError) as raised:
        store_agent(
            agent_version_id=hosted_version.id,
            agent=hosted_agent(),
            sdk_version="0.2.3",
        )

    assert raised.value.code == "agent_schema_unavailable"
    assert _rows() == (0, 0, 0, 0)


@pytest.mark.django_db
def test_hosted_agent_needs_a_listed_provider(hosted_version, provider_list):
    provider_list.listed = {"retell"}

    with pytest.raises(AgentStoreError) as raised:
        store_agent(
            agent_version_id=hosted_version.id,
            agent=hosted_agent(),
            sdk_version="0.2.3",
        )

    assert raised.value.code == "provider_not_listed"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("assistant_id", "outcome"), [("asst_other", "refused"), ("asst_1", "stored")]
)
def test_hosted_agent_must_match_the_versions_credential_row(
    hosted_version, provider_list, assistant_id, outcome
):
    ProviderCredentials.objects.create(
        agent_version=hosted_version,
        provider_type="vapi",
        api_key="sk-test",
        assistant_id=assistant_id,
    )

    if outcome == "stored":
        assert (
            store_agent(
                agent_version_id=hosted_version.id,
                agent=hosted_agent(),
                sdk_version="0.2.3",
            )
            == "stored"
        )
        return
    with pytest.raises(AgentStoreError) as raised:
        store_agent(
            agent_version_id=hosted_version.id,
            agent=hosted_agent(),
            sdk_version="0.2.3",
        )
    assert raised.value.code == "provider_ref_mismatch"


@pytest.mark.django_db
def test_first_outcome_wins(version):
    store_agent(agent_version_id=version.id, agent=source_agent(), sdk_version="0.2.3")

    assert (
        store_agent(
            agent_version_id=version.id, agent=source_agent(), sdk_version="0.2.3"
        )
        == "unchanged"
    )
    with pytest.raises(AgentStoreError) as raised:
        store_agent(
            agent_version_id=version.id,
            agent=source_agent(setup_hash=HASH_B),
            sdk_version="0.2.3",
        )
    assert raised.value.code == "setup_outcome_already_stored"
    assert (
        store_setup_failure(
            agent_version_id=version.id, code="invalid_key", message="x"
        )
        == "ignored"
    )
    assert _rows()[0] == 1


@pytest.mark.django_db
def test_a_failed_outcome_also_wins(version):
    assert (
        store_setup_failure(
            agent_version_id=version.id, code="invalid_key", message="m" * 3000
        )
        == "failed"
    )

    with pytest.raises(AgentStoreError) as raised:
        store_agent(
            agent_version_id=version.id, agent=source_agent(), sdk_version="0.2.3"
        )

    assert raised.value.code == "setup_outcome_already_stored"
    outcome = setup_outcome(version.id)
    assert (outcome.status, outcome.failure_code, len(outcome.failure_message)) == (
        "failed",
        "invalid_key",
        2000,
    )


@pytest.mark.django_db
def test_setup_outcome_and_stored_agent_without_a_row(version):
    assert setup_outcome(version.id) is None
    assert stored_agent(version.id) is None

    store_agent(agent_version_id=version.id, agent=source_agent(), sdk_version="0.2.3")

    outcome = setup_outcome(version.id)
    assert (outcome.status, outcome.failure_code, outcome.failure_message) == (
        "stored",
        "",
        "",
    )


@pytest.mark.django_db
def test_stored_agent_hides_a_stale_hosted_agent(
    hosted_definition, hosted_version, provider_list
):
    store_agent(
        agent_version_id=hosted_version.id, agent=hosted_agent(), sdk_version="0.2.3"
    )
    AgentDefinition.objects.filter(id=hosted_definition.id).update(
        assistant_id="asst_new"
    )

    assert stored_agent(hosted_version.id) is None
    assert (
        stored_agent(hosted_version.id, include_stale=True)["provider_ref"]["id"]
        == "asst_1"
    )


@pytest.mark.django_db
def test_the_endpoint_shows_a_stale_hosted_agent(
    auth_client, hosted_definition, hosted_version, provider_list
):
    store_agent(
        agent_version_id=hosted_version.id, agent=hosted_agent(), sdk_version="0.2.3"
    )
    AgentDefinition.objects.filter(id=hosted_definition.id).update(
        assistant_id="asst_new"
    )

    response = auth_client.get(
        f"/simulate/agent-definitions/{hosted_definition.id}/versions/{hosted_version.id}/agent/"
    )

    assert response.status_code == 200
    body = response.json()
    assert body["setup_stale"] is True
    assert body["agent"]["provider_ref"]["id"] == "asst_1"


@pytest.mark.django_db
def test_a_source_agent_is_never_stale(definition, version):
    store_agent(agent_version_id=version.id, agent=source_agent(), sdk_version="0.2.3")
    AgentDefinition.objects.filter(id=definition.id).update(
        provider="livekit", assistant_id="x"
    )

    assert stored_agent(version.id) is not None
    assert agent_summary(definition.id).setup_stale is False


@pytest.mark.django_db
def test_summary_of_a_stored_source_agent(definition, version):
    AgentDefinition.objects.filter(id=definition.id).update(provider="livekit")
    store_agent(agent_version_id=version.id, agent=source_agent(), sdk_version="0.2.3")

    summary = agent_summary(definition.id)

    assert summary.agent_stored is True
    assert (summary.kind, summary.type, summary.instrumentation) == (
        "source",
        "chat",
        "traceai",
    )
    assert (summary.unit_ids, summary.setup_hash) == (("main",), HASH_A)
    assert (summary.provider, summary.provider_agent_id) == ("livekit", "")
    assert summary.agent_version_id == version.id


@pytest.mark.django_db
def test_summary_of_a_legacy_agent(definition, version):
    summary = agent_summary(definition.id)

    assert summary.agent_stored is False
    assert (summary.kind, summary.instrumentation, summary.setup_hash) == (
        None,
        "none",
        None,
    )
    assert (summary.type, summary.unit_ids) == ("chat", ("main",))
    assert summary.missing == ("provider", "provider_agent_id", "credential")


@pytest.mark.django_db
def test_summary_of_a_failed_row_is_legacy(definition, version):
    store_setup_failure(agent_version_id=version.id, code="invalid_key", message="x")

    summary = agent_summary(definition.id)

    assert (summary.agent_stored, summary.kind) == (False, None)


@pytest.mark.django_db
def test_summary_falls_back_to_the_newest_stored_row(definition, version):
    store_agent(agent_version_id=version.id, agent=source_agent(), sdk_version="0.2.3")
    newer = definition.create_version(
        description="", commit_message="second", status="active"
    )

    summary = agent_summary(definition.id)

    assert summary.agent_version_id == newer.id
    assert (summary.agent_stored, summary.setup_hash) == (True, HASH_A)


@pytest.mark.django_db
def test_summary_prefers_the_newest_of_two_stored_rows(definition, version):
    store_agent(agent_version_id=version.id, agent=source_agent(), sdk_version="0.2.3")
    newer = definition.create_version(
        description="", commit_message="second", status="active"
    )
    store_agent(
        agent_version_id=newer.id,
        agent=source_agent(setup_hash=HASH_B),
        sdk_version="0.2.3",
    )

    summary = agent_summary(definition.id)

    assert (summary.agent_version_id, summary.setup_hash) == (newer.id, HASH_B)


@pytest.mark.django_db
def test_summary_ignores_the_row_of_a_deleted_version(definition, version):
    store_agent(agent_version_id=version.id, agent=source_agent(), sdk_version="0.2.3")
    definition.create_version(description="", commit_message="second", status="active")
    version.delete()

    assert agent_summary(definition.id).agent_stored is False


@pytest.mark.django_db
def test_summary_of_a_stale_hosted_agent(
    hosted_definition, hosted_version, provider_list
):
    store_agent(
        agent_version_id=hosted_version.id, agent=hosted_agent(), sdk_version="0.2.3"
    )
    AgentDefinition.objects.filter(id=hosted_definition.id).update(
        assistant_id="asst_new"
    )

    summary = agent_summary(hosted_definition.id)

    assert (summary.agent_stored, summary.setup_stale, summary.kind) == (
        False,
        True,
        None,
    )
    assert summary.provider_agent_id == "asst_new"


@pytest.mark.django_db
def test_summary_finds_the_active_versions_key(hosted_definition, hosted_version):
    credential = ProviderCredentials.objects.create(
        agent_version=hosted_version,
        provider_type="vapi",
        api_key="sk-test",
        assistant_id="asst_1",
    )

    summary = agent_summary(hosted_definition.id)

    assert (summary.credential_id, summary.key_present, summary.missing) == (
        credential.id,
        True,
        (),
    )


@pytest.mark.django_db
def test_summary_ignores_a_key_of_another_provider_type(
    hosted_definition, hosted_version
):
    ProviderCredentials.objects.create(
        agent_version=hosted_version,
        provider_type="retell",
        api_key="sk-other",
        assistant_id="asst_1",
    )

    summary = agent_summary(hosted_definition.id)

    assert (summary.credential_id, summary.key_present) == (None, False)
    assert "credential" in summary.missing


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("provider", "credential_type"),
    [
        ("retell", "retell"),
        ("livekit", "livekit"),
        ("livekit_bridge", "livekit"),
        ("anything_else", "vapi"),
    ],
)
def test_summary_looks_up_the_credential_type_of_each_provider(
    hosted_definition, hosted_version, provider, credential_type
):
    AgentDefinition.objects.filter(id=hosted_definition.id).update(provider=provider)
    credential = ProviderCredentials.objects.create(
        agent_version=hosted_version,
        provider_type=credential_type,
        api_key="sk-test",
        assistant_id="asst_1",
    )

    assert agent_summary(hosted_definition.id).credential_id == credential.id


@pytest.mark.django_db
def test_summary_pins_the_active_versions_key_over_a_newer_versions(
    hosted_definition, hosted_version
):
    active_key = ProviderCredentials.objects.create(
        agent_version=hosted_version,
        provider_type="vapi",
        api_key="sk-active",
        assistant_id="asst_1",
    )
    newer = hosted_definition.create_version(
        description="", commit_message="draft", status="draft"
    )
    ProviderCredentials.objects.create(
        agent_version=newer,
        provider_type="vapi",
        api_key="sk-newer",
        assistant_id="asst_1",
    )

    assert agent_summary(hosted_definition.id).credential_id == active_key.id


@pytest.mark.django_db
def test_summary_counts_a_plain_column_key(hosted_definition, hosted_version):
    AgentDefinition.objects.filter(id=hosted_definition.id).update(api_key="sk-plain")

    summary = agent_summary(hosted_definition.id)

    assert (summary.credential_id, summary.key_present) == (None, True)


@pytest.mark.django_db
def test_summary_of_an_unknown_definition():
    with pytest.raises(AgentNotFound):
        agent_summary(uuid.uuid4())


@pytest.mark.django_db
def test_summary_reads_in_at_most_ten_queries_and_writes_nothing(definition, version):
    store_agent(agent_version_id=version.id, agent=source_agent(), sdk_version="0.2.3")

    with CaptureQueriesContext(connection) as queries:
        agent_summary(definition.id, agent_version_id=version.id)

    assert len(queries) <= 10
    assert not any(
        query["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        for query in queries
    )


@pytest.mark.django_db
def test_store_logs_the_outcome_without_the_document(version):
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        store_agent(
            agent_version_id=version.id, agent=source_agent(), sdk_version="0.2.3"
        )
        with pytest.raises(AgentStoreError):
            store_agent(
                agent_version_id=version.id,
                agent=source_agent(setup_hash=HASH_B),
                sdk_version="0.2.3",
            )

    events = [entry["event"] for entry in logs]
    assert events == ["agent_setup_stored", "agent_setup_rejected"]
    assert all(
        "harbor_hotels" not in str(entry) and "booking assistant" not in str(entry)
        for entry in logs
    )


@pytest.mark.django_db
def test_versions_keep_no_part_of_the_agent_but_a_blank_prompt(version):
    snapshot = copy.deepcopy(
        AgentVersion.objects.get(id=version.id).configuration_snapshot
    )

    store_agent(agent_version_id=version.id, agent=source_agent(), sdk_version="0.2.3")

    assert AgentVersion.objects.get(id=version.id).configuration_snapshot == {
        **snapshot,
        "description": "You are the booking assistant for Harbor Hotels.",
    }


@pytest.fixture
def miss_next_read(monkeypatch):
    """Makes the next existence read miss, as it would for a writer that read just before the other one inserted."""
    real = AgentVersionSetup.all_objects
    state = {"armed": False}

    class Manager:
        def filter(self, *args, **kwargs):
            if state["armed"]:
                state["armed"] = False
                return real.none()
            return real.filter(*args, **kwargs)

        def __getattr__(self, name):
            return getattr(real, name)

    monkeypatch.setattr(AgentVersionSetup, "all_objects", Manager())

    def arm():
        state["armed"] = True

    return arm


@pytest.mark.django_db
def test_concurrent_store_one_row(definition, version, miss_next_read):
    other = definition.create_version(
        description="", commit_message="second", status="draft"
    )
    with transaction.atomic():
        assert (
            store_agent(
                agent_version_id=version.id, agent=source_agent(), sdk_version="0.2.3"
            )
            == "stored"
        )

        miss_next_read()
        with pytest.raises(AgentStoreError) as raised:
            store_agent(
                agent_version_id=version.id,
                agent=source_agent(setup_hash=HASH_B),
                sdk_version="0.2.3",
            )

        assert raised.value.code == "setup_outcome_already_stored"
        assert (
            store_setup_failure(
                agent_version_id=other.id, code="invalid_key", message="x"
            )
            == "failed"
        )

    assert AgentVersionSetup.all_objects.filter(agent_version=version).count() == 1
    assert AgentVersionSetup.all_objects.get(agent_version=version).setup_hash == HASH_A


@pytest.mark.django_db
def test_concurrent_store_of_the_same_agent_is_unchanged(version, miss_next_read):
    with transaction.atomic():
        store_agent(
            agent_version_id=version.id, agent=source_agent(), sdk_version="0.2.3"
        )

        miss_next_read()
        outcome = store_agent(
            agent_version_id=version.id, agent=source_agent(), sdk_version="0.2.3"
        )

    assert outcome == "unchanged"
    assert AgentVersionSetup.all_objects.filter(agent_version=version).count() == 1


@pytest.mark.django_db
def test_concurrent_failure_after_a_store_is_ignored(version, miss_next_read):
    with transaction.atomic():
        store_agent(
            agent_version_id=version.id, agent=source_agent(), sdk_version="0.2.3"
        )

        miss_next_read()
        outcome = store_setup_failure(
            agent_version_id=version.id, code="invalid_key", message="x"
        )

        assert outcome == "ignored"
        assert setup_outcome(version.id).status == "stored"

    assert AgentVersionSetup.all_objects.filter(agent_version=version).count() == 1


def _unit_agent(unit_id, setup_hash):
    agent = source_agent(setup_hash=setup_hash)
    agent["behaviour"] = [
        {
            "id": unit_id,
            "shape": "external",
            "instructions": "x",
            "tools": [],
            "transitions": [],
        }
    ]
    agent["tools"] = []
    return agent


def _archive(version):
    AgentVersion.no_workspace_objects.filter(id=version.id).update(status="archived")


@pytest.mark.django_db
def test_summary_pinned_version(definition, version):
    store_agent(
        agent_version_id=version.id,
        agent=_unit_agent("older", HASH_A),
        sdk_version="0.2.3",
    )
    newer = definition.create_version(
        description="", commit_message="second", status="active"
    )
    store_agent(
        agent_version_id=newer.id,
        agent=_unit_agent("newer", HASH_B),
        sdk_version="0.2.3",
    )

    pinned = agent_summary(definition.id, agent_version_id=version.id)
    unpinned = agent_summary(definition.id)

    assert (pinned.agent_version_id, pinned.unit_ids, pinned.setup_hash) == (
        version.id,
        ("older",),
        HASH_A,
    )
    assert (unpinned.agent_version_id, unpinned.unit_ids, unpinned.setup_hash) == (
        newer.id,
        ("newer",),
        HASH_B,
    )


@pytest.mark.django_db
def test_summary_pinned_version_with_nothing_stored_reads_no_other_row(
    definition, version
):
    store_agent(
        agent_version_id=version.id,
        agent=_unit_agent("older", HASH_A),
        sdk_version="0.2.3",
    )
    newer = definition.create_version(
        description="", commit_message="second", status="active"
    )

    pinned = agent_summary(definition.id, agent_version_id=newer.id)
    unpinned = agent_summary(definition.id)

    assert (pinned.agent_version_id, pinned.agent_stored, pinned.setup_hash) == (
        newer.id,
        False,
        None,
    )
    assert (pinned.kind, pinned.instrumentation, pinned.unit_ids) == (
        None,
        "none",
        ("main",),
    )
    assert (unpinned.agent_version_id, unpinned.agent_stored, unpinned.setup_hash) == (
        newer.id,
        True,
        HASH_A,
    )


@pytest.mark.django_db
def test_summary_pinned_deleted_version_falls_back(definition, version):
    store_agent(
        agent_version_id=version.id,
        agent=_unit_agent("older", HASH_A),
        sdk_version="0.2.3",
    )
    newer = definition.create_version(
        description="", commit_message="second", status="active"
    )
    store_agent(
        agent_version_id=newer.id,
        agent=_unit_agent("newer", HASH_B),
        sdk_version="0.2.3",
    )
    version.delete()

    summary = agent_summary(definition.id, agent_version_id=version.id)

    assert (summary.agent_version_id, summary.unit_ids, summary.setup_hash) == (
        newer.id,
        ("newer",),
        HASH_B,
    )


@pytest.mark.django_db
def test_summary_newest_stored_row_wins_unpinned(definition, version):
    store_agent(
        agent_version_id=version.id,
        agent=_unit_agent("older", HASH_A),
        sdk_version="0.2.3",
    )
    newer = definition.create_version(
        description="", commit_message="second", status="active"
    )
    store_agent(
        agent_version_id=newer.id,
        agent=_unit_agent("newer", HASH_B),
        sdk_version="0.2.3",
    )
    _archive(newer)

    summary = agent_summary(definition.id)

    assert summary.agent_version_id == version.id
    assert (summary.unit_ids, summary.setup_hash) == (("newer",), HASH_B)


@pytest.mark.django_db
def test_summary_pinned_version_uses_the_active_key(hosted_definition, hosted_version):
    pinned_key = ProviderCredentials.objects.create(
        agent_version=hosted_version,
        provider_type="vapi",
        api_key="sk-old",
        assistant_id="asst_1",
    )
    _archive(hosted_version)
    active = hosted_definition.create_version(
        description="", commit_message="corrected key", status="active"
    )
    active_key = ProviderCredentials.objects.create(
        agent_version=active,
        provider_type="vapi",
        api_key="sk-corrected",
        assistant_id="asst_1",
    )

    summary = agent_summary(hosted_definition.id, agent_version_id=hosted_version.id)

    assert summary.agent_version_id == hosted_version.id
    assert summary.credential_id == active_key.id
    assert summary.credential_id != pinned_key.id


LEGACY_PROVIDER_WORDS = [
    "vapi",
    "eleven_labs",
    "retell",
    "livekit",
    "others",
    "bland",
    "twilio",
    "livekit_bridge",
    "Vapi",
    "",
]


@pytest.mark.django_db
@pytest.mark.parametrize("word", LEGACY_PROVIDER_WORDS)
def test_legacy_type_equals_sync_provider_credentials(definition, version, word):
    AgentDefinition.objects.filter(id=definition.id).update(provider=word)

    sync_provider_credentials(
        version,
        ProviderCredentialsInput(
            provider=word,
            api_key="sk-test",
            assistant_id="asst_1",
            livekit_api_key="sk-test",
            provider_was_provided=True,
        ),
    )

    stored = ProviderCredentials.objects.get(agent_version=version)
    assert stored.provider_type == service.LEGACY_TYPE.get(word, "vapi")
    assert agent_summary(definition.id).credential_id == stored.id


@pytest.mark.django_db
def test_summary_ignores_workspace_context(organization, user, provider_list):
    home, elsewhere = (
        Workspace.objects.create(
            name=name,
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        for name in ("Home", "Elsewhere")
    )
    definition = AgentDefinition.objects.create(
        agent_name="Support line",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        inbound=True,
        description="Support",
        provider="vapi",
        assistant_id="asst_1",
        organization=organization,
        workspace=home,
    )
    version = definition.create_version(
        description="", commit_message="connect", status="active"
    )
    credential = ProviderCredentials.objects.create(
        agent_version=version,
        provider_type="vapi",
        api_key="sk-test",
        assistant_id="asst_1",
    )
    store_agent(agent_version_id=version.id, agent=hosted_agent(), sdk_version="0.2.3")

    set_workspace_context(workspace=elsewhere, organization=organization)

    assert not AgentDefinition.objects.filter(id=definition.id).exists()
    for pinned in (None, version.id):
        summary = agent_summary(definition.id, agent_version_id=pinned)
        assert (summary.agent_version_id, summary.agent_stored) == (version.id, True)
        assert (summary.credential_id, summary.key_present) == (credential.id, True)


PROMPT = "You are the booking assistant for Harbor Hotels."


def _version_row(version):
    return AgentVersion.no_workspace_objects.get(id=version.id)


@pytest.mark.django_db
def test_a_blank_version_takes_the_prompt_its_document_found(version):
    store_agent(agent_version_id=version.id, agent=source_agent(), sdk_version="0.2.3")

    stored = _version_row(version)
    assert stored.description == PROMPT
    assert stored.configuration_snapshot["description"] == PROMPT


@pytest.mark.django_db
def test_a_version_with_a_prompt_keeps_it(definition):
    version = definition.create_version(
        description="Our own prompt.", commit_message="first", status="active"
    )
    before = _version_row(version).configuration_snapshot

    store_agent(agent_version_id=version.id, agent=source_agent(), sdk_version="0.2.3")

    stored = _version_row(version)
    assert stored.description == "Our own prompt."
    assert stored.configuration_snapshot == before


@pytest.mark.django_db
@pytest.mark.parametrize("instructions", [None, "   "])
def test_a_document_without_a_prompt_leaves_the_version_blank(version, instructions):
    agent = source_agent()
    agent["behaviour"][0]["instructions"] = instructions

    store_agent(agent_version_id=version.id, agent=agent, sdk_version="0.2.3")

    assert _version_row(version).description == ""


@pytest.mark.django_db
def test_the_same_document_again_leaves_the_prompt_alone(version):
    store_agent(agent_version_id=version.id, agent=source_agent(), sdk_version="0.2.3")
    AgentVersion.no_workspace_objects.filter(id=version.id).update(description="")

    again = store_agent(
        agent_version_id=version.id, agent=source_agent(), sdk_version="0.2.3"
    )

    assert again == "unchanged"
    assert _version_row(version).description == ""


def test_clean_extracted_prompt_unwraps_python_string_concatenation_with_skill_helper():
    raw = (
        '"You are a senior Billing & Revenue Operations specialist.\\n"'
        ' + _load_skill("refund-policy") + '
        '"\\nAlways check account status and 90-day credit limits before issuing credits."'
    )
    assert clean_extracted_prompt(raw) == (
        "You are a senior Billing & Revenue Operations specialist.\n"
        "[Skill: refund-policy]\n"
        "Always check account status and 90-day credit limits before issuing credits."
    )


def test_clean_extracted_prompt_handles_multiline_adjacent_parenthesized_and_join():
    multiline_without_parens = (
        '"You are a senior Billing & Revenue Operations specialist.\\n"\n'
        '    "Handle invoices and refunds.\\n"\n'
        '    + _load_skill("refund-policy")\n'
        '    + "\\nAlways check account status."'
    )
    assert clean_extracted_prompt(multiline_without_parens) == (
        "You are a senior Billing & Revenue Operations specialist.\n"
        "Handle invoices and refunds.\n"
        "[Skill: refund-policy]\n"
        "Always check account status."
    )

    parenthesized = '(\n    "Line 1\\n"\n    "\\t- Rule 2"\n)'
    assert clean_extracted_prompt(parenthesized) == "Line 1\n\t- Rule 2"

    joined = '"\\n\\n".join(["Intro.", _load_skill("refund-policy"), "Outro."])'
    assert (
        clean_extracted_prompt(joined)
        == "Intro.\n\n[Skill: refund-policy]\n\nOutro."
    )

    assert clean_extracted_prompt('_load_skill("refund-policy")') == (
        "[Skill: refund-policy]"
    )


def test_clean_extracted_prompt_handles_long_concat_chain_and_deep_nesting_safely():
    long_chain = '"a" + ' * 1500 + '"b"'
    assert clean_extracted_prompt(long_chain) == "a" * 1500 + "b"

    deeply_nested = "(" * 2000 + '"a"' + ")" * 2000
    assert clean_extracted_prompt(deeply_nested) in ("a", deeply_nested)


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
def test_clean_extracted_prompt_leaves_normal_prompts_untouched(prompt):
    assert clean_extracted_prompt(prompt) == prompt


@pytest.mark.django_db
def test_stored_agent_answer_and_version_description_clean_raw_python_prompts(version):
    raw_prompt = (
        '"You are a senior Billing & Revenue Operations specialist.\\n"'
        ' + _load_skill("refund-policy") + '
        '"\\nAlways check account status and 90-day credit limits before issuing credits."'
    )
    expected = (
        "You are a senior Billing & Revenue Operations specialist.\n"
        "[Skill: refund-policy]\n"
        "Always check account status and 90-day credit limits before issuing credits."
    )
    agent = source_agent()
    agent["behaviour"][0]["instructions"] = raw_prompt

    assert (
        store_agent(agent_version_id=version.id, agent=agent, sdk_version="0.4.0")
        == "stored"
    )

    # Raw storage round-trips losslessly while the served definition and version prompt are clean.
    assert stored_agent(version.id)["behaviour"][0]["instructions"] == raw_prompt
    answer = stored_agent_answer(version)
    assert answer is not None
    assert answer.agent["behaviour"][0]["instructions"] == expected
    assert _version_row(version).description == expected
    assert _version_row(version).configuration_snapshot["description"] == expected


def test_stored_agent_answer_cleans_source_prompts_only_unit(monkeypatch):
    raw_prompt = (
        '"You are a senior Billing & Revenue Operations specialist.\\n"'
        ' + _load_skill("refund-policy") + '
        '"\\nAlways check account status and 90-day credit limits before issuing credits."'
    )
    expected = (
        "You are a senior Billing & Revenue Operations specialist.\n"
        "[Skill: refund-policy]\n"
        "Always check account status and 90-day credit limits before issuing credits."
    )

    def _run_for(agent_kind: str):
        fake_setup = types.SimpleNamespace(
            agent_kind=agent_kind,
            raw_setup={},
            sdk_version="0.4.0",
            created_at=types.SimpleNamespace(),
            origin="reading",
            provider="",
            provider_agent_id="",
        )
        fake_qs = types.SimpleNamespace(first=lambda: fake_setup)
        monkeypatch.setattr(
            AgentVersionSetup.no_workspace_objects,
            "filter",
            lambda **kwargs: fake_qs,
        )
        monkeypatch.setattr(
            service,
            "_rebuilt_agent",
            lambda setup, *, with_raw_setup=False: {
                "behaviour": [{"id": "billing", "instructions": raw_prompt}],
                "tools": [],
            },
        )
        fake_version = types.SimpleNamespace(
            agent_definition=types.SimpleNamespace(provider="", assistant_id="")
        )
        return stored_agent_answer(fake_version)

    source_answer = _run_for("source")
    assert source_answer is not None
    assert source_answer.agent["behaviour"][0]["instructions"] == expected

    hosted_answer = _run_for("hosted")
    assert hosted_answer is not None
    assert hosted_answer.agent["behaviour"][0]["instructions"] == raw_prompt


def test_fill_version_prompt_cleans_source_prompt_unit(monkeypatch):
    raw_prompt = (
        '"You are a senior Billing & Revenue Operations specialist.\\n"'
        ' + _load_skill("refund-policy") + '
        '"\\nAlways check account status."'
    )
    expected = (
        "You are a senior Billing & Revenue Operations specialist.\n"
        "[Skill: refund-policy]\n"
        "Always check account status."
    )
    captured = {}

    class _FakeRuntimeQS:
        def only(self, *args):
            return self

        def first(self):
            return None

    class _FakeVersionQS:
        def update(self, **kwargs):
            captured.update(kwargs)
            return 1

    from simulate.models import HarnessAgentVersionRuntime

    monkeypatch.setattr(
        HarnessAgentVersionRuntime.no_workspace_objects,
        "filter",
        lambda **kwargs: _FakeRuntimeQS(),
    )
    monkeypatch.setattr(
        AgentVersion.no_workspace_objects,
        "filter",
        lambda **kwargs: _FakeVersionQS(),
    )
    monkeypatch.setattr(
        service, "merged_snapshot", lambda **kwargs: {"merged": kwargs}
    )

    fake_version = types.SimpleNamespace(id=uuid.uuid4(), description="")
    service._fill_version_prompt(
        fake_version,
        {
            "kind": "source",
            "behaviour": [{"id": "billing", "instructions": raw_prompt}],
        },
    )
    assert captured["description"] == expected
    assert captured["configuration_snapshot"] == {"merged": {"description": expected}}
