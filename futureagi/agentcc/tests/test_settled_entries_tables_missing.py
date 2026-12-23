"""publish_backlogs skips cleanly while its tables are not migrated yet."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.db import OperationalError, ProgrammingError

from agentcc.services import settled_entries as stream

pytestmark = pytest.mark.unit

MISSING = 'relation "agentcc_settled_entries_consumer" does not exist'


def _raising(exc):
    return patch.object(
        stream.AgentccSettledEntriesConsumer.objects,
        "values_list",
        side_effect=exc,
    )


@pytest.mark.parametrize("error", [ProgrammingError, OperationalError])
def test_missing_tables_skip_instead_of_raising(error):
    with (
        patch.object(stream, "_ledger", return_value=object()),
        _raising(error(MISSING)),
    ):
        assert stream.publish_backlogs() == {
            "skipped": True,
            "reason": "tables_missing",
        }


def test_missing_relation_is_read_from_the_sqlstate_when_present():
    class _Cause(Exception):
        sqlstate = "42P01"

    exc = ProgrammingError("no table")
    exc.__cause__ = _Cause()
    assert stream._is_missing_relation(exc) is True


@pytest.mark.parametrize(
    "exc",
    [
        OperationalError("connection refused"),
        ProgrammingError("syntax error at or near FROM"),
    ],
)
def test_any_other_database_error_still_propagates(exc):
    with patch.object(stream, "_ledger", return_value=object()), _raising(exc):
        with pytest.raises(type(exc)):
            stream.publish_backlogs()
