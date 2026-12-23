"""The attribute value reads start the trace evidence read from a resource flag.

In an organization with no simulation run and no call, a value whose span's
only simulation mark sits in its resource attributes must still start the
evidence read, which then decides. Each value read returns one boolean per row
(``has_resource_mark`` / ``sv_resource_mark``) that only starts the read and is
never served.
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tracer.services import simulation_recordings
from tracer.services.clickhouse import attribute_reads
from tracer.services.clickhouse.attribute_reads import AttributeReadSelector
from tracer.services.clickhouse.v2.property_catalog.value_reader import (
    PropertyCatalogValueReader,
)
from tracer.tests.test_current_property_catalog import (
    PROJECT,
    SCOPE,
    VALUE_QUERY,
    Executor,
    value_row,
)

_URL = "https://files.example.test/resource-mark.wav"
_TRACE = "a" * 32
_AT = datetime(2026, 9, 1, tzinfo=UTC)
_PATH_SQL = simulation_recordings.recording_resource_path_sql()


class _EvidenceGate:
    """A gate that withholds every trace it is handed an evidence read for.

    Without evidence the real gate serves a row that names no call, as the
    rows here do, so this one serves every trace then.
    """

    def __init__(self, *args, **kwargs):
        self.evidence = kwargs.get("evidence")

    def withholds_trace(self, key):
        return self.evidence is not None


@pytest.fixture
def no_calls(monkeypatch):
    """An organization with no simulation run and no call, an evidence read
    that is only counted (it returns some evidence), and a gate that withholds
    only with evidence."""
    monkeypatch.setattr(
        "simulate.utils.recording_visibility.organization_has_calls",
        lambda organization, memo=None: False,
    )
    read = Mock(return_value=object())
    monkeypatch.setattr(simulation_recordings, "read_trace_evidence", read)
    monkeypatch.setattr(simulation_recordings, "TracePageRecordingGate", _EvidenceGate)
    return read


def _selector():
    selector = object.__new__(AttributeReadSelector)
    selector._organization = SimpleNamespace(pk="org")
    selector._recording_memo = {}
    selector._clock = lambda: 0.0
    selector._deadline = 10.0
    selector._gates_values = True
    selector._values_unverified = False
    # No caller wall, no reserve and no collecting sink: the check reads in the
    # selector's own wall, as a value read with no caller does.
    selector._recording_check_deadline = None
    selector._recording_check_reserve_ms = 0
    selector._recording_keys_sink = None
    return selector


def _row(flag):
    row = {
        "project_id": PROJECT,
        "id": "span-1",
        "trace_id": _TRACE,
        "is_deleted": 0,
        "string_present": 1,
        "string_value": _URL,
        "legacy_present": 0,
        "legacy_value_raw": "",
    }
    if flag is not None:
        row["has_resource_mark"] = flag
    return row


@pytest.mark.parametrize(
    "sql",
    [
        attribute_reads._LATEST_TARGET_SQL,
        attribute_reads._LATEST_TYPED_TARGET_SQL,
        attribute_reads._LATEST_JSON_TARGET_SQL,
    ],
)
def test_latest_value_replays_select_one_resource_flag_and_no_resource_text(sql):
    # The statement as it runs with the trajectory store off: no trajectory
    # fields in the replay.
    text = sql.format(
        candidate_predicate="1",
        resource_mark=_PATH_SQL,
        trajectory_tuple="",
        trajectory_select="",
    )

    # Any stored version of the span having the mark counts.
    assert f"max({_PATH_SQL}) AS has_resource_mark" in text
    # The flag is the last column of the outer select, after every old one.
    outer = text.split("FROM\n    (", 1)[0]
    assert outer.rstrip().endswith("has_resource_mark")
    # Resource attributes themselves are never selected.
    assert "toJSONString(resource_attrs)" not in text
    assert text.count("resource_attrs") == text.count("JSONAllPaths(resource_attrs)")


@pytest.mark.parametrize("flag,reads", [(1, 1), (0, 0), (None, 0)])
def test_value_read_starts_the_evidence_read_from_the_flag_in_an_org_without_calls(
    no_calls, flag, reads
):
    selector = _selector()
    rows = [_row(flag)]

    selector._withhold_recording_values(rows, "page.url")

    assert no_calls.call_count == reads
    # With the mark the evidence decides (here: withheld); without it the
    # value is served as before.
    assert rows[0]["string_value"] == ("" if reads else _URL)


def test_value_read_flag_of_any_held_row_starts_the_read(no_calls):
    selector = _selector()
    unmarked = {**_row(0), "id": "span-2", "trace_id": "b" * 32}
    rows = [unmarked, _row(1)]

    selector._withhold_recording_values(rows, "page.url")

    assert no_calls.call_count == 1


def test_value_read_never_serves_the_flag(no_calls, monkeypatch):
    selector = _selector()
    served = [_row(1)]
    monkeypatch.setattr(selector, "_candidate_pair_predicate", lambda ids: ("1", {}))
    monkeypatch.setattr(
        selector, "_single_project_scope_sql", lambda sql, projects, params: sql
    )
    monkeypatch.setattr(selector, "_physical_identity", lambda row: row["id"])
    monkeypatch.setattr(selector, "_execute", lambda *args, **kwargs: served)

    rows = selector._verify_latest(
        sql=attribute_reads._LATEST_TYPED_TARGET_SQL,
        project_ids=(PROJECT,),
        candidate_ids=("span-1",),
        attribute_key="page.url",
    )

    assert no_calls.call_count == 1
    assert all("has_resource_mark" not in row for row in rows)


def _catalog_reader(flag, sent):
    def execute(sql, params, settings, timeout_ms):
        sent.append(sql)
        row = {
            "sv_value": _URL,
            "sv_project_id": PROJECT,
            "sv_trace_id": _TRACE,
            "sv_last": _AT,
        }
        if flag is not None:
            row["sv_resource_mark"] = flag
        return [row]

    # A single-instant seen range: the first source pass decides the verdict,
    # so one source statement and at most one evidence read run.
    row = value_row(_URL)
    row["first_seen"] = row["last_seen"]
    return PropertyCatalogValueReader(
        Executor([{"attribute_type": "string"}], [row]),
        catalog_database="test_index",
        organization=SimpleNamespace(pk="org"),
        trace_execute=execute,
    )


@pytest.mark.parametrize("flag,reads", [(1, 1), (0, 0), (None, 0)])
def test_catalog_source_flag_starts_the_evidence_read_in_an_org_without_calls(
    no_calls, flag, reads
):
    sent = []
    reader = _catalog_reader(flag, sent)

    page = reader.read_page(scope=SCOPE, query=VALUE_QUERY, page_size=10)

    assert no_calls.call_count == reads
    # The catalog always builds its gate. With the mark it is handed the
    # evidence read, which decides (here: withheld). With no mark no evidence
    # is read, and the gate serves the value by its own links.
    assert [value.value for value in page.values] == ([] if reads else [_URL])
    # Only the source statement is sent; the evidence statements go through the
    # counted read.
    assert len(sent) == 1
    # Marked per span, then over every stored span of the trace.
    assert f"max({_PATH_SQL}) AS sv_span_mark" in sent[0]
    assert "max(sv_span_mark) AS sv_resource_mark" in sent[0]
    assert "toJSONString(resource_attrs)" not in sent[0]


def test_catalog_source_statement_is_within_the_evidence_statement_bound():
    from tracer.services.clickhouse.v2.property_catalog import value_reader

    statement = value_reader._SOURCE_TRACES_SQL.format(
        value="attrs_string[%(sv_key)s]",
        held="mapContains(attrs_string, %(sv_key)s)",
        traces=value_reader.PROPERTY_CATALOG_URL_SOURCE_TRACES,
        resource_mark=_PATH_SQL,
    )

    assert len(statement.encode()) < simulation_recordings.EVIDENCE_STATEMENT_BYTES
