"""One agent run, and one budget scope, are found by an index of their own.

Without it the question reads every request of the organization, which takes minutes
in a log of millions of requests.
"""

import pytest
from django.db import connection
from django.db.models import Q, QuerySet
from django.utils import timezone

from agentcc.models import AgentccRequestLog

RUN = "agentcc_req_org_run_idx"
SCOPE = "agentcc_req_org_scope_idx"

pytestmark = pytest.mark.django_db


@pytest.fixture
def logs(organization) -> QuerySet:
    """3,000 requests of one organization, three in each run, two runs in each scope."""
    AgentccRequestLog.no_workspace_objects.bulk_create(
        AgentccRequestLog(
            organization=organization,
            request_id=f"req-{n}",
            started_at=timezone.now(),
            agent_run_id=f"run-{n // 3}",
            budget_scope=f"scope-{n // 6}",
        )
        for n in range(3_000)
    )
    with connection.cursor() as cursor:
        cursor.execute("ANALYZE agentcc_request_log")
    return AgentccRequestLog.no_workspace_objects.filter(
        organization=organization, deleted=False
    ).order_by()


def test_one_run_is_found_by_its_index(logs):
    for question in (
        logs.filter(agent_run_id="run-7"),
        logs.filter(agent_run_id__in=["run-7", "run-8"]),
    ):
        assert RUN in question.explain()

    assert logs.filter(agent_run_id="run-7").count() == 3


def test_a_run_or_a_scope_is_found_by_both_indexes(logs):
    # As the look-up before a run is stopped: the name can be either of the two.
    question = logs.filter(Q(agent_run_id="scope-7") | Q(budget_scope="scope-7"))
    plan = question.explain()

    assert RUN in plan
    assert SCOPE in plan
    assert question.count() == 6
