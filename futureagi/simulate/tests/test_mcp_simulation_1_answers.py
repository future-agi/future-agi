"""What an agent reads of agents, their versions and a build's writes stays small and
useful; the web app's answers do not change."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import mcp_server
from accounts.models.workspace import Workspace
from mcp_server.api_executor import APIExecutionError, MCPRequestContext, executor
from mcp_server.generated_registry import registry
from simulate.models import AgentVersion
from simulate.models.agent_definition import ProviderCredentials
from simulate.services import agent_versions
from simulate.services.agent_answers import (
    AGENT_ROW_TEXT,
    AGENT_VERSIONS,
    compact_agent,
    compact_environment,
    compact_version,
)
from simulate.services.harness_provider import HostedHarnessProvider
from simulate.tests.test_agent_answers import (  # noqa: F401 - built is a fixture
    SCENARIOS,
    _ask,
    _size,
    built,
)
from simulate.tests.test_agent_code_api import _stored as _stored_code
from simulate.tests.test_agent_code_api import _version as _code_version
from simulate.tests.test_agent_compatibility import (
    _built_from,
    _stored,
    _with_tool,
    source_agent,
)
from simulate.tests.test_agent_overview_api import _agent, _environment
from simulate.tests.test_code_archives import storage as storage  # noqa: F401
from simulate.tests.test_harness_agent_creation import _agents_page_livekit

pytestmark = pytest.mark.django_db

AGENTS = "/simulate/agent-definitions/"
PROMPT = "You answer refund questions. Never promise a refund after 30 days. " * 120
LIMIT = 64 * 1024


@pytest.fixture
def prompted(organization, workspace):
    """An agent with a normal prompt of 8 KB and 12 versions of it."""
    agent = _agent(organization, workspace, "Support")
    agent.description = PROMPT
    agent.save(update_fields=["description"])
    for number in range(1, 13):
        last = agent.create_version(
            description=PROMPT if number == 12 else f"{number} {PROMPT}",
            commit_message=f"change {number}",
            status=AgentVersion.StatusChoices.DRAFT,
        )
    last.activate()
    return agent


def test_agents_are_listed_with_the_start_of_their_prompts(
    auth_client, organization, user, workspace
):
    for number in range(10):
        agent = _agent(organization, workspace, f"Agent {number}")
        agent.description = PROMPT
        agent.save(update_fields=["description"])

    web = auth_client.get(AGENTS).json()
    answer = _ask(user, workspace, "list_agents")

    assert _size(web) > LIMIT
    assert "_mcp" not in answer, "nothing had to be cut"
    assert _size(answer) < 16 * 1024
    assert len(answer["results"]) == 10
    text = answer["results"][0]["description"]
    assert text.startswith(PROMPT[:AGENT_ROW_TEXT])
    assert text.endswith("get_agent has all of it]")
    assert {row["description"] for row in web["results"]} == {PROMPT}


def test_an_agent_opens_with_its_prompt_once_and_its_newest_versions(
    auth_client, user, workspace, prompted
):
    web = auth_client.get(f"{AGENTS}{prompted.id}/").json()
    answer = _ask(user, workspace, "get_agent", agent_id=str(prompted.id))

    assert _size(web) > LIMIT
    assert "_mcp" not in answer, "nothing had to be cut"
    assert _size(answer) < 24 * 1024
    assert answer["description"] == PROMPT
    assert answer["version_count"] == 12
    assert [one["version_number"] for one in answer["versions"]] == list(
        range(12, 12 - AGENT_VERSIONS, -1)
    )
    assert not any("description" in one for one in answer["versions"])
    assert answer["active_version"]["version_number"] == 12
    assert "description" not in answer["active_version"]
    assert len(web["versions"]) == 12
    assert web["active_version"]["description"] == PROMPT


def test_the_production_version_keeps_a_prompt_of_its_own():
    detail = {
        "description": "The first prompt.",
        "active_version": {"id": "v2", "description": "The second prompt."},
        "versions": [],
    }

    answer = compact_agent(detail)

    assert answer["active_version"]["description"] == "The second prompt."
    assert compact_agent({"active_version": None})["active_version"] is None


def test_every_version_is_listed_though_the_tool_takes_no_page(
    auth_client, user, workspace, prompted
):
    url = f"{AGENTS}{prompted.id}/versions/"
    web = auth_client.get(url).json()
    answer = _ask(user, workspace, "list_agent_versions", agent_id=str(prompted.id))

    assert "_mcp" not in answer, "nothing had to be cut"
    assert _size(answer) < 16 * 1024
    assert [one["version_number"] for one in answer["results"]] == list(
        range(12, 0, -1)
    )
    row = answer["results"][0]
    assert row["in_production"] is True
    assert row["commit_message"] == "change 12"
    assert "preflight_status" in row
    assert "description" not in row
    # The web app pages by ten and shows each prompt.
    assert len(web["results"]) == 10
    assert web["results"][0]["description"] == PROMPT


def test_a_polled_version_gives_its_prompt_once_and_no_masked_key(
    auth_client, organization, user, workspace
):
    agent = _agent(organization, workspace, "Voice", provider="livekit")
    agent.description = PROMPT
    agent.save(update_fields=["description"])
    version = agent.create_version(
        description=PROMPT, commit_message="v1", status="active"
    )
    ProviderCredentials.objects.create(
        agent_version=version,
        provider_type="livekit",
        api_key="APIabcdefghijkl",
        api_secret="secret-abcdefghijkl",
        server_url="wss://project.livekit.cloud",
    )

    web = auth_client.get(f"{AGENTS}{agent.id}/versions/{version.id}/").json()
    answer = _ask(
        user,
        workspace,
        "get_agent_version",
        agent_id=str(agent.id),
        version_id=str(version.id),
    )

    assert web["configuration_snapshot"]["livekit_api_key"]
    assert web["configuration_snapshot"]["description"] == PROMPT
    assert answer["description"] == PROMPT
    assert "description" not in answer["configuration_snapshot"]
    assert "livekit_api_key" not in answer["configuration_snapshot"]
    assert "livekit_api_secret" not in answer["configuration_snapshot"]
    assert "api_key" not in answer
    assert answer["configuration_snapshot"]["agent_name"] == "Voice"
    assert _size(answer) < _size(web) / 1.7


def test_a_released_version_is_answered_in_short(
    auth_client, organization, user, workspace
):
    agent = _agent(organization, workspace, "Support")
    agent.description = PROMPT
    agent.save(update_fields=["description"])
    version = agent.create_version(
        description=PROMPT, commit_message="v1", status="draft"
    )
    ids = {"agent_id": str(agent.id), "version_id": str(version.id)}

    answer = _ask(user, workspace, "set_production_version", **ids)

    assert answer["version"]["id"] == str(version.id)
    assert answer["version"]["is_active"] is True
    assert answer["moved_environment_ids"] == []
    assert "description" not in answer["version"]["configuration_snapshot"]
    web = auth_client.post(
        f"{AGENTS}{agent.id}/versions/{version.id}/production/", {}, format="json"
    ).json()
    assert web["version"]["configuration_snapshot"]["description"] == PROMPT


def test_a_new_version_is_answered_in_short(
    auth_client, organization, user, workspace, monkeypatch
):
    agent = _agent(organization, workspace, "Support")
    agent.description = PROMPT
    agent.save(update_fields=["description"])
    version = agent.create_version(
        description=PROMPT, commit_message="v1", status="draft"
    )
    # The change itself reads the agent's platform; only its answer is checked here.
    monkeypatch.setattr(
        agent_versions,
        "change_version",
        lambda *args, **kwargs: SimpleNamespace(version=version, created=True),
    )

    answer = _ask(
        user,
        workspace,
        "change_agent_version",
        agent_id=str(agent.id),
        kind="manual",
        prompt=PROMPT,
    )

    assert answer["created"] is True
    assert answer["version"]["description"] == PROMPT
    assert "description" not in answer["version"]["configuration_snapshot"]
    assert "api_key" not in answer["version"]
    web = auth_client.post(
        f"{AGENTS}{agent.id}/versions/change/",
        {"kind": "manual", "prompt": PROMPT},
        format="json",
    ).json()
    assert web["version"]["configuration_snapshot"]["description"] == PROMPT
    assert "api_key" in web["version"]


def test_a_prompt_that_differs_in_the_snapshot_stays():
    detail = {
        "description": "One.",
        "configuration_snapshot": {"description": "Two.", "api_key": "sk-1...2345"},
    }

    assert compact_version(detail) == {
        "description": "One.",
        "configuration_snapshot": {"description": "Two."},
    }


def test_a_stopped_build_is_answered_in_short(
    auth_client,
    user,
    workspace,
    built,  # noqa: F811
):
    answer = _ask(user, workspace, "cancel_environment_build", id=str(built.id))

    assert "_mcp" not in answer, "nothing had to be cut"
    assert _size(answer) < 12 * 1024
    assert answer["job"]["job_id"] == str(built.id)
    assert "state" in answer["status"]
    assert not {"scenarios", "stage_outputs"} & set(answer)
    web = auth_client.post(
        f"/simulate/api/harness-jobs/{built.id}/cancel/", {}, format="json"
    ).json()
    assert len(web["scenarios"]) == SCENARIOS


def test_a_repeated_create_still_gives_the_build_id(
    user,
    workspace,
    built,  # noqa: F811
    monkeypatch,
):
    """The same Idempotency-Key answers with the first build, which has grown since."""
    monkeypatch.setattr(
        HostedHarnessProvider,
        "create",
        lambda provider, request: provider._dispatch(request, built),
    )

    answer = _ask(
        user,
        workspace,
        "create_environment_build",
        agent={
            "connector": "vapi",
            "mode": "connect_only",
            "config": {"assistant_id": "asst_1"},
        },
        credential_values={"VAPI_API_KEY": "key"},
        artifacts={"level": "full"},
        **{"Idempotency-Key": "7b0f0a52-6a3c-4d3e-9a51-0f3e1a2b4c5d"},
    )

    assert "_mcp" not in answer
    assert answer["job"]["job_id"] == str(built.id)
    assert _size(answer) < 12 * 1024


def _fit(user, workspace, agent, version, environment):
    return _ask(
        user,
        workspace,
        "check_agent_version_compatibility",
        agent_id=str(agent.id),
        version_id=str(version.id),
        environment_id=str(environment.id),
    )


def test_an_agent_compares_a_version_only_with_its_own_agents_environments(
    organization, user, workspace, auth_client
):
    def stored(agent, message):
        return _stored(
            agent.create_version(description="p", commit_message=message),
            source_agent(),
        )

    agent = _agent(organization, workspace, "Support")
    first, second = stored(agent, "v1"), stored(agent, "v2")
    mine = _built_from(_environment(agent, 1), first)
    other = _agent(organization, workspace, "Sales")
    theirs = _built_from(_environment(other, 2), stored(other, "v1"))

    assert _fit(user, workspace, agent, second, mine)["base"] == str(first.id)
    with pytest.raises(APIExecutionError) as refused:
        _fit(user, workspace, agent, second, theirs)
    assert refused.value.status_code == 404
    assert "no such environment" in str(refused.value)
    web = auth_client.get(
        f"{AGENTS}{agent.id}/versions/{second.id}/compatibility/",
        {"environment_id": str(theirs.id)},
    )
    assert web.status_code == 200, web.content


def test_a_version_is_not_compared_across_workspaces(organization, user, workspace):
    agent = _agent(organization, workspace, "Support")
    first = _stored(
        agent.create_version(description="p", commit_message="v1"), source_agent()
    )
    second = _stored(
        agent.create_version(description="p", commit_message="v2"),
        _with_tool(source_agent(), "issue_refund"),
    )
    environment = _built_from(_environment(agent, 1), first)
    environment.workspace = Workspace.objects.create(
        name="Other", organization=organization, created_by=user
    )
    environment.save(update_fields=["workspace"])

    with pytest.raises(APIExecutionError) as refused:
        _fit(user, workspace, agent, second, environment)
    assert refused.value.status_code == 404


def test_a_stored_file_is_opened_whole(
    organization,
    user,
    workspace,
    storage,  # noqa: F811
    settings,
):
    settings.HARNESS_VERSIONING_ENABLED = True
    guide = yaml.safe_load(
        (
            Path(mcp_server.__file__).parent / "catalog/guide/simulation_1.yaml"
        ).read_text()
    )["get_agent_version_code_file"]
    agent = _agent(organization, workspace, "Support")
    code = "".join(f"STEP_{number} = 'ask for the order'\n" for number in range(400))
    _stored_code(agent, "a", {"agents/support/agent.py": code})
    version = _code_version(agent, commit="a")
    tool = registry.get("get_agent_version_code_file")

    # The answer policy the generator writes from the guide.
    answer = executor.execute_sync(
        replace(
            tool,
            response={**tool.response, "whole_text": guide.get("whole_text", False)},
        ),
        {
            "agent_id": str(agent.id),
            "version_id": str(version.id),
            "path": "agents/support/agent.py",
        },
        MCPRequestContext(user, user.organization, workspace),
    )

    assert "_mcp" not in answer, "nothing had to be cut"
    assert answer["content"] == code


def test_a_file_that_holds_secrets_comes_without_its_content(
    auth_client,
    organization,
    user,
    workspace,
    storage,  # noqa: F811
    settings,
):
    settings.HARNESS_VERSIONING_ENABLED = True
    agent = _agent(organization, workspace, "Support")
    folder = "agents/support/"
    paths = [
        folder + name
        for name in (".env", "Server.PEM", ".envrc", "prod.env", ".env.eu")
    ]
    code = "agents/support/agent.py"
    template = "agents/support/.env.example"
    readable = {code: "1\n", template: "TOKEN=\n"}
    _stored_code(agent, "a", {**dict.fromkeys(paths, "TOKEN=plain-1\n"), **readable})
    readable[code] = "2\n"
    _stored_code(agent, "b", {**dict.fromkeys(paths, "TOKEN=plain-2\n"), **readable})
    old = _code_version(agent, commit="a")
    new = _code_version(agent, commit="b", parent=old)
    context = MCPRequestContext(user, user.organization, workspace)
    asked = {"agent_id": str(agent.id), "version_id": str(new.id)}

    def ask(name, **arguments):
        return executor.execute_sync(
            registry.get(name), {**asked, **arguments}, context
        )

    for path in paths:
        answer = ask("get_agent_version_code_file", path=path)
        assert (answer["path"], answer["size"], answer["kind"]) == (path, 14, "text")
        assert not answer.get("content")
        web = auth_client.get(
            f"{AGENTS}{agent.id}/versions/{new.id}/code/file/", {"path": path}
        ).json()
        assert web["content"] == "TOKEN=plain-2\n"
    assert ask("get_agent_version_code_file", path=code)["content"] == "2\n"
    assert ask("get_agent_version_code_file", path=template)["content"] == "TOKEN=\n"

    patches = ask(
        "get_agent_version_code_patches", against=str(old.id), path=[paths[0], code]
    )
    assert "plain-" not in str(patches)
    assert [bool(one["hunks"]) for one in patches["files"]] == [False, True]
    web = auth_client.get(
        f"{AGENTS}{agent.id}/versions/{new.id}/code/compare/patches/",
        {"against": str(old.id), "path": paths[:1]},
    ).json()
    assert "plain-1" in str(web) and "plain-2" in str(web)


def test_a_livekit_agent_is_found_by_its_dispatch_name(
    auth_client, user, workspace, settings
):
    """list_agents cannot do it: it searches the display name and the assistant id."""
    settings.HARNESS_VERSIONING_ENABLED = True
    agent_id = _agents_page_livekit(auth_client).json()["agent"]["id"]

    found = _ask(
        user,
        workspace,
        "find_connected_agent",
        connector="livekit",
        agent_name="lk-agent",
        livekit_url="wss://lk.example.test",
    )

    assert found["agent_id"] == agent_id
    assert "LIVEKIT_API_KEY" in found["secret_refs"]
    assert _ask(user, workspace, "list_agents", search="lk-agent")["results"] == []


def test_an_environment_describes_each_tool_once():
    tools = [{"name": "refund", "description": "Refunds an order."}]
    status = {"tool": "refund", "status": "simulated"}
    own = {"tool": "lookup", "status": "unknown", "description": "Finds an order."}
    detail = {
        "contract": {
            "tools": tools,
            "tool_status": [{**status, "description": "Refunds an order."}, own],
        }
    }

    answer = compact_environment(detail)

    assert answer["contract"] == {"tools": tools, "tool_status": [status, own]}
    assert compact_environment({"contract": {"tools": None, "tool_status": None}}) == {
        "contract": {"tools": None, "tool_status": None}
    }
