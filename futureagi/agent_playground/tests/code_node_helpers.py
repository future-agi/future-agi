"""Shared fixtures and helpers for the code-node tests (not a test module)."""

import json
import urllib.request
from typing import Any
from unittest import mock

import pytest

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from agent_playground.models.node_template import NodeTemplate
from agent_playground.templates.code_execution import CODE_EXECUTION_TEMPLATE
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

PY_CODE = "def main(**inputs):\n    return inputs\n"
VALID_CONFIG = {"language": "python", "code": PY_CODE}


@pytest.fixture
def code_on(settings):
    """Code nodes on, on a self-hosted install that opted into the local
    fallback: code nodes must still never use it."""
    settings.AGENT_PLAYGROUND_CODE_NODE_ENABLED = True
    settings.AGENT_PLAYGROUND_CODE_NODE_ORG_IDS = frozenset({"*"})
    settings.CLOUD_DEPLOYMENT = ""
    settings.CODE_EXECUTOR_LOCAL_FALLBACK = True
    return settings


@pytest.fixture
def code_writer(user, workspace):
    """The test user as a workspace member who may run code."""
    org_membership = OrganizationMembership.no_workspace_objects.get(
        user=user, organization=workspace.organization
    )
    org_membership.role = OrganizationRoles.MEMBER
    org_membership.level = Level.MEMBER
    org_membership.save(update_fields=["role", "level"])
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=user,
        workspace=workspace,
        defaults={
            "role": OrganizationRoles.WORKSPACE_MEMBER,
            "level": Level.WORKSPACE_MEMBER,
            "is_active": True,
            "organization_membership": org_membership,
        },
    )
    user.organization_role = OrganizationRoles.MEMBER
    user.save(update_fields=["organization_role"])
    return user


@pytest.fixture
def code_off(settings):
    settings.AGENT_PLAYGROUND_CODE_NODE_ENABLED = False
    return settings


@pytest.fixture
def urlopen(monkeypatch):
    """The code executor, replaced at the HTTP boundary."""
    opener = mock.MagicMock()
    monkeypatch.setattr(urllib.request, "urlopen", opener)
    return opener


@pytest.fixture
def code_template(db):
    stored = {k: v for k, v in CODE_EXECUTION_TEMPLATE.items() if k != "ui"}
    return NodeTemplate.no_workspace_objects.create(**stored)


def respond(urlopen: mock.MagicMock, result: dict[str, Any]) -> None:
    """Make the mocked executor answer with `result`."""
    body = json.dumps(result).encode()
    response = urlopen.return_value.__enter__.return_value
    response.read.side_effect = lambda amt=-1: body if amt < 0 else body[:amt]


def sent(urlopen: mock.MagicMock) -> dict[str, Any]:
    """The JSON body of the last request sent to the executor."""
    return json.loads(urlopen.call_args.args[0].data)


def envelope(**data: Any) -> dict[str, Any]:
    """An executor answer carrying the code-node program's own result."""
    result = {
        "ok": True,
        "value": None,
        "error": None,
        "line": None,
        "stdout": "",
        "stderr": "",
    }
    result.update(data)
    return {"status": "success", "data": result, "execution_time": 0.05}
