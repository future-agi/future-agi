"""Insights evidence snapshots without a database.

``FakeClickHouse`` stands in for ``TrajectDbQueryService``: it holds the states
of the spans that were written and answers the statements of
``evidence_reads`` and of the recording evidence read with the semantics their
SQL asks for (project pin, one state per span, the arrival cutoff, exact ids,
cuts made by the server), so the broker and store tests exercise scope and caps
as well as rendering. The tests here hold it to that, the last one against the
test server.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from ee.agenthub.insights import evidence
from ee.agenthub.insights.evidence_reads import STORAGE_ATTRIBUTES, epoch_ns
from tracer.services import simulation_recordings as recordings
from tracer.services.trajectdb.query_builders import session_trace_evidence
from tracer.tests._tdb_doubles import query_result

PROJECT = "11111111-1111-4111-8111-111111111111"
ORG = "33333333-3333-4333-8333-333333333333"
OTHER_ORG = "44444444-4444-4444-8444-444444444444"
T0 = datetime(2026, 10, 1, 12, 0, 0)
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="


def span(trace, span_id, *, at=0.0, parent="", **fields):
    """One written state of a span. A higher ``_version`` replaces it, one with
    ``is_deleted`` removes it, and it arrived at ``ingested_at_ns``, or when it
    started."""
    row = {
        "project_id": PROJECT,
        "trace_id": trace,
        "id": span_id,
        "start_time": T0 + timedelta(seconds=at),
        "parent_span_id": parent,
        "_version": 1,
        "is_deleted": 0,
        "ingested_at_ns": None,
        "name": span_id,
        "observation_type": "span",
        "end_time": T0 + timedelta(seconds=at + 1),
        "input": "",
        "output": "",
        "model": "",
        "provider": "",
        "latency_ms": 1000,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "cost": 0.0,
        "status": "OK",
        "status_message": "",
        "span_events": "[]",
        "attributes_extra": "{}",
        "metadata": {},
        "resource_attrs": {},
        "attrs_string": {},
        "attrs_number": {},
        "attrs_bool": {},
        "trace_session_id": None,
        "end_user_id": None,
        "org_id": ORG,
    }
    row.update(fields)
    return row


def compact(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def object_text(value):
    """A JSON column as text; an empty object is stored as nothing."""
    return compact(value) if value else ""


def extra_object(row):
    try:
        document = json.loads(row["attributes_extra"])
    except ValueError:
        return {}
    return document if isinstance(document, dict) else {}


def extra_value(row, key):
    """``input.value`` as the statements extract it from attributes_extra: a
    string unescaped, null or absent empty, anything else compact JSON."""
    value = extra_object(row).get(key)
    if value is None:
        return ""
    return value if isinstance(value, str) else compact(value)


def extra_rest(row):
    """attributes_extra without input.value/output.value, rebuilt compact as
    the content statement rebuilds it."""
    document = extra_object(row)
    copies = {"input.value", "output.value"}
    if not copies & set(document):
        return row["attributes_extra"]
    return compact({k: v for k, v in document.items() if k not in copies})


def sent_attributes(row):
    """The sender's attributes: numbers are stored as floats and read back as
    whole numbers where they are."""
    numbers = {
        key: int(value) if float(value).is_integer() else value
        for key, value in row["attrs_number"].items()
    }
    held = {**row["attrs_string"], **numbers, **row["attrs_bool"]}
    return {key: held[key] for key in held if key not in STORAGE_ATTRIBUTES}


def attribute_text(value):
    return value if isinstance(value, str) else json.dumps(value)


def attribute_columns(row, cut):
    """``attr_keys``, ``attr_sizes`` and ``attr_values`` of the content
    statement: smallest first, each cut at the allowance, and nothing of those
    past it."""
    held = {k: v for k, v in sent_attributes(row).items() if k not in extra_object(row)}
    ranked = sorted((len(attribute_text(value)), key) for key, value in held.items())
    total, spent, values = sum(size for size, _ in ranked), 0, []
    for size, key in ranked:
        if size > 32 and total > cut and spent >= cut:
            values.append("")
        elif size > cut:
            values.append(attribute_text(held[key])[:cut])
        else:
            values.append(json.dumps(held[key], ensure_ascii=False))
        spent += size
    return {
        "attr_keys": [key for _, key in ranked],
        "attr_sizes": [size for size, _ in ranked],
        "attr_values": values,
    }


def recording_span_row(row):
    """A stored span as the recording evidence statement returns it."""

    def raw(source, key):
        return compact(source[key]) if source.get(key) is not None else ""

    held = {
        "a": {**row["attrs_string"], **row["attrs_number"], **row["attrs_bool"]},
        "x": extra_object(row),
    }
    values = session_trace_evidence._VALUES
    answer = {
        "ev_part": "span",
        "ev_values": [raw(held["a"], key) for key in values],
        "ev_extra": [raw(held["x"], key) for key in values],
        "ev_metadata": object_text(row["metadata"]),
        "ev_resource": object_text(row["resource_attrs"]),
    }
    for index, key in enumerate(session_trace_evidence._CONTAINERS):
        for source, attributes in held.items():
            value = attributes.get(key)
            whole = isinstance(value, dict)
            answer[f"ev_{source}{index}_fields"] = (
                [raw(value, name) for name in session_trace_evidence._FIELDS]
                if whole
                else []
            )
            answer[f"ev_{source}{index}_text"] = "" if whole else raw(attributes, key)
    return answer


def recorded_names(row):
    """What a written state named, as its writer records it for good: the
    ``simulation_recording_provenance`` row, or ``None``."""
    return recordings.provenance_row(
        {
            "project_id": row["project_id"],
            "trace_id": row["trace_id"],
            "span_id": row["id"],
        },
        {
            "span_attributes": {**sent_attributes(row), **extra_object(row)},
            "metadata": row["metadata"],
            "resource_attributes": row["resource_attrs"],
        },
    )


class FakeClickHouse:
    """``TrajectDbQueryService`` over ``rows`` (``span``). ``calls`` holds the
    unit's own statements and ``recording_reads`` those of its recording gate.
    """

    def __init__(
        self,
        rows,
        *,
        drop_content_row=False,
        error=None,
        delay=None,
        recording_error=None,
    ):
        self.rows = list(rows)
        self.calls = []
        self.recording_reads = []  # apart: not one of the unit's own statements
        self.drop_content_row = drop_content_row
        self.error = error
        self.delay = delay
        self.recording_error = recording_error

    def execute(self, sql, params=None, *, timeout_ms=None, max_response_bytes=None):
        params = dict(params or {})
        kind = re.search(r"insights_evidence:(\w+)", sql).group(1)
        # Every read ends with the unit's deadline.
        assert timeout_ms > 0
        if kind == "recording":
            self.recording_reads.append(sql)
            assert max_response_bytes == recordings.EVIDENCE_MAX_RESULT_BYTES
            if self.recording_error is not None:
                raise self.recording_error
            return query_result(self._recording(sql, params))
        # Scoped to the run's project and to live spans, in every branch.
        branches = sql.count("FROM spans")
        assert branches > 0
        assert sql.count("project_id = %(evidence_project_id)s") == branches
        assert sql.count("is_deleted = 0") == branches
        # A cutoff is a parameter exactly when the statement reads by it.
        assert ("evidence_ingest_cutoff" in params) == (
            "%(evidence_ingest_cutoff)s" in sql
        )
        self.calls.append(
            SimpleNamespace(kind=kind, query=sql, params=params, timeout_ms=timeout_ms)
        )
        if self.delay is not None:
            self.delay(kind)
        if self.error is not None:
            raise self.error
        rows = getattr(self, f"_{kind}")(sql, params)
        if limit := re.findall(r"LIMIT (\d+)", sql):
            rows = rows[: int(limit[-1])]
        return query_result(rows)

    # -- the store ------------------------------------------------------------

    def _live(self, project_id):
        """The one state each live span of the project has."""
        states = {}
        for row in self.rows:
            key = (row["trace_id"], row["id"])
            if row["project_id"] == project_id and (
                key not in states or row["_version"] > states[key]["_version"]
            ):
                states[key] = row
        return [row for row in states.values() if not row["is_deleted"]]

    @staticmethod
    def _arrived(row):
        arrived = row["ingested_at_ns"]
        return epoch_ns(row["start_time"]) if arrived is None else arrived

    def _in_scope(self, sql, params):
        """The live spans the statement's own scope reads."""
        rows = self._live(params["evidence_project_id"])
        if "<= %(evidence_ingest_cutoff)s" in sql:
            cutoff = params["evidence_ingest_cutoff"]
            rows = [row for row in rows if self._arrived(row) <= cutoff]
        return rows

    def _named(self, sql, params):
        """The spans of a ``UNION ALL`` of single traces, in no useful order."""
        found = []
        for index in range(sql.count("UNION ALL") + 1):
            trace = params[f"evidence_trace_{index}"]
            ids = params.get(f"evidence_spans_{index}")
            assert (ids is None) == (f"%(evidence_spans_{index})s" not in sql)
            found += [
                row
                for row in self._in_scope(sql, params)
                if row["trace_id"] == trace and (ids is None or row["id"] in ids)
            ]
        return found[::-1]

    # -- the recording gate -----------------------------------------------------

    def _recording(self, sql, params):
        """The size probe, the evidence and the provenance statement."""
        projects, traces = params["ev_key_projects"], params["ev_key_traces"]
        answers = []
        for project_id in projects:
            live = self._live(project_id)
            for trace_id in traces:
                key = {"ev_project_id": project_id, "ev_trace_id": trace_id}
                spans = [row for row in live if row["trace_id"] == trace_id]
                if recordings.PROVENANCE_TABLE in sql:
                    # Every state ever written, replaced and deleted ones too.
                    answers += [
                        {**key, **{n: named[n] for n in recordings._PROVENANCE_COLUMNS}}
                        for row in self.rows
                        if (row["project_id"], row["trace_id"])
                        == (project_id, trace_id)
                        and (named := recorded_names(row)) is not None
                    ]
                elif not spans:
                    continue
                elif "AS ev_rows" in sql:
                    answers.append({**key, "ev_rows": len(spans)})
                else:
                    found = [{**key, **recording_span_row(row)} for row in spans]
                    answers += [{**found[0], "ev_part": "trace"}, *found]
        return answers

    # -- the unit's statements ----------------------------------------------------

    def _roster(self, sql, params):
        column = re.search(r"AND (\w+) IN %\(evidence_lookup_ids\)s", sql).group(1)
        ids = set(params["evidence_lookup_ids"])
        since = params.get("evidence_since_ns")
        until = params.get("evidence_until_ns")
        roots = [
            row
            for row in self._in_scope(sql, params)
            if str(row[column]) in ids
            and not row["parent_span_id"]
            and (since is None or epoch_ns(row["start_time"]) >= since)
            and (until is None or epoch_ns(row["start_time"]) <= until)
        ]
        roots.sort(key=lambda r: (r["start_time"], r["trace_id"]), reverse=True)
        return [
            {
                "trace_id": row["trace_id"],
                "start_ns": epoch_ns(row["start_time"]),
                "trace_session_id": row["trace_session_id"],
                "end_user_id": row["end_user_id"],
                "org_id": row["org_id"],
            }
            for row in roots
        ]

    @staticmethod
    def _end_ns(row):
        """An absent end time is stored as the start time."""
        return epoch_ns(row["end_time"] or row["start_time"])

    def _stats(self, rows):
        stats = {}
        for row in rows:
            start, end = epoch_ns(row["start_time"]), self._end_ns(row)
            item = stats.setdefault(
                row["trace_id"],
                {
                    "trace_id": row["trace_id"],
                    "span_count": 0,
                    "error_count": 0,
                    "trace_start_ns": start,
                    "trace_end_ns": end,
                },
            )
            item["span_count"] += 1
            item["error_count"] += row["status"] in ("ERROR", "Error", "error")
            item["trace_start_ns"] = min(item["trace_start_ns"], start)
            item["trace_end_ns"] = max(item["trace_end_ns"], end)
        return stats

    def _trace_stats(self, sql, params):
        # Not read as of the cutoff: it counts the spans that came later.
        assert "<= %(evidence_ingest_cutoff)s" not in sql
        traces = set(params["evidence_trace_ids"])
        rows = [r for r in self._in_scope(sql, params) if r["trace_id"] in traces]
        cutoff = params.get("evidence_ingest_cutoff")
        late = [
            row["trace_id"]
            for row in rows
            if cutoff is not None and self._arrived(row) > cutoff
        ]
        return [
            {**item, "late_spans": late.count(trace)}
            for trace, item in self._stats(rows).items()
        ]

    def _trace_stats_as_of(self, sql, params):
        return list(self._stats(self._named(sql, params)).values())

    def _identity(self, sql, params):
        return [
            {
                "trace_id": row["trace_id"],
                "span_id": row["id"],
                "start_ns": epoch_ns(row["start_time"]),
                "parent_id": row["parent_span_id"] or "",
                "span_kind": row["observation_type"],
                "status": row["status"],
                "span_version": row["_version"],
            }
            for row in self._named(sql, params)
        ]

    def _sizes(self, sql, params):
        return [
            {
                "trace_id": row["trace_id"],
                "span_id": row["id"],
                "input_chars": len(row["input"]),
                "output_chars": len(row["output"]),
                "extra_bytes": len(row["attributes_extra"].encode()),
                "input_value_chars": len(extra_value(row, "input.value")),
                "output_value_chars": len(extra_value(row, "output.value")),
                "events_bytes": len(row["span_events"].encode()),
                "attrs_value_bytes": sum(
                    len(attribute_text(v).encode())
                    for v in sent_attributes(row).values()
                ),
                "attrs_key_bytes": sum(
                    len(key.encode()) + 24 for key in sent_attributes(row)
                ),
                "metadata_bytes": len(object_text(row["metadata"]).encode()),
                "status_bytes": len(row["status_message"].encode()),
            }
            for row in self._named(sql, params)
        ]

    def _content(self, sql, params):
        cut = params.get("evidence_heavy_chars", 0)
        # A scalar-only read selects no heavy column (the statement says so).
        assert ("AS input," in sql) == (cut > 0)
        out = []
        for row in self._named(sql, params):
            stored_total = row["prompt_tokens"] + row["completion_tokens"]
            reported = row["total_tokens"]
            answer = {
                "trace_id": row["trace_id"],
                "span_id": row["id"],
                "start_ns": epoch_ns(row["start_time"]),
                "end_ns": self._end_ns(row),
                "name": row["name"],
                "model": row["model"],
                "provider": row["provider"],
                "duration_ms": row["latency_ms"],
                "input_tokens": row["prompt_tokens"],
                "output_tokens": row["completion_tokens"],
                "total_tokens": stored_total,
                "reported_total_tokens": (
                    None if reported == stored_total else str(reported)
                ),
                "cost_usd": row["cost"],
                "status": row["status"],
                "status_message": row["status_message"][
                    : params["evidence_status_chars"]
                ],
                "status_message_chars": len(row["status_message"]),
                "trace_session_id": row["trace_session_id"],
                "end_user_id": row["end_user_id"],
                "org_id": row["org_id"],
            }
            if cut > 0:
                texts = {
                    "input": (row["input"], "input_chars"),
                    "output": (row["output"], "output_chars"),
                    "span_events": (row["span_events"], "span_events_chars"),
                    "attributes_extra": (extra_rest(row), "attributes_extra_chars"),
                    "metadata_json": (object_text(row["metadata"]), "metadata_chars"),
                    "resource_attrs_json": (
                        object_text(row["resource_attrs"]),
                        "resource_attrs_chars",
                    ),
                }
                for name in ("input", "output"):
                    value = extra_value(row, f"{name}.value")
                    texts[f"{name}_value"] = (
                        "" if value == row[name] else value,
                        f"{name}_value_chars",
                    )
                for name, (text, chars) in texts.items():
                    answer[name], answer[chars] = text[:cut], len(text)
                answer.update(attribute_columns(row, cut))
            out.append(answer)
        return out[1:] if self.drop_content_row else out


# --- What the stand-in is held to ------------------------------------------------

CALL_LINK = recordings.SIMULATOR_CALL_EXECUTION_KEYS[0]
PAGE = "https://docs.example.com/page"


def build(analytics, project=PROJECT, **options):
    return evidence.build_unit_snapshot(
        analytics=analytics,
        project_id=project,
        organization_id=ORG,
        kind="trace",
        key="T1",
        now=datetime(2026, 12, 1, tzinfo=UTC),
        **options,
    )


@pytest.fixture
def no_call_keeps_recordings(monkeypatch):
    """The Postgres side of the gate: every call named keeps no recordings."""
    from simulate.utils import recording_visibility

    stubs = {
        "resolve_provider_call_ids": lambda *_: {},
        "withheld_linked_call_ids": lambda ids, *_: set(ids),
        "linked_call_recording_urls": lambda ids, *_: dict.fromkeys(ids, frozenset()),
    }
    for name, stub in stubs.items():
        monkeypatch.setattr(recording_visibility, name, stub)


def test_a_span_of_another_project_is_in_no_read(no_call_keeps_recordings):
    other = str(uuid.uuid4())
    rows = [
        span("T1", "mine", output="mine only"),
        span("T1", "theirs", project_id=other, output="theirs only"),
    ]

    mine = json.dumps(build(FakeClickHouse(rows)).document)
    theirs = json.dumps(build(FakeClickHouse(rows), other).document)

    assert "mine only" in mine and "theirs only" not in mine
    assert "theirs only" in theirs and "mine only" not in theirs
    with pytest.raises(evidence.EvidenceNotFound):
        build(FakeClickHouse(rows), str(uuid.uuid4()))


def test_a_statement_without_the_project_or_live_scope_is_refused():
    fake = FakeClickHouse([span("T1", "root")])
    for scope in ("is_deleted = 0", "project_id = %(evidence_project_id)s"):
        with pytest.raises(AssertionError):
            fake.execute(
                "/* insights_evidence:identity */ SELECT * FROM spans"
                f" WHERE {scope} AND trace_id = %(evidence_trace_0)s",
                {"evidence_project_id": PROJECT, "evidence_trace_0": "T1"},
                timeout_ms=1_000,
            )


@pytest.mark.parametrize(
    "project", [PROJECT, str(uuid.UUID(int=9))], ids=["own", "other"]
)
def test_a_link_a_replaced_state_named_withholds_its_own_trace_only(
    no_call_keeps_recordings, project
):
    fake = FakeClickHouse(
        [
            span("T1", "root", output=f"see {PAGE}"),
            span(
                "T1",
                "call",
                project_id=project,
                attrs_string={CALL_LINK: str(uuid.uuid4())},
            ),
            span("T1", "call", project_id=project, _version=2),
        ]
    )

    document = json.dumps(build(fake).document)

    assert (PAGE in document) == (project != PROJECT)
    assert fake.recording_reads


def test_a_span_that_arrived_after_the_cutoff_is_left_out(no_call_keeps_recordings):
    as_of = T0 + timedelta(hours=1)
    late = {"output": "came late", "ingested_at_ns": epoch_ns(as_of) + 1}
    fake = FakeClickHouse([span("T1", "root"), span("T1", "late", at=2, **late)])

    names = [s["name"] for s in build(fake, as_of=as_of).document["manifest"]["spans"]]

    assert names == ["root"]
    assert "trace_stats_as_of" in [call.kind for call in fake.calls]


@pytest.mark.integration
def test_the_test_server_gives_the_same_snapshot(no_call_keeps_recordings):
    from tracer.services.trajectdb.query_service import TrajectDbQueryService
    from tracer.services.trajectdb.writers.adapter import ROOT_MARK, TAGS_MARK
    from tracer.tests._tdb_seed import seed_spans

    project = str(uuid.uuid4())
    created = T0.replace(tzinfo=UTC)
    rows = [
        span(
            "T1",
            "root",
            project_id=project,
            input='{"question": "why"}',
            output="because",
            model="m-1",
            provider="p-1",
            prompt_tokens=3,
            completion_tokens=4,
            total_tokens=7,
            cost=0.25,
            attrs_string={"note": "é" * 40, "page": "https://docs.example.com/p"},
            attrs_number={"score": 0.5, "count": 3.0},
            attrs_bool={"cached": True},
            metadata={"team": "blue"},
            resource_attrs={"host": "h-1"},
        ),
        span(
            "T1",
            "tool",
            at=2,
            parent="root",
            project_id=project,
            observation_type="tool",
            status="ERROR",
            status_message="card declined",
            end_time=None,
            latency_ms=0,
        ),
        span("T1", "twin", project_id=str(uuid.uuid4()), output="another project"),
    ]
    for row in rows:
        row["_version"] = epoch_ns(created)
    seed_spans(
        {
            **{k: v for k, v in row.items() if not k.startswith("attrs_")},
            "start_time": row["start_time"].replace(tzinfo=UTC),
            "end_time": row["end_time"] and row["end_time"].replace(tzinfo=UTC),
            "created_at": created,
            "span_attributes": sent_attributes(row),
            "resource_attributes": row["resource_attrs"],
        }
        for row in rows
    )
    for row in rows:
        # What the writer adds to the attributes of every span.
        marks = {ROOT_MARK: str(int(not row["parent_span_id"])), TAGS_MARK: "[]"}
        row["attrs_string"] = {**row["attrs_string"], **marks}

    stood_in = build(FakeClickHouse(rows), project)
    served = build(TrajectDbQueryService(), project)

    assert "because" in json.dumps(served.document)
    assert stood_in.document == served.document
    assert stood_in.query_count == served.query_count
