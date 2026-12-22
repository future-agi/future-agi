"""A connect whose claim of a blank row is refused creates its own agent, and its
project selection runs in a transaction after the refused agent's row is let go."""

from unittest.mock import patch

import pytest

from simulate.services.agent_connect import connect_checked_source, connect_lock_name
from simulate.services.production_project import ProductionProjectSelection
from simulate.tests import test_agent_bind_lock_order as lock_order
from simulate.tests.test_agent_bind_lock_order import quiet  # noqa: F401
from simulate.tests.test_agent_connect_identity import (  # noqa: F401
    PUBLIC,
    _connect,
    github,
    reading_on,
)
from tracer.services.observability_switch import _org_project_links_lock_key

CLAIM = "simulate.services.agent_connect._claim_entry"
WANTED = "support/agent.py"


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("github", "quiet")
def test_a_refused_claim_selects_the_project_after_the_agents_row_is_released(
    organization, workspace, user
):
    existing = _connect(organization, workspace, user)
    source = {**PUBLIC, "entry": WANTED}
    advisory = {
        lock_order._advisory_key(
            connect_lock_name(organization.id, workspace.id, source)
        ): 1,
        _org_project_links_lock_key(organization.id): "P",
    }

    # The row is picked, as it records no entry, but another writer claims it first.
    with (
        patch(CLAIM, return_value=False),
        lock_order._recorded(
            lock_order._Ranks(advisory, [existing.definition.id])
        ) as ranks,
    ):
        made = connect_checked_source(
            organization=organization,
            workspace=workspace,
            user=user,
            source=source,
            name="Harbor",
            project_selection=ProductionProjectSelection(project_name="harbor-prod"),
        )

    assert made.created is True
    assert made.definition.id != existing.definition.id
    sequences = ranks.sequences()
    assert any("P" in sequence for sequence in sequences), sequences
    for sequence in sequences:
        lock_order._rising(sequence)
