"""Seed synthetic rows through the FROM tree's own models (v1.59.1).

Run with the FROM tree as the working directory:
    python <this file>
Prints counts only (never a value).
"""

import json
import os
import sys

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.test")

import django  # noqa: E402

django.setup()

from django.db import transaction  # noqa: E402

import synthetic  # noqa: E402
from accounts.models.organization import Organization  # noqa: E402
from accounts.models.user import User  # noqa: E402
from accounts.models.workspace import Workspace  # noqa: E402
from agentcc.models.org_config import AgentccOrgConfig  # noqa: E402
from agentcc.models.webhook import AgentccWebhook  # noqa: E402
from simulate.models.agent_definition import AgentDefinition  # noqa: E402


def _all(model):
    return getattr(model, "all_objects", None) or model._base_manager


@transaction.atomic
def seed():
    orgs, workspaces = {}, {}
    for org in synthetic.ORGS:
        orgs[org] = Organization.objects.create(id=synthetic.org_id(org), name=f"qual {org}")
        user = User.objects.create(
            id=synthetic.row_id("user", org), email=f"{org}@qual.example.com",
            name=f"qual {org}", organization=orgs[org],
        )
        workspaces[org] = Workspace.objects.create(
            id=synthetic.workspace_id(org), name=f"qual {org} ws", organization=orgs[org],
            created_by=user,
        )
    hooks = []
    for row in synthetic.webhooks():
        hooks.append(AgentccWebhook(
            id=row["id"], organization=orgs[row["org"]], name=row["name"], url=row["url"],
            secret=row["secret"], headers=row["headers"], events=["request.completed"],
            deleted=row.get("deleted", False),
        ))
    AgentccWebhook.objects.bulk_create(hooks)
    agents = []
    for row in synthetic.agents():
        agents.append(AgentDefinition(
            id=row["id"], organization=orgs[row["org"]],
            workspace=None if row.get("workspace") is False else workspaces[row["org"]],
            agent_name=row["name"], inbound=False, api_key=row["api_key"],
            deleted=row.get("deleted", False),
        ))
    AgentDefinition.objects.bulk_create(agents)
    for row in synthetic.org_configs():
        AgentccOrgConfig.objects.create(
            id=row["id"], organization=orgs[row["org"]], workspace=workspaces[row["org"]],
            version=row["version"], is_active=row["is_active"], deleted=row["deleted"], **row["fields"],
        )
    return {
        "webhooks": _all(AgentccWebhook).filter(organization__in=orgs.values()).count(),
        "agent_definitions": _all(AgentDefinition).filter(organization__in=orgs.values()).count(),
        "org_configs": _all(AgentccOrgConfig).filter(organization__in=orgs.values()).count(),
        "org_config_leaves": sum(len(r["leaves"]) for r in synthetic.org_configs()),
        "organizations": len(orgs),
    }


if __name__ == "__main__":
    print("QUAL-SEED " + json.dumps(seed(), sort_keys=True))
