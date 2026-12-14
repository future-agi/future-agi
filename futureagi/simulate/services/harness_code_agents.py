"""A connected code agent (an uploaded folder or a GitHub repository) on a ready environment
(contract §7.5).

A Retell or Vapi agent is inspected at its provider; a code agent was read from its code when it
was connected, so its reading is what fit, adaptation and the run know of it. Adaptation treats it
as ALK's declared agent (`mcp_client`): its name, instructions and tools, each with a JSON schema.
The run starts the agent's own code beside the world (`metadata.code_agent`, `harness_releases.CODE_AGENT`: what the reading
found about how it starts, is talked to and where its tools are), with every tool it runs in its
own process answered by the world through the binding. Its keys are the version's own, as a
Retell agent's provider key is.
"""

from __future__ import annotations

import re
from typing import Any

from simulate.models import AgentVersion, HarnessAgentVersionRuntime
from simulate.models.agent_setup import AgentVersionSetup
from simulate.services.harness_releases import MCP_CLIENT
from simulate.services.hosted_harness import HostedHarnessError

CODE_SOURCE_KINDS = (
    HarnessAgentVersionRuntime.SourceKind.GITHUB,
    HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
)
_TOOL_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# Settings the run gives the agent's process itself: the port it serves the conversation on is
# the run's to choose, so a value the customer saved for running it elsewhere never reaches it.
RUN_OWNED_SETTINGS = frozenset({"PORT"})
# The reading's argument types (Python's, or JSON Schema's own) as JSON Schema types.
_JSON_TYPES = {
    "str": "string",
    "string": "string",
    "int": "integer",
    "integer": "integer",
    "float": "number",
    "number": "number",
    "bool": "boolean",
    "boolean": "boolean",
    "list": "array",
    "array": "array",
    "tuple": "array",
    "dict": "object",
    "object": "object",
}


def _error(code: str, message: str, status: int = 409) -> HostedHarnessError:
    return HostedHarnessError(code, message, status_code=status)


def code_runtime(agent_version: AgentVersion) -> HarnessAgentVersionRuntime | None:
    """The version's runtime when its agent is code it runs from a folder or a repository."""
    runtime = (
        HarnessAgentVersionRuntime.no_workspace_objects.defer("credential_blob")
        .filter(agent_version_id=agent_version.id)
        .first()
    )
    if runtime is None or runtime.source_kind not in CODE_SOURCE_KINDS:
        return None
    return runtime


def is_code_agent(agent_version: AgentVersion) -> bool:
    return code_runtime(agent_version) is not None


def _json_type(reading_type: Any) -> str | None:
    text = str(reading_type or "").strip().lower()
    head = re.split(r"[\[\s(|]", text, maxsplit=1)[0]
    return _JSON_TYPES.get(head)


def _parameters(tool: dict[str, Any], stored: dict[str, Any] | None) -> dict[str, Any]:
    """The tool's arguments as a JSON Schema object: names and required from the reading, each
    typed where the reading says how."""
    stored = stored or {}
    arguments = [
        str(name)
        for name in tool.get("args") or list((stored.get("properties") or {}).keys())
        if name
    ]
    types = tool.get("arg_types") or {}
    values = tool.get("arg_values") or {}
    properties: dict[str, Any] = {}
    for name in arguments:
        schema: dict[str, Any] = {}
        json_type = _json_type(types.get(name))
        if json_type:
            schema["type"] = json_type
        allowed = values.get(name)
        if (
            isinstance(allowed, list)
            and allowed
            and all(isinstance(one, (str, int, float, bool)) for one in allowed)
        ):
            schema["enum"] = allowed
        properties[name] = schema
    required = [
        str(name)
        for name in tool.get("arg_required") or stored.get("required") or []
        if str(name) in properties
    ]
    return {
        "type": "object",
        "properties": properties,
        **({"required": required} if required else {}),
    }


def _setup(agent_version: AgentVersion) -> AgentVersionSetup | None:
    return AgentVersionSetup.no_workspace_objects.filter(
        agent_version=agent_version, status=AgentVersionSetup.Status.STORED
    ).first()


def _contract(agent_version: AgentVersion) -> dict[str, Any]:
    from simulate.services.agent_contracts import stored_version_contract

    contract = stored_version_contract(agent_version.id)
    if not isinstance(contract, dict) or not contract.get("tools"):
        raise _unread(agent_version)
    return contract


def _unread(agent_version: AgentVersion) -> HostedHarnessError:
    """Why a code agent has no tools to fit yet. Its code is read while its check is pending,
    so a pending check is a reading still going, asked again later (retryable); any other
    check ended without them. Nothing needs confirming for the fit: it reads the stored
    reading."""
    runtime = code_runtime(agent_version)
    status = runtime.preflight_status if runtime else None
    if status == HarnessAgentVersionRuntime.PreflightStatus.PENDING:
        return HostedHarnessError(
            "agent_tools_unavailable",
            "this agent's tools are still being read from its code; this takes a few "
            "minutes",
            status_code=409,
            retryable=True,
        )
    if status == HarnessAgentVersionRuntime.PreflightStatus.FAILED:
        return _error(
            "agent_tools_unavailable",
            "this agent's code couldn't be read; open the agent to see why and check it again",
        )
    return _error(
        "agent_tools_unavailable",
        "no tools were read from this agent's code; open the agent and check it again",
    )


def declaration(agent_version: AgentVersion) -> dict[str, Any]:
    """The agent as ALK's declared agent knows it: name, instructions and tools. Its id is the
    agent definition's, so the binding names the same agent whatever it is called."""
    contract = _contract(agent_version)
    setup = _setup(agent_version)
    stored = {tool.name: tool.parameters for tool in setup.tools.all()} if setup else {}
    instructions = (
        "\n\n".join(
            str(unit.instructions or "")
            for unit in setup.behaviour_units.order_by("position")
        ).strip()
        if setup
        else ""
    ) or str(contract.get("system_prompt_excerpt") or "")
    tools = []
    for tool in contract.get("tools") or []:
        name = str(tool.get("name") or "")
        if not _TOOL_NAME.match(name):
            continue
        tools.append(
            {
                "name": name,
                "description": str(tool.get("description") or ""),
                "parameters": _parameters(tool, stored.get(name)),
            }
        )
    definition = agent_version.agent_definition
    return {
        "name": str(definition.agent_name or contract.get("agent") or "agent"),
        "instructions": instructions,
        "tools": tools,
        "agent_id": str(definition.id),
    }


def agent_of(agent_version: AgentVersion) -> dict[str, Any]:
    """`harness_fit.agent_of` for a code agent: its own tools, which every one is bindable,
    and its instructions, as its reading found them."""
    from simulate.services.harness_releases import canonical_digest

    declared = declaration(agent_version)
    return {
        "tools": [
            {**tool, "kind": "custom", "parameters": tool["parameters"]}
            for tool in declared["tools"]
        ],
        "platform_actions": [],
        "instructions": declared["instructions"],
        "digest": canonical_digest(declared),
    }


def code_agent_metadata(agent_version: AgentVersion) -> dict[str, Any]:
    """What the run needs to start the agent's own code: how it starts and is talked to, where
    its tools are and the framework that calls them."""
    contract = _contract(agent_version)
    runtime = contract.get("runtime")
    if not isinstance(runtime, dict) or not isinstance(runtime.get("interface"), dict):
        raise _error(
            "agent_interface_unknown",
            "the reading of this agent's code found no way to talk to it; read it again",
        )
    setup = _setup(agent_version)
    framework = ((setup.raw_setup or {}).get("framework") or {}) if setup else {}
    return {
        "runtime": runtime,
        "tool_entrypoints": contract.get("tool_entrypoints") or [],
        "runtime_dependencies": contract.get("runtime_dependencies") or [],
        "dependencies": contract.get("dependencies") or [],
        "framework": str(framework.get("name") or ""),
    }


def code_agent_connection(
    organization, agent_version: AgentVersion
) -> tuple[dict[str, Any], dict[str, str], dict[str, Any], dict[str, Any]]:
    """How an adaptation and its runs reach a code agent: the declared agent, the version's
    own keys (stored as the job's secrets once it is made, as a provider key is), the version's
    source and `metadata.code_agent`."""
    from simulate.services.harness_agent_versions import _version_values

    runtime = code_runtime(agent_version)
    if runtime is None:
        raise _error(
            "adaptation_agent_unsupported",
            "only Retell, Vapi and code agents can be adapted to a ready environment yet",
        )
    stored = runtime.agent_payload or {}
    access = stored.get("source_access") or {}
    source = {
        "kind": str(runtime.source_kind),
        **(runtime.source or {}),
        "visibility": access.get("visibility") or "public",
        **(
            {"installation_id": access["installation_id"]}
            if access.get("installation_id")
            else {}
        ),
    }
    values = _version_values(organization.id, agent_version.id) or {}
    return (
        {"connector": MCP_CLIENT, "config": declaration(agent_version)},
        {
            name: value
            for name, value in values.items()
            if name not in RUN_OWNED_SETTINGS
        },
        source,
        code_agent_metadata(agent_version),
    )
