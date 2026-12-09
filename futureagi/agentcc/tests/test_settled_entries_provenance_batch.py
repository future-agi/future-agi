# ruff: noqa: F401, F811
"""Deployment provenance of settled rows resolves a batch in a fixed number of queries.

Publication of a batch and the build of a page each look up the grant behind
every row's call. The number of lookups against the stored request log must not
grow with the number of rows, and the answer is the same as the single-row one.
"""

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from agentcc.models import AgentccRequestLog
from agentcc.models.settled_entries import AgentccSettledEntryQuarantine
from agentcc.services import settled_entries as stream
from agentcc.tests.test_settled_entries_r21b import (  # noqa: F401
    _list,
    _ok,
    _spend,
    clock,
    consumer,
    ee,
    ledger,
    provisioning_on,
)
from agentcc.tests.test_settled_entries_r21c import _at_r21c, bound  # noqa: F401
from agentcc.tests.test_settled_entries_r21c_deployment import (
    _grant,
    _logged,
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

LOG_TABLE = AgentccRequestLog._meta.db_table


def _rows(ledger, organization, workspace, count, start=1):
    """``count`` settled rows: every other one made with a grant key."""
    rows = []
    for n in range(start, start + count):
        row = _spend(ledger, organization, n, workspace=workspace)
        if n % 2:
            _logged(organization, workspace, row, f"gw-grant-{n}")
        else:
            _logged(organization, workspace, row, "gw-plain")
        rows.append(row)
    return rows


def _grants(organization, workspace, count, start=1):
    for n in range(start, start + count):
        if n % 2:
            _grant(organization, workspace, f"gw-grant-{n}", f"dep-{n}", revision=n)


def _log_lookups(queries):
    return [q for q in queries if LOG_TABLE in q["sql"]]


def _publish_lookups(ledger, organization, workspace, count):
    _grants(organization, workspace, count)
    _rows(ledger, organization, workspace, count)
    with CaptureQueriesContext(connection) as captured:
        assert stream.publish_backlog(ledger, organization)
    return len(_log_lookups(captured.captured_queries))


def test_publishing_a_batch_looks_up_provenance_in_a_fixed_number_of_queries(
    ledger, organization, workspace
):
    one = _publish_lookups(ledger, organization, workspace, 1)
    # A fresh batch of fifty more rows costs no more lookups than one row.
    _grants(organization, workspace, 51, start=2)
    _rows(ledger, organization, workspace, 50, start=2)
    with CaptureQueriesContext(connection) as captured:
        assert stream.publish_backlog(ledger, organization)
    fifty = len(_log_lookups(captured.captured_queries))

    assert one >= 1
    assert fifty <= one
    assert not AgentccSettledEntryQuarantine.objects.exists()


def test_building_a_page_looks_up_provenance_in_a_fixed_number_of_queries(
    ledger, organization, workspace, ee, bound, clock
):
    _at_r21c(bound)
    _grants(organization, workspace, 50)
    _rows(ledger, organization, workspace, 50)
    assert stream.publish_backlog(ledger, organization)

    with CaptureQueriesContext(connection) as captured:
        entries = _ok(_list(ee, organization, None))["entries"]
    lookups = len(_log_lookups(captured.captured_queries))

    assert len(entries) == 50
    assert lookups <= 1
    granted = [e for e in entries if "deployment" in e["provenance"]]
    assert len(granted) == 25
    assert all(
        e["provenance"]["deployment"]["deploymentId"].startswith("dep-")
        for e in granted
    )


def test_a_batch_gives_each_row_the_single_row_answer(ledger, organization, workspace):
    _grants(organization, workspace, 6)
    rows = _rows(ledger, organization, workspace, 6)
    expected = [stream.deployment_provenance_for_entry(row) for row in rows]

    stream.prefetch_deployment_provenance(rows, organization.pk)
    with CaptureQueriesContext(connection) as captured:
        got = [stream.deployment_provenance_for_entry(row) for row in rows]

    assert got == expected
    assert [subject is not None for subject in got] == [True, False] * 3
    assert captured.captured_queries == []
