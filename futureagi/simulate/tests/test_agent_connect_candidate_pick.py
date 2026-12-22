"""A named entry claims the first blank row the claim itself would accept."""

import pytest

from simulate.models import HarnessAgentVersionRuntime
from simulate.services.agent_connect import existing_connected_agent
from simulate.tests.test_agent_connect_identity import (  # noqa: F401
    PUBLIC,
    _connect,
    github,
    reading_on,
)

pytestmark = pytest.mark.django_db

WANTED = "support/agent.py"


def _runtime(made):
    return HarnessAgentVersionRuntime.no_workspace_objects.get(
        agent_version_id=made.version.id
    )


@pytest.fixture
def two_blank_rows(organization, workspace, user):
    """Oldest row has an empty "entry" key, the next has no key at all."""
    refused = _connect(organization, workspace, user, entry="a/agent.py")
    open_row = _connect(organization, workspace, user, entry="b/agent.py")
    first = _runtime(refused)
    second = _runtime(open_row)
    HarnessAgentVersionRuntime.no_workspace_objects.filter(id=first.id).update(
        agent_payload={**first.agent_payload, "entry": ""}
    )
    HarnessAgentVersionRuntime.no_workspace_objects.filter(id=second.id).update(
        agent_payload={
            key: value for key, value in second.agent_payload.items() if key != "entry"
        }
    )
    return refused, open_row


@pytest.mark.usefixtures("github")
def test_a_claim_skips_a_blank_row_the_claim_would_refuse(
    organization, workspace, two_blank_rows
):
    refused, open_row = two_blank_rows

    found = existing_connected_agent(
        organization.id, workspace.id, {**PUBLIC, "entry": WANTED}, claim=True
    )

    assert found[0].id == open_row.definition.id
    assert _runtime(open_row).agent_payload["entry"] == WANTED
    assert _runtime(refused).agent_payload["entry"] == ""


@pytest.mark.usefixtures("github")
def test_a_lookup_skips_a_blank_row_the_claim_would_refuse(
    organization, workspace, two_blank_rows
):
    _, open_row = two_blank_rows

    found = existing_connected_agent(
        organization.id, workspace.id, {**PUBLIC, "entry": WANTED}
    )

    assert found[0].id == open_row.definition.id
    assert "entry" not in _runtime(open_row).agent_payload
