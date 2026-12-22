"""Independent old-entry-point loader and deterministic Sessions parity hashes."""

import builtins
import hashlib
import json
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Final
from uuid import UUID

from tracer.selectors.filter_seed_width import EMPTY_DENSITY_ESTIMATE
from tracer.services.derived_metrics.base_list_current import CurrentFactsRead
from tracer.services.derived_metrics.publication import pinned_read

BASELINE = "9fc537515"
BASELINE_FIXTURE = (
    Path(__file__).parent / "fixtures/base_list_parity/baseline_builder_9fc537515.json"
)
BASELINE_PATHS = (
    "query_builders/session_list.py",
    "v2/query_builders/session_list.py",
)


def baseline_fixture():
    """Read the checked-in oracle; no Git executable or repository is required."""
    fixture = json.loads(BASELINE_FIXTURE.read_text())
    assert fixture["header"]["source_commit"].startswith(BASELINE)
    for path in BASELINE_PATHS:
        entry = fixture["builders"][path]
        assert hashlib.sha256(entry["source"].encode()).hexdigest() == entry["sha256"]
    for key, commit in (
        ("historical_closure", "9fc537515f48ae3b2da48d9084892de987a84028"),
        ("native_dev_closure", "8ddeb72ab0fa8d2f46dc38c212252f9ebb0d35ca"),
    ):
        closure = fixture[key]
        assert closure["source_commit"] == commit
        for entry in (*closure["modules"].values(), *closure["data_files"].values()):
            assert (
                hashlib.sha256(entry["source"].encode()).hexdigest() == entry["sha256"]
            )
    for path in BASELINE_PATHS:
        name = "tracer.services.clickhouse." + path.removesuffix(".py").replace(
            "/", "."
        )
        assert (
            fixture["builders"][path]["source"]
            == fixture["historical_closure"]["modules"][name]["source"]
        )
    return fixture


def historical_session_builder():
    """Historical 9fc537515 compiler, including its historical SQL helpers.

    This is NOT the native fallback oracle after the pinned-dev merge: dev
    intentionally changed cost nullability, remap identity and usage coverage.
    Keep it for historical controls, never mix it with installed SQL helpers.
    """
    return _load_frozen_session_builder(baseline_fixture()["historical_closure"])


def native_session_builder():
    """Independent native oracle from the exact dev base of the Metrics merge.

    8ddeb72ab0 is dev without the Metrics source seam and owns the approved
    native semantic changes (re-pinned from 13b60b895 to take dev's #3762
    hydration usage SQL). It is exported from dev, never from the merged
    candidate, so its source and SQL helper closure are not current snapshots.
    """
    return _load_frozen_session_builder(
        _with_approved_native_deltas(baseline_fixture()["native_dev_closure"])
    )


# Approved native SQL changes made after the pinned dev base. Each entry is
# (module, old text, new text, expected count); the frozen source stays as
# exported and the delta is applied here, in the open, so a reviewer sees every
# intentional divergence from 8ddeb72ab0.
APPROVED_NATIVE_DELTAS = (
    (
        # Session duration is fractional seconds, so a session shorter than its
        # longest trace no longer rounds down to whole seconds.
        "tracer.services.clickhouse.query_builders.session_list",
        "dateDiff('second', min(start_time), max(end_time))",
        "dateDiff('millisecond', min(start_time), max(end_time)) / 1000.0",
        5,
    ),
)


def _with_approved_native_deltas(closure):
    changed = {**closure, "modules": dict(closure["modules"])}
    for module, old, new, count in APPROVED_NATIVE_DELTAS:
        entry = changed["modules"][module]
        source = entry["source"]
        assert source.count(old) == count, f"approved delta no longer applies: {module}"
        source = source.replace(old, new)
        changed["modules"][module] = {
            **entry,
            "source": source,
            "sha256": hashlib.sha256(source.encode()).hexdigest(),
        }
    return changed


def old_session_builder():
    """Compatibility entry point for native-vs-Metrics integration comparisons.

    'Old' now explicitly means the pre-seam native dev base (8ddeb72ab0), not
    9fc537515 plus today's helpers. Historical replay uses the separately named
    historical_session_builder and unchanged recorded statements. This keeps
    existing hydration/application parity consumers on the intended native
    contract without teaching them exceptions for approved dev deltas.
    """
    return native_session_builder()


def _load_frozen_session_builder(closure):
    """Private import graph; no global application module replacement or Git.

    Declared Django/ORM interfaces and the opaque density-result sentinel are
    the explicit live boundaries. SQL helpers and density reducers stay frozen.
    Filter-contract data is materialized privately, so __file__-relative reads
    cannot accidentally use today's contract. No fake installed packages.
    """
    root = tempfile.TemporaryDirectory(prefix="session-parity-")
    modules = closure["modules"]
    loaded = {}
    identity = hashlib.sha256(json.dumps(closure, sort_keys=True).encode()).hexdigest()
    prefix = (
        "_session_parity_" + identity + "_" + Path(root.name).name.replace("-", "_")
    )
    for path, entry in closure["data_files"].items():
        destination = Path(root.name) / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(entry["source"])

    def frozen_import(name, globals=None, locals=None, fromlist=(), level=0):
        assert level == 0, "new relative import requires explicit frozen resolution"
        if name in modules:
            assert fromlist, "compiler imports must name their imported interface"
            return load(name)
        children = {item: name + "." + item for item in (fromlist or ())}
        if children and all(child in modules for child in children.values()):
            return SimpleNamespace(
                **{item: load(child) for item, child in children.items()}
            )
        if name.startswith(("tracer.", "model_hub.")):
            assert name in closure["external_application_interfaces"], name
        return builtins.__import__(name, globals, locals, fromlist, level)

    def load(name):
        if name not in loaded:
            entry = modules[name]
            assert (
                hashlib.sha256(entry["source"].encode()).hexdigest() == entry["sha256"]
            )
            module = ModuleType(prefix + "." + name)
            module.__file__ = str(Path(root.name) / entry["path"])
            module.__dict__["__builtins__"] = {
                **vars(builtins),
                "__import__": frozen_import,
            }
            loaded[name] = module
            # Dataclasses consult their defining module; production names stay untouched.
            sys.modules[module.__name__] = module
            exec(compile(entry["source"], module.__file__, "exec"), module.__dict__)
            if name == "tracer.selectors.filter_seed_width":
                # Live selectors compare this non-SQL result by identity. Share
                # only the marker, not the module's reducers or compiler helpers.
                module.EMPTY_DENSITY_ESTIMATE = EMPTY_DENSITY_ESTIMATE
        return loaded[name]

    builder = load(
        "tracer.services.clickhouse.v2.query_builders.session_list"
    ).SessionListQueryBuilderV2
    builder._parity_fixture_root = root
    return builder


def assert_sql_and_parameters_equal(actual, expected):
    """Ignore ONLY lexer whitespace, never literals, comments, operators or params.

    sqlparse is the maintained Django dependency pinned to 0.5.5 in uv.lock.
    Its lexer preserves exact token values; this is not split/join, SQL rendering,
    alias folding or an optimizer. Parameter type/value equality remains exact.
    """
    _assert_parameters_equal(actual[1], expected[1])
    actual_tokens = _significant_tokens(actual[0])
    assert actual_tokens == _significant_tokens(expected[0]), "SQL token drift"


def _significant_tokens(sql):
    from sqlparse import lexer, tokens

    return tuple(
        (kind, value)
        for kind, value in lexer.tokenize(sql)
        if kind not in tokens.Whitespace
    )


def _assert_parameters_equal(actual, expected):
    def parameter_types(value):
        if isinstance(value, dict):
            return (
                type(value),
                {key: parameter_types(item) for key, item in value.items()},
            )
        if isinstance(value, list | tuple):
            return (type(value), tuple(parameter_types(item) for item in value))
        return type(value)

    if actual != expected or parameter_types(actual) != parameter_types(expected):
        raise AssertionError("SQL parameter drift")


def _session_resource_mark_fragments():
    """The five token runs the session resource-mark flag adds to the hydration.

    They are the flag's own aggregate, its projection, its clause in the
    has-attributes test, its per-session array and that array's outer column.
    Each is an ``(anchor, run)`` pair: ``run`` is removed only where it follows
    ``anchor`` directly. The four column runs only add a column, so they need
    no anchor; the clause decides which rows hydrate, so it is anchored to the
    end of the has-attributes test, where it must stay.
    """
    from tracer.services.simulation_recordings import recording_resource_path_sql

    array = "groupArrayIf(session_resource_mark, has_span_attributes)"
    return (
        ("", f"max({recording_resource_path_sql()}) AS root_resource_mark,"),
        ("", "root_resource_mark AS session_resource_mark,"),
        ("OR length(mapKeys(latest_attrs_bool)) > 0", "OR root_resource_mark != 0"),
        ("", f", {array} AS session_resource_mark_list"),
        ("", ", root_page.session_resource_mark_list AS session_resource_mark_list"),
    )


def assert_sql_equal_without_session_resource_mark(actual, expected):
    """Compare current page hydration SQL to a baseline that has no flag.

    The session page hydration gained one flag per root (the resource-mark
    columns). The baseline predates it, so exactly the five token runs of
    ``_session_resource_mark_fragments`` are removed from ``actual``, each of
    which must be present exactly once, after its anchor where it has one;
    everything else, including every parameter and every anchor, is compared
    exactly as ``assert_sql_and_parameters_equal`` does. ``expected`` is never
    edited, so a flag-free baseline stays flag-free.
    """
    _assert_parameters_equal(actual[1], expected[1])
    remaining = _significant_tokens(actual[0])
    for anchor, fragment in _session_resource_mark_fragments():
        lead = _significant_tokens(anchor)
        run = _significant_tokens(fragment)
        whole = lead + run
        starts = [
            index
            for index in range(len(remaining) - len(whole) + 1)
            if remaining[index : index + len(whole)] == whole
        ]
        assert len(starts) == 1, f"flag fragment not found exactly once: {fragment}"
        cut = starts[0] + len(lead)
        remaining = remaining[:cut] + remaining[cut + len(run) :]
    assert remaining == _significant_tokens(expected[0]), "SQL token drift"


# (old literal in the vendored native SQL, new literal), written out in full.
# Each new side is a literal, never an import of the installed helper, so a
# later helper change is detected here. The per-trace pair is last.
NATIVE_DELTA_PAIRS: Final[tuple[tuple[str, str], ...]] = (
    (
        "CAST(NULL, 'Nullable(Float64)'), sum(cost))",
        "CAST(NULL, 'Nullable(Float64)'), if(count(cost) = 0, sum(cost), "
        "arrayMap(ordered_cost_values -> arrayMap(compensated_cost -> "
        "if(isFinite(compensated_cost), compensated_cost, "
        "arraySum(ordered_cost_values)), "
        "[arrayReduce('sumKahan', ordered_cost_values)])[1], "
        "[arraySort(groupArray(cost))])[1]))",
    ),
    (
        "sum(usage_cost)) AS member_total_cost",
        "if(count(usage_cost) = 0, sum(usage_cost), "
        "arrayMap(ordered_cost_values -> arrayMap(compensated_cost -> "
        "if(isFinite(compensated_cost), compensated_cost, "
        "arraySum(ordered_cost_values)), "
        "[arrayReduce('sumKahan', ordered_cost_values)])[1], "
        "[arraySort(groupArray(usage_cost))])[1])) AS member_total_cost",
    ),
    (
        "arraySum(s -> s.5, billable_usage_spans))",
        "arrayMap(ordered_cost_values -> arrayMap(compensated_cost -> "
        "if(isFinite(compensated_cost), compensated_cost, "
        "arraySum(ordered_cost_values)), "
        "[arrayReduce('sumKahan', ordered_cost_values)])[1], "
        "[arraySort(arrayMap(s -> s.5, billable_usage_spans))])[1])",
    ),
)
# Statement name -> occurrences of each old literal in the native statement,
# one count per NATIVE_DELTA_PAIRS entry. Zeros are asserted, not skipped.
NATIVE_DELTA_COUNTS: Final[dict[str, tuple[int, ...]]] = {
    "build_candidate_page_query": (0, 0, 0),
    "build_candidate_count_query": (0, 0, 0),
    "build_candidate_cursor_page_query": (0, 0, 0),
    "build_page_hydration_query": (1, 1, 1),
}


def approved_native_deltas(statement: str, sql: str) -> str:
    """Cost sums use a sorted compensated sum.

    The vendored native closure predates that change, so its SQL is compared
    after exactly these literal, counted substitutions. Every count is checked
    on the untouched native SQL before anything is replaced.
    """
    counts = NATIVE_DELTA_COUNTS[statement]
    assert len(counts) == len(NATIVE_DELTA_PAIRS), statement
    observed: list[int] = [sql.count(old) for old, _new in NATIVE_DELTA_PAIRS]
    assert observed == list(counts), (statement, observed, counts)
    for old, new in NATIVE_DELTA_PAIRS:
        sql = sql.replace(old, new)
    return sql


def baseline_statements(builder_type):
    """Deterministic native SQL/parameter snapshots, independent of Git at runtime."""
    builder = builder_type(
        project_id=str(UUID(int=1)),
        page_size=25,
        filters=filters(
            datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 11, 1, tzinfo=UTC)
        ),
    )
    calls = {
        "build_candidate_page_query": (),
        "build_candidate_count_query": (),
        "build_candidate_cursor_page_query": (),
        "build_page_hydration_query": ([str(UUID(int=101))],),
    }
    return {
        name: {
            "sql": result[0],
            "params": json.loads(
                json.dumps(
                    result[1], default=lambda value: {"datetime": value.isoformat()}
                )
            ),
        }
        for name, args in calls.items()
        for result in [getattr(builder, name)(*args)]
    }


@dataclass(frozen=True)
class FixtureAuthority:
    """Static fixture assumptions ONLY, not a production freshness contract."""

    manifest_id: str
    remap_revision: int
    complete_retention_coverage: bool = False
    fresh: bool = False
    unique_physical_versions: bool = False
    anchor_authoritative: bool = False

    def permits(self, manifest):
        return (
            str(manifest.id) == self.manifest_id
            and manifest.remap_revision == self.remap_revision
            and all(
                value is True
                for value in (
                    self.complete_retention_coverage,
                    self.fresh,
                    self.unique_physical_versions,
                    self.anchor_authoritative,
                )
            )
        )


class FixtureCurrentFactsRead(CurrentFactsRead):
    """Exercise inactive SQL with declared assumptions inside synthetic tests."""

    def __init__(self, manifest, org_id, authority):
        super().__init__(manifest, org_id)
        self.authority = authority

    def permits(self, project_id):
        return (
            self.active
            and str(self.manifest.project_id) == str(project_id)
            and self.manifest.revoked_at is None
            and self.authority.permits(self.manifest)
        )


@contextmanager
def fixture_current_facts(store, *, project_id, org_id, authority, pin=None):
    """Pin real publication rows, without pretending to qualify live source state."""
    with pinned_read(store, project_id, pin=pin) as (manifest, _):
        proof = authority(manifest)
        if not isinstance(proof, FixtureAuthority) or not proof.permits(manifest):
            yield None
            return
        read = FixtureCurrentFactsRead(manifest, org_id, proof)
        try:
            yield read
        finally:
            read.active = False


def parity_hashes(rows):
    """Structure hash masks floats; a separate hash covers exact float.hex bytes.

    Do not round floats or conceal drift in a structural hash. Datetimes are UTC
    microsecond strings, UUIDs their canonical strings. Lists keep response order;
    maps sort their keys. Both digests must match.
    """
    floats = []

    def normalize(value):
        if isinstance(value, float):
            floats.append(value.hex())
            return {"float_index": len(floats) - 1}
        if isinstance(value, datetime):
            return (
                value.replace(tzinfo=value.tzinfo or UTC)
                .astimezone(UTC)
                .isoformat(timespec="microseconds")
            )
        if isinstance(value, UUID):
            return str(value)
        if isinstance(value, dict):
            return {str(k): normalize(v) for k, v in sorted(value.items())}
        if isinstance(value, list | tuple):
            return [normalize(v) for v in value]
        return value

    structural = json.dumps(normalize(rows), sort_keys=True, separators=(",", ":"))
    return {
        "structural_sha256": hashlib.sha256(structural.encode()).hexdigest(),
        "float_sha256": hashlib.sha256(
            json.dumps(floats, separators=(",", ":")).encode()
        ).hexdigest(),
    }


def native_source_schema(client):
    """Use the native physical replacement key, not the older metric fixture key."""
    client.execute("DROP TABLE spans")
    client.execute("""CREATE TABLE spans (
        project_id UUID, org_id Nullable(UUID), observation_type LowCardinality(String) DEFAULT 'span',
        service_name LowCardinality(String) DEFAULT '', trace_id String, id String,
        trace_session_id Nullable(UUID), end_user_id Nullable(UUID),
        start_time DateTime64(6,'UTC'), end_time Nullable(DateTime64(6,'UTC')),
        parent_span_id String DEFAULT '', name String DEFAULT '', input String DEFAULT '',
        input_length UInt32 MATERIALIZED lengthUTF8(input),
        cost Float64 DEFAULT 0, total_tokens Int32 DEFAULT 0, prompt_tokens Int32 DEFAULT 0,
        completion_tokens Int32 DEFAULT 0, attrs_string Map(String,String),
        attrs_number Map(String,Float64), attrs_bool Map(String,UInt8),
        attributes_extra String DEFAULT '{}',
        resource_attrs JSON(max_dynamic_paths=512),
        created_at DateTime64(6,'UTC'), updated_at DateTime64(6,'UTC'),
        _version UInt64, is_deleted UInt8 DEFAULT 0,
        model String DEFAULT '', provider String DEFAULT '', status String DEFAULT '', latency_ms Int32 DEFAULT 0
    ) ENGINE=ReplacingMergeTree(_version) PARTITION BY toDate(start_time)
    ORDER BY (project_id,observation_type,service_name,toStartOfHour(start_time),trace_id,id)""")


def source_row(
    writer, *, span="root", session, at, version=1, trace="trace-a", **payload
):
    data = {
        "org_id": UUID(str(writer.org_id)),
        "project_id": UUID(str(writer.lease.project_id)),
        "trace_id": trace,
        "id": span,
        "trace_session_id": UUID(str(session)),
        "start_time": at,
        "end_time": at,
        "created_at": at,
        "updated_at": at,
        "_version": version,
        **payload,
    }
    writer.store.client.execute(
        f"INSERT INTO spans ({', '.join(data)}) VALUES", [tuple(data.values())]
    )


def filters(start, end):
    return [
        {
            "column_id": "created_at",
            "filter_config": {
                "col_type": "SYSTEM",
                "filter_type": "datetime",
                "filter_op": "between",
                "filter_value": [start.isoformat(), end.isoformat()],
            },
        }
    ]


class ApplicationQueries:
    """Run native and dictionary helper SQL on the same isolated test database.

    The application's hydration futures are real; serialize access to this one
    test driver's connection, which is not safe for concurrent execute calls.
    No helper rows, name maps or user maps are mocked.
    """

    def __init__(self, client):
        from threading import Lock

        self.client = client
        self.lock = Lock()
        self.statements = []

    def query(self, sql, parameters=None, **kwargs):
        from types import SimpleNamespace

        with self.lock:
            self.statements.append(sql)
            rows, columns = self.client.execute(
                sql,
                parameters or {},
                with_column_types=True,
                settings={
                    "max_threads": 1,
                    "max_memory_usage": 512 * 1024 * 1024,
                    "max_block_size": 500,
                    "max_joined_block_size_rows": 500,
                    "use_query_cache": 0,
                },
            )
        names = [name for name, _ in columns]
        return SimpleNamespace(
            result_rows=rows,
            data=[dict(zip(names, row, strict=True)) for row in rows],
            columns=names,
        )

    def execute_ch_query(self, sql, params, **kwargs):
        return self.query(sql, parameters=params)


def native_label_schema(client, *, project_id, sessions, users):
    """Label tables shaped like ``trace_sessions`` / ``end_users`` (and the
    dictionaries over them), using only synthetic fixture rows."""
    client.execute(
        "CREATE TABLE trace_sessions (project_id UUID, trace_session_id UUID, "
        "external_session_id String, version UInt64 DEFAULT 1, "
        "is_deleted UInt8 DEFAULT 0) "
        "ENGINE=ReplacingMergeTree(version) ORDER BY (project_id, trace_session_id)"
    )
    client.execute(
        "CREATE TABLE end_users (project_id UUID, end_user_id UUID, user_id String, "
        "user_id_type Nullable(String), user_id_hash String, "
        "version UInt64 DEFAULT 1, is_deleted UInt8 DEFAULT 0) "
        "ENGINE=ReplacingMergeTree(version) ORDER BY (project_id, end_user_id)"
    )
    client.execute(
        "INSERT INTO trace_sessions "
        "(project_id, trace_session_id, external_session_id) VALUES",
        [(project_id, *row) for row in sessions],
    )
    client.execute(
        "INSERT INTO end_users (project_id, end_user_id, user_id, user_id_type, "
        "user_id_hash) VALUES",
        [(project_id, *row) for row in users],
    )
    client.execute(
        """CREATE DICTIONARY trace_sessions_dict (
        trace_session_id UUID, external_session_id String DEFAULT ''
    ) PRIMARY KEY trace_session_id
    SOURCE(CLICKHOUSE(USER %(dictionary_user)s PASSWORD %(dictionary_password)s TABLE 'trace_sessions'))
    LAYOUT(COMPLEX_KEY_HASHED()) LIFETIME(0)""",
        {
            "dictionary_user": client.connection.user,
            "dictionary_password": client.connection.password,
        },
    )
    client.execute(
        """CREATE DICTIONARY end_users_dict (
        end_user_id UUID, user_id String DEFAULT '',
        user_id_type Nullable(String), user_id_hash String DEFAULT ''
    ) PRIMARY KEY end_user_id
    SOURCE(CLICKHOUSE(USER %(dictionary_user)s PASSWORD %(dictionary_password)s TABLE 'end_users'))
    LAYOUT(COMPLEX_KEY_HASHED()) LIFETIME(0)""",
        {
            "dictionary_user": client.connection.user,
            "dictionary_password": client.connection.password,
        },
    )
