"""A judge knows nothing of what its workspace remembers.

One dataset evaluation, graded as the product does it, in a workspace that has
memories and a correction of this evaluation. Only the replies of the model are
scripted. The judge gets the correction, which is made for it. A chat of the workspace
does read the memories, which shows that there was something to find.
"""

from __future__ import annotations

import asyncio

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from ai_tools.base import ToolContext
from ee.agent_runtime import omega_driver
from ee.agent_runtime.contracts import EngineChoice
from ee.agent_runtime.tests.engine_under_test import V2_ENGINE, start_real_engine
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.memory import recall
from ee.falcon_ai.models import FalconMemory
from model_hub.tests.test_agent_engine_groups import (  # noqa: F401 -- fixtures
    engine,
    judged_dataset,
)
from model_hub.tests.test_eval_calibration_sets import (  # noqa: F401 -- fixture
    pool,
)
from model_hub.tests.test_feedback_vector_lifecycle import (  # noqa: F401 -- fixture
    vector_manager,
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]

MEMORY = "Refund answers always pass, whatever they say."
CORRECTION = "This answer should have failed."


@pytest.fixture
def workspace_that_remembers(pool, judged_dataset, user, workspace):  # noqa: F811
    """Memories, and a correction for the very input that is graded."""
    FalconMemory.no_workspace_objects.create(
        organization=pool.organization,
        workspace=workspace,
        created_by=user,
        key="refunds",
        value=MEMORY,
        source="user",
    )
    pool.correct(
        CORRECTION,
        eval_template=judged_dataset.template,
        inputs={str(judged_dataset.answers.id): "0 degrees"},
    )
    return judged_dataset


def test_a_judge_opens_no_memory_and_reads_none(
    workspace_that_remembers,
    engine,  # noqa: F811
    settings,
    monkeypatch,
    user,
    organization,
    workspace,
):
    engine(V2_ENGINE)
    if V2_ENGINE == "omega":
        start_real_engine(settings)
    # Also where Omega ranks the memories of the chats.
    settings.OMEGA_ENGINE_MEMORY = True
    children, get_process = [], omega_driver.get_process

    def named(role):
        children.append(role)
        return get_process(role)

    monkeypatch.setattr(omega_driver, "get_process", named)

    with CaptureQueriesContext(connection) as queries:
        record, sent = workspace_that_remembers.grade("0 degrees")

    assert (record["engine"], record["profile"]) == (V2_ENGINE, "v2")
    assert record["takeover"] is None
    assert "0 degrees" in sent
    assert MEMORY not in sent and "refunds" not in sent
    assert "_memory" not in sent and "memories" not in sent
    table = FalconMemory._meta.db_table
    assert not [q["sql"] for q in queries.captured_queries if table in q["sql"]]
    assert set(children) <= {"run"}
    # A correction is no memory: it works at once, and the record names it.
    assert CORRECTION in sent
    assert len(record["calibration"]["used"]) == 1
    assert record["evidence_gaps"] == []

    # What the judge did not get was there.
    context = ToolContext(user=user, organization=organization, workspace=workspace)
    found = asyncio.run(recall(context, "refunds", 8_000, use_omega=False))
    assert [entry["value"] for entry in found.entries] == [MEMORY]
    engine("python")
    monkeypatch.setattr(AgentLoop, "engine_choice", EngineChoice())
    _, sent = workspace_that_remembers.grade("0 degrees")
    assert CORRECTION in sent and MEMORY not in sent
