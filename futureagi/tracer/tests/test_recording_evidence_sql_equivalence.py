"""Equivalence and structure tests for the staged recording evidence SQL.

Verifies that the staged inner-SELECT evidence query produces the exact same
ClickHouse tuples as the pre-change ``WITH ... ev_out`` statement across every
positive, negative, fallback, and edge-case vector on the real v2 ``spans``
schema, while computing each intermediate expression once without ``WITH``
alias re-expansion, ``JSONType`` probes, or nested ``arrayElement(arrayMap``
wrappers.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.services import simulation_recordings as sr
from tracer.services.clickhouse.v2.apply_schema_rewriter import split_statements
from tracer.services.clickhouse.v2.query_builders.session_trace_evidence import (
    SessionCell,
    session_trace_evidence_query,
)
from tracer.tests import test_recording_trace_evidence as ev_tests
from tracer.tests._base_list_parity import filters as session_filters

START = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
WALL_MS = 60_000


# --- Frozen pre-change statement builder (reference oracle) ------------------


def _legacy_json_args(doc: str, path: Sequence[str]) -> str:
    if not path:
        return doc
    return doc + ", " + ", ".join(sr._sql_text(part) for part in path)


def _legacy_json_text(doc: str, path: Sequence[str]) -> str:
    args = _legacy_json_args(doc, path)
    kind = f"JSONType({args})"
    return (
        f"multiIf({kind} = 'String', JSONExtractString({args}), "
        f"{kind} = 'Null', '', "
        f"{kind} = 'Bool', if(JSONExtractBool({args}) = 1, 'True', 'False'), "
        f"JSONExtractRaw({args}))"
    )


def _legacy_json_truthy(doc: str, path: Sequence[str]) -> str:
    args = _legacy_json_args(doc, path)
    kind = f"JSONType({args})"
    return (
        f"multiIf({kind} = 'String', JSONExtractString({args}) != '', "
        f"{kind} = 'Bool', JSONExtractBool({args}) = 1, "
        f"{kind} IN ('Int64', 'UInt64', 'Double'), JSONExtractFloat({args}) != 0, "
        f"{kind} IN ('Array', 'Object'), JSONLength({args}) > 0, "
        "0)"
    )


def _legacy_json_links(doc: str) -> list[str]:
    keys = sr.SIMULATOR_CALL_EXECUTION_KEYS
    links = [_legacy_json_text(doc, (key,)) for key in keys]
    for key in sr._NESTED_LINK_KEYS:
        path = (*sr._NESTED_LINK_PARENT, key)
        links.append(
            f"if({_legacy_json_truthy(doc, path)}, {_legacy_json_text(doc, path)}, '')"
        )
    return links


def _legacy_json_origin(doc: str) -> str:
    flat = _legacy_json_truthy(doc, (sr._MARK_PREFIX + sr._MARK_ORIGIN,))
    nested = _legacy_json_truthy(doc, (*sr._MARK_PARENT, sr._MARK_ORIGIN))
    return f"({flat} OR {nested})"


def _legacy_json_references(doc: str) -> list[str]:
    references = []
    for run_field in sr._RUN_REFERENCE_FIELDS:
        for path in ((sr._MARK_PREFIX + run_field,), (*sr._MARK_PARENT, run_field)):
            references.append(
                f"tuple({sr._sql_text(run_field)}, "
                f"if({_legacy_json_truthy(doc, path)}, "
                f"{_legacy_json_text(doc, path)}, ''))"
            )
    return references


def _legacy_attribute_text(key: str) -> str:
    k = sr._sql_text(key)
    return (
        f"multiIf(JSONHas(ev_xo, {k}), {_legacy_json_text('ev_xo', (key,))}, "
        f"mapContains(attrs_bool, {k}), "
        f"if(attrs_bool[{k}] != 0, 'True', 'False'), "
        f"mapContains(attrs_number, {k}), toString(attrs_number[{k}]), "
        f"attrs_string[{k}])"
    )


def _legacy_attribute_truthy(key: str) -> str:
    k = sr._sql_text(key)
    return (
        f"multiIf(JSONHas(ev_xo, {k}), {_legacy_json_truthy('ev_xo', (key,))}, "
        f"mapContains(attrs_bool, {k}), attrs_bool[{k}] != 0, "
        f"mapContains(attrs_number, {k}), attrs_number[{k}] != 0, "
        f"attrs_string[{k}] != '')"
    )


def _legacy_container_input(key: str, text_flag: str) -> str:
    k = sr._sql_text(key)
    kind = f"JSONType(ev_xo, {k})"
    return (
        f"multiIf(JSONHas(ev_xo, {k}), "
        f"multiIf({kind} = 'Object', JSONExtractRaw(ev_xo, {k}), "
        f"{kind} = 'String' AND ev_c_x, JSONExtractString(ev_xo, {k}), ''), "
        f"mapContains(attrs_bool, {k}) OR mapContains(attrs_number, {k}), '', "
        f"{text_flag}, attrs_string[{k}], '')"
    )


def _legacy_let(names: Sequence[str], values: Sequence[str], body: str) -> str:
    head = names[0] if len(names) == 1 else "(" + ", ".join(names) + ")"
    arrays = ", ".join(f"[{value}]" for value in values)
    return f"arrayElement(arrayMap({head} -> {body}, {arrays}), 1)"


def _legacy_decoded_sql() -> str:
    inner = (
        "if(ev_t != '' AND isValidJSON(ev_t) AND JSONType(ev_t) = 'String', "
        "trimBoth(JSONExtractString(ev_t)), '')"
    )
    body = (
        "tuple(multiIf(ev_t = '' OR NOT isValidJSON(ev_t), '{}', "
        "JSONType(ev_t) = 'Object', ev_t, "
        "ev_s != '' AND isValidJSON(ev_s) AND JSONType(ev_s) = 'Object', ev_s, "
        "'{}'), "
        "(ev_t != '' AND NOT isValidJSON(ev_t) AND position(ev_t, '{') > 0) "
        "OR (ev_s != '' AND NOT isValidJSON(ev_s) AND position(ev_s, '{') > 0))"
    )
    return _legacy_let(["ev_s"], [inner], body)


def _legacy_found_sql() -> str:
    attribute_links = [
        _legacy_attribute_text(key) for key in sr.SIMULATOR_CALL_EXECUTION_KEYS
    ]
    for key in sr._NESTED_LINK_KEYS:
        path = (*sr._NESTED_LINK_PARENT, key)
        attribute_links.append(
            f"if({_legacy_json_truthy('ev_xo', path)}, "
            f"{_legacy_json_text('ev_xo', path)}, '')"
        )
    document_links = "ev_doc -> [" + ", ".join(_legacy_json_links("ev_doc")) + "]"
    attribute_part = (
        "arrayConcat(["
        + ", ".join(attribute_links)
        + f"], arrayFlatten(arrayMap({document_links}, "
        "[ev_o_eval, ev_o_raw, ev_o_meta])))"
    )
    metadata_part = f"arrayFlatten(arrayMap({document_links}, [ev_m]))"
    links = (
        "arraySort(arrayDistinct(arrayFilter(ev_link -> ev_link != '', "
        f"arrayConcat(if(ev_fb, emptyArrayString(), {attribute_part}), "
        f"{metadata_part}))))"
    )
    provider_ids = ", ".join(
        _legacy_json_text("ev_o_raw", (key,)) for key in sr.PROVIDER_CALL_ID_KEYS
    )
    provider = f"if(ev_fb, '', arrayFirst(ev_id -> ev_id != '', [{provider_ids}]))"
    origin_key = sr._MARK_PREFIX + sr._MARK_ORIGIN
    origin = (
        f"(NOT ev_fb AND ({_legacy_attribute_truthy(origin_key)} OR "
        f"{_legacy_json_truthy('ev_xo', (*sr._MARK_PARENT, sr._MARK_ORIGIN))})) "
        f"OR {_legacy_json_origin('ev_m')} OR {_legacy_json_origin('ev_r')}"
    )
    attribute_references = []
    for run_field in sr._RUN_REFERENCE_FIELDS:
        flat = sr._MARK_PREFIX + run_field
        nested = (*sr._MARK_PARENT, run_field)
        attribute_references.append(
            f"tuple({sr._sql_text(run_field)}, "
            f"if({_legacy_attribute_truthy(flat)}, "
            f"{_legacy_attribute_text(flat)}, ''))"
        )
        attribute_references.append(
            f"tuple({sr._sql_text(run_field)}, "
            f"if({_legacy_json_truthy('ev_xo', nested)}, "
            f"{_legacy_json_text('ev_xo', nested)}, ''))"
        )
    empty_references = f"CAST([], '{sr._REFERENCE_ARRAY}')"
    references = (
        "if(ev_origin OR ev_fb, arraySort(arrayDistinct(arrayFilter("
        "ev_ref -> tupleElement(ev_ref, 2) != '', arrayConcat("
        f"if(ev_fb, {empty_references}, [{', '.join(attribute_references)}]), "
        f"[{', '.join(_legacy_json_references('ev_m'))}], "
        f"[{', '.join(_legacy_json_references('ev_r'))}])))), {empty_references})"
    )
    element = (
        "CAST(tuple(ev_links, ev_provider, toUInt8(ev_origin), "
        f"{references}, toUInt8(ev_fb), "
        f"{sr._fallback_pairs('attrs_string', 'String')}, "
        f"{sr._fallback_pairs('attrs_number', 'Float64')}, "
        f"{sr._fallback_pairs('attrs_bool', 'UInt8')}, "
        f"if(ev_fb, attributes_extra, '')), '{sr._ELEMENT_TYPE}')"
    )
    hit = "ev_fb OR notEmpty(ev_links) OR ev_provider != '' OR ev_origin"
    return _legacy_let(
        ["ev_links", "ev_provider", "ev_origin"],
        [links, provider, origin],
        f"tuple(toUInt8({hit}), {element})",
    )


def _legacy_row_sql() -> str:
    texts = ", ".join(
        f"trimBoth({_legacy_container_input(key, flag)})"
        for _, key, flag in sr._CONTAINERS
    )
    decoded = [
        f"tupleElement(arrayElement(ev_dec, {index}), 1)"
        for index in range(1, len(sr._CONTAINERS) + 1)
    ]
    rejected = " OR ".join(
        f"tupleElement(arrayElement(ev_dec, {index}), 2)"
        for index in range(1, len(sr._CONTAINERS) + 1)
    )
    containers = _legacy_let(
        [*(f"ev_o_{suffix}" for suffix, _, _ in sr._CONTAINERS), "ev_fb"],
        [*decoded, f"ev_a_cand AND (ev_xbad OR {rejected})"],
        _legacy_found_sql(),
    )
    with_decoded = _legacy_let(
        ["ev_dec"],
        [f"arrayMap(ev_t -> {_legacy_decoded_sql()}, [{texts}])"],
        containers,
    )
    with_extra = _legacy_let(
        ["ev_xo", "ev_xbad"],
        [
            "if(ev_x != '' AND isValidJSON(ev_x) AND JSONType(ev_x) = 'Object', "
            "ev_x, '{}')",
            "ev_x != '' AND NOT isValidJSON(ev_x) AND position(ev_x, '{') > 0",
        ],
        with_decoded,
    )
    return _legacy_let(
        ["ev_x", "ev_m", "ev_r"],
        [
            "if(ev_a_cand, trimBoth(attributes_extra), '')",
            "if(ev_c_m, toJSONString(metadata), '{}')",
            "if(ev_c_r, toJSONString(resource_attrs), '{}')",
        ],
        with_extra,
    )


def _legacy_evidence_aliases_sql() -> str:
    key_test = sr._named("ev_key")
    text_tokens = sr._sql_array(sr._TEXT_TOKENS)
    path_test = sr._named("ev_path")
    empty = f"CAST(tuple([], '', 0, [], 0, [], [], [], ''), '{sr._ELEMENT_TYPE}')"
    extra_tokens = sr._sql_array(sr._EXTRA_TOKENS)
    eval_key = sr._sql_text(sr._EVAL_ATTRIBUTES_KEY)
    meta_key = sr._sql_text(sr._METADATA_KEY)
    raw_key = sr._sql_text(sr._RAW_LOG_KEY)
    aliases = [
        (
            "ev_c_keys",
            " OR ".join(
                f"arrayExists(ev_key -> {key_test}, mapKeys({column}))"
                for column in ("attrs_string", "attrs_number", "attrs_bool")
            ),
        ),
        ("ev_c_x", f"multiSearchAny(attributes_extra, {extra_tokens})"),
        ("ev_c_s_eval", f"multiSearchAny(attrs_string[{eval_key}], {text_tokens})"),
        ("ev_c_s_meta", f"multiSearchAny(attrs_string[{meta_key}], {text_tokens})"),
        ("ev_c_s_raw", f"mapContains(attrs_string, {raw_key})"),
        ("ev_c_m", f"arrayExists(ev_path -> {path_test}, JSONAllPaths(metadata))"),
        ("ev_c_r", sr.recording_resource_path_sql()),
        (
            "ev_a_cand",
            "ev_c_keys OR ev_c_x OR ev_c_s_eval OR ev_c_s_meta OR ev_c_s_raw",
        ),
        ("ev_cand", "ev_a_cand OR ev_c_m OR ev_c_r"),
        ("ev_out", f"if(ev_cand, {_legacy_row_sql()}, tuple(toUInt8(0), {empty}))"),
        ("ev_e", "tupleElement(ev_out, 1) = 1"),
        ("ev_element", "tupleElement(ev_out, 2)"),
    ]
    return ",\n    ".join(f"{expr} AS {name}" for name, expr in aliases)


def _legacy_evidence_statement(cap: int) -> str:
    with_clause = _legacy_evidence_aliases_sql()
    return (
        f"WITH\n    {with_clause}\n"
        f"SELECT {sr._KEY_COLUMNS}, {sr.evidence_aggregates_sql(cap)}\n"
        f"{sr._KEY_FILTER}"
    )


# --- Structural unit tests (no ClickHouse required) --------------------------


def test_evidence_statement_computes_row_evidence_once_without_alias_expansion():
    """The evidence statement projects ``ev_e`` and ``ev_element`` in an inner
    staged SELECT rather than expanding a ``WITH`` macro three times across
    aggregates, and removes ``JSONType`` probes and ``_let`` array wrappers."""
    cap = sr.EVIDENCE_CAP
    sql = sr.evidence_statement(cap)
    legacy_sql = _legacy_evidence_statement(cap)

    assert not sql.lstrip().startswith("WITH")
    assert "AS ev_out" not in sql
    assert "JSONType(" not in sql
    assert "arrayElement(arrayMap(" not in sql
    assert "JSONType(" in legacy_sql
    assert "arrayElement(arrayMap(" in legacy_sql

    json_calls = re.findall(r"\b(?:JSON\w+|isValidJSON)\(", sql)
    legacy_json_calls = re.findall(r"\b(?:JSON\w+|isValidJSON)\(", legacy_sql)
    assert len(json_calls) <= 50
    assert len(json_calls) * 5 < len(legacy_json_calls)
    assert len(sql.encode()) < len(legacy_sql.encode())
    assert len(sql.encode()) < sr.EVIDENCE_STATEMENT_BYTES

    assert "groupUniqArrayIf" in sql
    assert "GROUP BY" not in sr._KEY_SCAN
    assert sr._KEY_FILTER == sr._KEY_SCAN + "\nGROUP BY project_id, trace_id"
    assert sql.count("GROUP BY project_id, trace_id") == 1
    assert "%(ev_pairs)s" in sql
    code = re.sub(r"'(?:[^'\\]|\\.)*'", "''", sql)
    assert not re.search(r"\bLIMIT\b", code, flags=re.IGNORECASE)
    assert not re.search(r"\bFINAL\b", code, flags=re.IGNORECASE)
    assert "start_time" not in sql


def test_session_cells_statement_uses_staged_row_evidence():
    """``SessionEvidenceRead.cells`` also wraps row evidence in a staged inner
    SELECT without ``WITH ... ev_out`` expansion."""
    project = str(uuid.uuid4())
    session = str(uuid.uuid4())
    window = session_filters(START - timedelta(hours=1), START + timedelta(hours=1))
    query = session_trace_evidence_query(
        project_id=project,
        project_ids=None,
        filters=window,
        candidates=[(project, session)],
    )
    cell = SessionCell(session, 0, rows=1, largest=1, traces=1)
    sql, _params = query.cells([cell])

    assert "AS ev_out" not in sql
    assert "JSONType(" not in sql
    assert "arrayElement(arrayMap(" not in sql
    assert "AS ev_e" in sql
    assert "AS ev_element" in sql
    assert "groupUniqArrayIf" in sql
    assert "GROUP BY project_id, trace_id" in sql


def test_evidence_aliases_sql_cache_clear_still_works():
    first = sr.evidence_aliases_sql()
    sr.evidence_aliases_sql.cache_clear()
    second = sr.evidence_aliases_sql()

    assert first == second
    assert "AS ev_e" in second
    assert "AS ev_element" in second
    assert "JSONType(" not in second


# --- ClickHouse equivalence tests --------------------------------------------


def _edge_cases() -> dict[str, dict]:
    call = ev_tests.CALL
    run = ev_tests.RUN
    document = json.dumps({"call_execution_id": call, "fi.simulation.origin": True})
    return {
        "extra-newline-object": {"extra": "\n" + document},
        "extra-tab-quoted-container": {
            "extra": json.dumps({"metadata": "\t" + json.dumps("\r" + document)}),
        },
        "metadata-newline-object": {"strings": {"metadata": "\n" + document}},
        "eval-tab-object": {"strings": {"eval_attributes": "\t" + document}},
        "raw-cr-object": {"strings": {"raw_log": "\r" + document}},
        "metadata-newline-quoted": {
            "strings": {"metadata": "\n" + json.dumps(document)},
        },
        "eval-tab-quoted": {
            "strings": {"eval_attributes": "\t" + json.dumps(document)},
        },
        "raw-quoted-newline-inner": {
            "strings": {"raw_log": json.dumps("\n" + document)},
        },
        "eval-quoted-tab-inner": {
            "strings": {"eval_attributes": json.dumps("\t" + document)},
        },
        "extra-null-overrides-string-link": {
            "extra": json.dumps({"call_execution_id": None}),
            "strings": {"call_execution_id": call},
        },
        "extra-null-overrides-origin-bool": {
            "extra": json.dumps({"fi.simulation.origin": None}),
            "flags": {"fi.simulation.origin": 1},
        },
        "extra-false-overrides-origin-bool": {
            "extra": json.dumps({"fi.simulation.origin": False}),
            "flags": {"fi.simulation.origin": 1},
        },
        "extra-empty-overrides-origin-string": {
            "extra": json.dumps({"fi.simulation.origin": ""}),
            "strings": {"fi.simulation.origin": "simulation"},
        },
        "extra-null-overrides-run-id": {
            "extra": json.dumps(
                {"fi.simulation.origin": True, "fi.simulation.run_id": None}
            ),
            "strings": {"fi.simulation.run_id": run},
        },
        "extra-null-overrides-eval-container": {
            "extra": json.dumps({"eval_attributes": None}),
            "strings": {"eval_attributes": json.dumps({"call_execution_id": call})},
        },
        "extra-zero-flat-vs-nested-link": {
            "extra": json.dumps(
                {
                    "call_execution_id": 0,
                    "fi": {"simulator": {"call_execution_id": 0}},
                }
            ),
        },
        "extra-false-flat-vs-nested-link": {
            "extra": json.dumps(
                {
                    "call_execution_id": False,
                    "fi": {"simulator": {"call_execution_id": False}},
                }
            ),
        },
        "extra-truthy-types-origin-and-run": {
            "extra": json.dumps(
                {
                    "fi": {
                        "simulation": {
                            "origin": [1],
                            "run_id": True,
                            "run_test_id": 42,
                        }
                    }
                }
            ),
        },
        "extra-falsy-empty-array-origin": {
            "extra": json.dumps(
                {"fi": {"simulation": {"origin": [], "run_id": "ignored"}}}
            ),
        },
        "extra-falsy-empty-object-origin": {
            "extra": json.dumps(
                {"fi": {"simulation": {"origin": {}, "run_id": "ignored"}}}
            ),
        },
        "extra-negative-zero-origin": {
            "extra": (
                '{"fi.simulation.origin": -0.0, "fi.simulation.run_id": "ignored"}'
            ),
        },
        "extra-escaped-string-and-unicode": {
            "extra": (
                '{"call_execution_id": "a\\"b\\\\c", '
                '"fi.simulation.origin": "\\u0078", '
                '"fi.simulation.run_id": "r\\"1"}'
            ),
        },
        "extra-padded-double-quoted-container": {
            "extra": json.dumps(
                {
                    "eval_attributes": (
                        f"  {json.dumps(json.dumps({'call_execution_id': call}))}  "
                    )
                }
            ),
        },
        "triple-quoted-metadata-container": {
            "strings": {
                "metadata": json.dumps(
                    json.dumps(json.dumps({"call_execution_id": call}))
                )
            },
        },
        "extra-bad-json-with-valid-metadata-column": {
            "extra": f'{{"call_execution_id": "{call}", "score": NaN}}',
            "metadata": json.dumps(
                {"fi.simulation.origin": "simulation", "fi.simulation.run_id": run}
            ),
        },
        "typed-map-number-origin-zero": {
            "numbers": {"fi.simulation.origin": 0.0, "fi.simulation.run_id": 99.0},
        },
        "typed-map-number-origin-nonzero-and-zero-run": {
            "numbers": {
                "fi.simulation.origin": 1.5,
                "fi.simulation.run_id": 0.0,
                "fi.simulation.run_test_id": 7.0,
            },
        },
        "typed-map-bool-origin-and-runs": {
            "flags": {
                "fi.simulation.origin": 1,
                "fi.simulation.run_id": 0,
                "fi.simulation.run_test_id": 1,
            },
        },
    }


@pytest.fixture(scope="module")
def store():
    schema_dir = Path(ev_tests.SCHEMA)
    with (
        _ch_test_owned_database("test_recording_ev_equiv_") as database,
        _ch_test_native_client(database=database) as client,
    ):
        for filename in ("002_spans_v2.sql", "013_attributes_extra_as_string.sql"):
            for sql in split_statements((schema_dir / filename).read_text()):
                client.execute(sql)
        client.execute("ALTER TABLE spans REMOVE TTL")
        client.execute("SYSTEM STOP MERGES spans")
        yield ev_tests._Store(client)


def _normalize(rows: list[dict]) -> dict[tuple[str, str], tuple[int, list]]:
    return {
        (row["ev_project_id"], row["ev_trace_id"]): (
            int(row["evidence_rows"]),
            sorted(row["evidence"]),
        )
        for row in rows
    }


@pytest.mark.integration
def test_staged_evidence_statement_matches_legacy_for_every_vector(store):
    """On the same seeded ClickHouse rows, the staged statement and the legacy
    ``WITH ... ev_out`` statement return byte-identical evidence tuples."""
    project = str(uuid.uuid4())
    vectors = {
        **ev_tests._POSITIVE,
        **ev_tests._NEGATIVE,
        **ev_tests._FALLBACK,
        **ev_tests._UNPARSABLE_WITHOUT_AN_OBJECT,
        **_edge_cases(),
    }
    keys: list[tuple[str, str]] = []
    for index, columns in enumerate(vectors.values()):
        trace = f"eq-{index:03d}-{uuid.uuid4().hex[:8]}"
        store.insert(project=project, trace=trace, **columns)
        keys.append((project, trace))

    # Multi-version trace combining a superseded link, an ordinary span, and
    # a resource-marked span (4 rows total, mirroring the small-read benchmark).
    mixed_trace = f"eq-mixed-{uuid.uuid4().hex[:8]}"
    store.insert(
        project=project,
        trace=mixed_trace,
        span="v1-",
        strings={"fi.simulator.call_execution_id": ev_tests.CALL},
        version=1,
    )
    store.insert(project=project, trace=mixed_trace, span="v1-", version=2)
    store.insert(project=project, trace=mixed_trace, span="ord-", count=1)
    store.insert(
        project=project,
        trace=mixed_trace,
        span="res-",
        resource=json.dumps(
            {
                "fi.simulation.origin": "simulation",
                "fi.simulation.run_id": ev_tests.RUN,
            }
        ),
    )
    keys.append((project, mixed_trace))

    cap = sr.EVIDENCE_CAP
    params = sr._key_params(keys)
    settings = sr.evidence_statement_settings(len(keys))

    legacy_sql = _legacy_evidence_statement(cap)
    legacy_rows = store.execute(legacy_sql, params, settings, WALL_MS)
    staged_rows = store.execute(sr.evidence_statement(cap), params, settings, WALL_MS)
    alias_sql = (
        f"WITH\n    {sr.evidence_aliases_sql()}\n"
        f"SELECT {sr._KEY_COLUMNS}, {sr.evidence_aggregates_sql(cap)}\n"
        f"{sr._KEY_FILTER}"
    )
    alias_rows = store.execute(alias_sql, params, settings, WALL_MS)

    expected = _normalize(legacy_rows)
    assert len(expected) == len(keys)
    assert _normalize(staged_rows) == expected
    assert _normalize(alias_rows) == expected
