"""Insights evidence snapshots without a database.

``FakeClickHouse`` holds physical span versions and answers the four evidence
statements with the semantics their SQL asks for (project pin, latest version
by ``_version``, tombstones, exact identities, ClickHouse-side cuts), so these
tests exercise scope, versioning and caps as well as rendering.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from types import SimpleNamespace


from tracer.services import simulation_recordings as recordings
from tracer.services.trajectdb.trace_detail_reads import PhysicalSpanIdentity

PROJECT = "11111111-1111-4111-8111-111111111111"
ORG = "33333333-3333-4333-8333-333333333333"
OTHER_ORG = "44444444-4444-4444-8444-444444444444"
T0 = datetime(2026, 10, 1, 12, 0, 0)
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="


def span(trace, span_id, *, at=0.0, parent="", **fields):
    row = {
        "project_id": PROJECT,
        "trace_id": trace,
        "id": span_id,
        "start_time": T0 + timedelta(seconds=at),
        "parent_span_id": parent,
        "_version": 1,
        "is_deleted": 0,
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
        "input_gcs_url": None,
        "output_gcs_url": None,
    }
    row.update(fields)
    return row


def extra_value(extra, key):
    """``input.value`` as the statements extract it from attributes_extra: a
    string unescaped, null or absent empty, anything else compact JSON."""
    try:
        document = json.loads(extra)
    except ValueError:
        return ""
    if not isinstance(document, dict) or document.get(key) is None:
        return ""
    value = document[key]
    if isinstance(value, str):
        return value
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def extra_rest(extra):
    """attributes_extra without input.value/output.value, rebuilt compact as
    the content statement rebuilds it."""
    try:
        document = json.loads(extra)
    except ValueError:
        return extra
    copies = {"input.value", "output.value"}
    if not isinstance(document, dict) or not copies & set(document):
        return extra
    rest = {k: v for k, v in document.items() if k not in copies}
    return json.dumps(rest, separators=(",", ":"), ensure_ascii=False)


def attrs_cut(attrs, cut):
    """The content statement's shared allowance for string attributes:
    values by (length, key), kept whole until the allowance runs out."""
    kept, lengths, spent = {}, {}, 0
    for key, value in sorted(attrs.items(), key=lambda kv: (len(kv[1]), kv[0])):
        kept[key] = value[: max(0, cut - spent)]
        if spent + len(value) > cut:
            lengths[key] = len(value)
        spent += len(value)
    return kept, lengths


def recording_element(row):
    """What a stored row names, as the recording evidence statement returns
    it: its links, its provider call id, its simulation mark and its runs.
    ``None`` for a row that names nothing."""
    try:
        extra = json.loads(row["attributes_extra"])
    except ValueError:
        extra = {}
    attributes = {**row["attrs_string"], **(extra if isinstance(extra, dict) else {})}
    links, provider = recordings.span_call_links(attributes, metadata=row["metadata"])
    marked, runs = recordings._mark_and_runs(
        attributes, row["metadata"], row["resource_attrs"]
    )
    if not (links or provider or marked):
        return None
    runs = tuple(sorted(runs)) if marked else ()
    named = (tuple(sorted(links)), str(provider or ""), int(marked), runs)
    return (*named, 0, (), (), (), "")


class FakeClickHouse:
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

    def _recording(self, query, params):
        """The size probe and the evidence statement of the recording gate,
        over every stored version of each trace."""
        answers = []
        for project_id, trace_id in params["ev_pairs"]:
            stored = [
                row
                for row in self.rows
                if (row["project_id"], row["trace_id"]) == (project_id, trace_id)
            ]
            if not stored:
                continue
            answer = {
                "ev_project_id": project_id,
                "ev_trace_id": trace_id,
                **{name: "throw" for name, _ in recordings.PROBE_OVERFLOW_SETTINGS},
                "ev_final": 0,
                "ev_table_filters": "{}",
                "ev_limit": 0,
                "ev_offset": 0,
                "ev_result_filter": "",
            }
            if "AS ev_rows" in query:
                answer["ev_rows"] = len(stored)
            else:
                named = [e for e in map(recording_element, stored) if e is not None]
                answer["evidence_rows"] = len(named)
                answer["evidence"] = list(dict.fromkeys(named))
            answers.append(answer)
        return answers

    def execute_ch_query(
        self, query, params, *, timeout_ms, settings, server_execution_cap_ms=None
    ):
        kind = re.search(r"insights_evidence:(\w+)", query).group(1)
        if kind == "recording":
            self.recording_reads.append(query)
            if self.recording_error is not None:
                raise self.recording_error
            return SimpleNamespace(data=self._recording(query, params))
        # A cutoff is a parameter exactly when the statement reads by it.
        assert ("evidence_version_cutoff" in params) == (
            "_version <= %(evidence_version_cutoff)s OR is_deleted = 1" in query
        )
        self.calls.append(
            SimpleNamespace(
                kind=kind,
                query=query,
                params=params,
                timeout_ms=timeout_ms,
                cap_ms=server_execution_cap_ms,
            )
        )
        if self.delay is not None:
            self.delay(kind)
        if self.error is not None:
            raise self.error
        limit = re.findall(r"LIMIT (\d+)", query)
        data = getattr(self, f"_{kind}")(query, params)
        if kind != "content" and limit:
            data = data[: int(limit[-1])]
        return SimpleNamespace(data=data)

    def _latest(self, params, keep=lambda row: True):
        cutoff = params.get("evidence_version_cutoff")
        latest = {}
        for row in self.rows:
            if row["project_id"] != params["evidence_project_id"] or not keep(row):
                continue
            if (
                cutoff is not None
                and row["_version"] > cutoff
                and not row["is_deleted"]
            ):
                # Versions written by the cutoff, and tombstones written since.
                continue
            key = (row["trace_id"], row["id"], row["start_time"])
            if key not in latest or row["_version"] > latest[key]["_version"]:
                latest[key] = row
        return list(latest.values())

    def _roster(self, query, params):
        column = re.search(r"AND (\w+) IN %\(evidence_lookup_ids\)s", query).group(1)
        ids = set(params["evidence_lookup_ids"])
        candidates = {
            row["trace_id"]
            for row in self.rows
            if row["project_id"] == params["evidence_project_id"]
            and str(row.get(column)) in ids
        }
        since, until = params.get("evidence_since"), params.get("evidence_until")
        roots = self._latest(
            params,
            lambda r: (
                r["trace_id"] in candidates
                and not r["parent_span_id"]
                and (since is None or r["start_time"] >= since)
                and (until is None or r["start_time"] <= until)
            ),
        )
        live = [r for r in roots if not r["is_deleted"] and str(r.get(column)) in ids]
        live.sort(key=lambda r: (r["start_time"], r["trace_id"]), reverse=True)
        return [
            {
                "trace_id": r["trace_id"],
                "start_time": r["start_time"],
                "trace_session_id": r["trace_session_id"],
                "end_user_id": r["end_user_id"],
                "org_id": r["org_id"],
            }
            for r in live
        ]

    def _trace_stats(self, query, params):
        traces = set(params["evidence_trace_ids"])
        stats = {}
        for row in self._latest(params, lambda r: r["trace_id"] in traces):
            if row["is_deleted"]:
                continue
            item = stats.setdefault(
                row["trace_id"],
                {
                    "trace_id": row["trace_id"],
                    "span_count": 0,
                    "error_count": 0,
                    "trace_start": row["start_time"],
                    "trace_end": row["end_time"] or row["start_time"],
                },
            )
            item["span_count"] += 1
            item["error_count"] += row["status"].upper() == "ERROR"
            item["trace_start"] = min(item["trace_start"], row["start_time"])
            item["trace_end"] = max(item["trace_end"], row["end_time"] or T0)
        return sorted(stats.values(), key=lambda r: r["trace_id"])

    def _identity(self, query, params):
        traces = set(params["evidence_trace_ids"])
        rows = self._latest(params, lambda r: r["trace_id"] in traces)
        rows.sort(key=lambda r: (r["trace_id"], r["start_time"], r["id"]))

        def key_bytes(r):
            return sum(
                len(key.encode()) + overhead
                for column, overhead in (
                    ("attrs_string", 16),
                    ("attrs_number", 24),
                    ("attrs_bool", 16),
                )
                for key in r[column]
            )

        return [
            {
                "trace_id": r["trace_id"],
                "span_id": r["id"],
                "start_time": r["start_time"],
                "parent_span_id": r["parent_span_id"],
                "observation_type": r["observation_type"],
                "status": r["status"],
                "input_chars": len(r["input"]),
                "output_chars": len(r["output"]),
                "extra_bytes": len(r["attributes_extra"].encode()),
                "input_value_chars": len(
                    extra_value(r["attributes_extra"], "input.value")
                ),
                "output_value_chars": len(
                    extra_value(r["attributes_extra"], "output.value")
                ),
                "events_bytes": len(r["span_events"].encode()),
                "attrs_value_bytes": sum(
                    len(v.encode()) for v in r["attrs_string"].values()
                ),
                "attrs_key_bytes": key_bytes(r),
                "metadata_bytes": len(json.dumps(r["metadata"]).encode()),
                "status_bytes": len(r["status_message"].encode()),
                "latest_is_deleted": r["is_deleted"],
                "latest_version": r["_version"],
            }
            for r in rows
        ]

    def _content(self, query, params):
        wanted = set(params["evidence_span_identities"])
        cut = params["evidence_heavy_chars"]
        status_cut = params["evidence_status_chars"]
        # A scalar-only read selects no heavy column (the statement says so).
        assert ("AS input," in query) == (cut > 0)

        def micros(row):
            return PhysicalSpanIdentity(
                PROJECT, row["trace_id"], row["id"], row["start_time"]
            ).start_us

        rows = self._latest(
            params, lambda r: (r["trace_id"], r["id"], micros(r)) in wanted
        )
        out = []
        for r in rows:
            if r["is_deleted"]:
                continue
            metadata = json.dumps(r["metadata"], separators=(",", ":"))
            resources = json.dumps(r["resource_attrs"], separators=(",", ":"))
            row = {
                "trace_id": r["trace_id"],
                "id": r["id"],
                "start_time": r["start_time"],
                "parent_span_id": r["parent_span_id"],
                "name": r["name"],
                "observation_type": r["observation_type"],
                "end_time": r["end_time"],
                "model": r["model"],
                "provider": r["provider"],
                "latency_ms": r["latency_ms"],
                "prompt_tokens": r["prompt_tokens"],
                "completion_tokens": r["completion_tokens"],
                "total_tokens": r["total_tokens"],
                "cost": r["cost"],
                "status": r["status"],
                "status_message": r["status_message"][:status_cut],
                "status_message_chars": len(r["status_message"]),
                "trace_session_id": r["trace_session_id"],
                "end_user_id": r["end_user_id"],
                "org_id": r["org_id"],
                "input_offloaded": bool(r["input_gcs_url"]),
                "output_offloaded": bool(r["output_gcs_url"]),
            }
            if cut > 0:
                rest = extra_rest(r["attributes_extra"])
                kept, cut_lengths = attrs_cut(r["attrs_string"], cut)
                row.update(
                    input=r["input"][:cut],
                    input_chars=len(r["input"]),
                    output=r["output"][:cut],
                    output_chars=len(r["output"]),
                    span_events=r["span_events"][:cut],
                    span_events_chars=len(r["span_events"]),
                    attributes_extra=rest[:cut],
                    attributes_extra_chars=len(rest),
                    metadata_json=metadata[:cut],
                    metadata_chars=len(metadata),
                    resource_attrs_json=resources[:cut],
                    resource_attrs_chars=len(resources),
                    attrs_string=kept,
                    attrs_string_cut=cut_lengths,
                    attrs_string_chars=sum(map(len, r["attrs_string"].values())),
                    attrs_number=r["attrs_number"],
                    attrs_bool=r["attrs_bool"],
                )
                for name in ("input", "output"):
                    value = extra_value(r["attributes_extra"], f"{name}.value")
                    copy = value == r[name]
                    row[f"{name}_value"] = "" if copy else value[:cut]
                    row[f"{name}_value_chars"] = 0 if copy else len(value)
            out.append(row)
        out.sort(key=lambda r: (r["trace_id"], r["start_time"], r["id"]))
        return out[1:] if self.drop_content_row else out
