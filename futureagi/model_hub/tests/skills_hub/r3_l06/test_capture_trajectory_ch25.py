"""Live ClickHouse 25.3 proof that skill trace capture reads full content.

A private database gets the full v2 schema. One project holds three spans
of the same conversation:

- ``full``: items_v1, a preview in ``input``, its items in
  ``trajectory_items`` and the promoted-input sentinel in ``attributes_extra``;
- ``gone``: items_v1 whose items were never written (an old span, so this is
  lost content, not replica lag);
- ``inline``: the plain dev row.

``read_trace_source`` (and so the capture source, preview and accept views)
must return the full user/tool text for ``full`` and ``inline``, and refuse
``gone`` (and every compacted span under the kill switch) with a 503.
"""

from __future__ import annotations

import json
import os
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.utils import timezone

from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_native_client,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.v12.trace_source import read_trace_source
from tracer.models.project import Project
from tracer.services.clickhouse.v2 import trajectory_hydration
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryReadState,
    payload_checksum,
    pinned_read_state,
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

READY = TrajectoryReadState.READY
KILLED = TrajectoryReadState.KILLED
NOT_READY = TrajectoryReadState.NOT_READY

CONTRACT_DIR = (
    Path(__file__).resolve().parents[4]
    / "tracer"
    / "tests"
    / "fixtures"
    / "trajectory_contract"
)
with (CONTRACT_DIR / "spans.jsonl").open(encoding="utf-8") as _fh:
    _BASE = json.loads(_fh.readline())

PREVIEW = "[preview]"
USER_TEXT = "Full user question that only the trajectory store holds."
TOOL_TEXT = "Full tool result that only the trajectory store holds."
OLD = "2026-01-01 00:00:00.000000"
TRACE = "c0de0000-0000-4000-8000-000000000001"
SCOPE = "c0de0000-0000-4000-8000-0000000005c0"


def _conversation():
    messages = [
        {"role": "system", "content": "Private system instructions"},
        {"role": "user", "content": USER_TEXT},
        {"role": "assistant", "content": "Failed answer"},
        {"role": "tool", "content": [{"type": "text", "text": TOOL_TEXT}]},
    ]
    text, cuts = '{"messages":[', []
    for index, message in enumerate(messages):
        if index:
            text += ","
        start = len(text)
        text += json.dumps(message, separators=(",", ":"))
        cuts.append((start, len(text)))
    return text + "]}", cuts


FULL_INPUT, CUTS = _conversation()


def _insert(http, table, rows):
    http.raw_insert(
        table,
        insert_block="".join(json.dumps(r) + "\n" for r in rows).encode("utf-8"),
        fmt="JSONEachRow",
    )


@pytest.fixture(scope="module")
def ch():
    stack = ExitStack()
    try:
        database = stack.enter_context(_ch_test_owned_database("test_skill_capture_"))
        _ch_test_apply_v2_schema(database)
        http = _open_ch_test_http_client(database=database)
        stack.callback(http.close)
        native = stack.enter_context(_ch_test_native_client(database=database))
    except pytest.skip.Exception as exc:
        stack.close()
        if os.environ.get("GITHUB_ACTIONS") == "true":
            pytest.fail(f"the capture tests must run in CI: {exc}", pytrace=False)
        raise
    with stack:
        assert native.execute("SELECT version()")[0][0].startswith("25.3.")
        yield SimpleNamespace(database=database, http=http, native=native)


@pytest.fixture
def spans(ch, principal, monkeypatch):
    """Seed the three spans for a fresh project; route the app's CH25
    executor to the private database."""
    project = Project.no_workspace_objects.create(
        organization_id=principal.scope.organization_id,
        workspace_id=principal.scope.workspace_id,
        name="Synthetic compacted source",
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    project_id = str(project.pk)
    start = timezone.now().astimezone(UTC).replace(microsecond=123456)
    gaps, hashes, items, pos = [], [], [], 0
    for begin, end in CUTS:
        gaps.append(FULL_INPUT[pos:begin])
        content = FULL_INPUT[begin:end]
        digest = payload_checksum(content)
        hashes.append(digest)
        items.append(
            {
                "project_id": project_id,
                "scope_id": SCOPE,
                "item_hash": digest,
                "item_type": "message",
                "role": "",
                "content": content,
                "persisted_at": OLD,
            }
        )
        pos = end
    gaps.append(FULL_INPUT[pos:])
    envelope = json.dumps(
        {
            "v": 2,
            "in": {
                "g": gaps,
                "r": "m" * len(CUTS),
                "il": len(FULL_INPUT),
                "x": payload_checksum(FULL_INPUT),
            },
        }
    )
    rows, refs = [], {}
    for offset, name in enumerate(("full", "gone", "inline")):
        stamp = start + timedelta(seconds=offset)
        span_id = f"c0de{name}".ljust(16, "0")
        row = {
            **{k: v for k, v in _BASE.items() if k not in ("input", "output")},
            "project_id": project_id,
            "trace_id": TRACE,
            "id": span_id,
            "parent_span_id": "",
            "observation_type": "llm",
            "start_time": stamp.strftime("%Y-%m-%d %H:%M:%S.%f"),
            "end_time": (stamp + timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S.%f"),
            "created_at": OLD,
            "trace_session_id": None,
            "attrs_string": {},
            "input": FULL_INPUT,
            "output": "Wrong answer",
            "attributes_extra": json.dumps({"input.value": FULL_INPUT}),
            "payload_encoding": "inline",
            "payload_envelope": "",
            "input_item_hashes": [],
            "output_item_hashes": [],
            "tool_def_hashes": [],
            "item_scope_id": "",
        }
        if name != "inline":
            row.update(
                input=PREVIEW,
                payload_encoding="items_v1",
                payload_envelope=envelope,
                input_item_hashes=hashes,
                item_scope_id=SCOPE,
                attributes_extra=json.dumps(
                    {"__fi_promoted_input_key": "input.value"}
                ),
            )
        rows.append(row)
        refs[name] = {
            "project_id": project.pk,
            "trace_id": TRACE,
            "span_id": span_id,
            "start_time": stamp,
        }
    # ``gone`` references the same hashes under a scope with no items.
    rows[1]["item_scope_id"] = "c0de0000-0000-4000-8000-00000000dead"
    _insert(ch.http, "trajectory_items", items)
    _insert(ch.http, "spans", rows)

    statements = []

    def execute(self, sql, params=None, timeout_ms=None, settings=None, **kwargs):
        statements.append(sql)
        result, columns = ch.native.execute(
            sql, params or None, with_column_types=True
        )
        names = [name for name, _type in columns]
        return SimpleNamespace(
            data=[dict(zip(names, r, strict=True)) for r in result],
            columns=names,
            complete=True,
        )

    monkeypatch.setattr(V2AnalyticsQueryService, "execute_ch_query", execute)
    trajectory_hydration.reset_read_state_cache()
    yield SimpleNamespace(refs=refs, statements=statements)
    trajectory_hydration.reset_read_state_cache()


def _texts(result):
    return [(s["kind"], s["text"]) for s in result["segments"]]


EXPECTED = [("request", USER_TEXT), ("tool_result", TOOL_TEXT)]


def test_items_v1_capture_source_is_the_full_content(principal, spans):
    with pinned_read_state(READY):
        full = read_trace_source(principal=principal, trace_ref=spans.refs["full"])
        inline = read_trace_source(principal=principal, trace_ref=spans.refs["inline"])
    assert _texts(full) == _texts(inline) == EXPECTED
    assert PREVIEW not in json.dumps(full, default=str)
    assert full["source_hashes"] == inline["source_hashes"]


def test_items_v1_capture_with_the_probed_read_state(principal, spans, settings):
    settings.FI_TRAJECTORY_STORE_READ_ENABLED = None
    full = read_trace_source(principal=principal, trace_ref=spans.refs["full"])
    assert _texts(full) == EXPECTED
    assert any("FROM trajectory_items" in sql for sql in spans.statements)


def test_items_v1_lost_content_refuses_capture(principal, spans):
    with pinned_read_state(READY), pytest.raises(SkillsHubError) as exc:
        read_trace_source(principal=principal, trace_ref=spans.refs["gone"])
    assert (exc.value.code, exc.value.status) == ("capture_unavailable", 503)
    assert exc.value.detail["content_unavailable"] == ["input"]


@pytest.mark.parametrize("name", ["full", "gone"])
def test_items_v1_under_the_kill_switch_refuses_capture(principal, spans, name):
    with pinned_read_state(KILLED), pytest.raises(SkillsHubError) as exc:
        read_trace_source(principal=principal, trace_ref=spans.refs[name])
    assert exc.value.status == 503
    assert not any("FROM trajectory_items" in sql for sql in spans.statements)


def test_inline_row_reads_the_dev_statement_unchanged(principal, spans):
    with pinned_read_state(NOT_READY):
        dev = read_trace_source(principal=principal, trace_ref=spans.refs["inline"])
    with pinned_read_state(READY):
        ready = read_trace_source(principal=principal, trace_ref=spans.refs["inline"])
    assert dev == ready
    assert _texts(dev) == EXPECTED
    assert "payload_encoding" not in spans.statements[0]
