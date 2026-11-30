#!/usr/bin/env python3
"""Small correctness/fault fixture, not a throughput test or full product E2E.

Run only against the isolated fixture from generate.py. Deliberate container
stops require --allow-faults; every stopped service is restarted in finally.
No delete/down/volume removal is performed by this script.
"""

import argparse
import json
import re
import shutil
import subprocess
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

SPAN_COLUMNS = [
    "id",
    "project_id",
    "trace_id",
    "trace_session_id",
    "end_user_id",
    "start_time",
    "_version",
    "created_at",
    "updated_at",
]


def run(directory, allow_faults, application=False, collector_probe=None):
    from runtime_paths import initialize_runtime

    if application and allow_faults:
        from fault_writers import rendered_policies

        if not collector_probe or not Path(collector_probe).is_file():
            raise ValueError("--application --allow-faults requires the compiled --collector-probe")
        collector_probe = Path(collector_probe).resolve()
        policies = rendered_policies()
    directory = initialize_runtime(directory)
    fixture = json.loads((directory / "fixture.json").read_text())
    if not re.fullmatch(r"fagi-cluster-[0-9a-f]{10}", fixture["project"]):
        raise ValueError("not an isolated acceptance fixture")
    if application:
        from fixture_connections import configure

        # Match the backend image: environment precedes application imports.
        configure(fixture)
    import clickhouse_connect

    from tracer.services.clickhouse.v2.cluster_apply import apply_plan
    from tracer.services.clickhouse.v2.cluster_cdc import verify_columns
    from tracer.services.clickhouse.v2.cluster_schema import (
        ClusterTopology,
        compile_addition,
        compile_definitions,
        native_plan,
    )

    compose = (
        [shutil.which("docker-compose")]
        if shutil.which("docker-compose")
        else ["docker", "compose"]
    ) + [
        "-p",
        fixture["project"],
        "-f",
        str(directory / "compose.json"),
    ]
    clients = []
    for index in range(6):
        deadline = time.monotonic() + 90
        while True:
            try:
                client = clickhouse_connect.get_client(
                    host="127.0.0.1",
                    port=fixture["port"] + index,
                    username="default",
                    password=fixture["password"],
                    send_receive_timeout=180,
                )
                client.query("SELECT 1")
                clients.append(client)
                break
            except Exception:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(1)
    topology = ClusterTopology(
        "acceptance_v1", "acceptance", "/acceptance", insert_quorum=1
    )
    plan = native_plan(topology)
    admin = clients[0]
    application_evidence = {}
    if application:
        from app_bootstrap import prepare, qualify

        # Production order: relational migrations, then native schema, catalog
        # and the existing outbox installer. Do not bootstrap CH ahead of PG.
        application_evidence = prepare(fixture)
        application_evidence.update(qualify(fixture))
        assert apply_plan(admin, topology, plan) == 0
    else:
        assert apply_plan(admin, topology, plan) == len(plan)
    verify_columns(admin, topology, plan)
    assert apply_plan(clients[3], topology, plan) == 0
    versions = [client.query("SELECT version()").first_row[0] for client in clients]
    assert len(set(versions)) == 1 and versions[0] == "25.3.14.14", versions
    evidence = {
        "native_schema_steps": len(plan),
        "schema_replay": True,
        "server_versions": versions,
        "clickhouse_image": fixture["clickhouse_image"],
        **application_evidence,
    }
    # A later migration adds storage plus an MV over a PREEXISTING native table.
    # The old baseline receipts stay unchanged and its raw data is never replaced.
    upgrades = compile_definitions(
        [
            "CREATE TABLE IF NOT EXISTS acceptance_upgrade_counts (project_id UUID, n AggregateFunction(count)) ENGINE=AggregatingMergeTree ORDER BY project_id",
            "CREATE MATERIALIZED VIEW IF NOT EXISTS acceptance_upgrade_counts_mv TO acceptance_upgrade_counts AS SELECT project_id, countState() AS n FROM spans WHERE acceptance_generation = 0 GROUP BY project_id",
        ],
        topology,
        version="acceptance-additive-v1",
        shard_keys={"acceptance_upgrade_counts": "cityHash64(project_id)"},
        known_tables={"spans"},
    )
    upgrades += compile_addition(
        "ALTER TABLE spans ADD COLUMN IF NOT EXISTS acceptance_generation UInt8 DEFAULT 0",
        topology,
        version="acceptance-additive-v1",
        known_tables={"spans"},
    )
    upgrades = [step for step in upgrades if step.engine != "MaterializedView"] + [
        step for step in upgrades if step.engine == "MaterializedView"
    ]
    assert apply_plan(admin, topology, plan + upgrades) == len(upgrades)
    verify_columns(admin, topology, plan + upgrades)
    assert apply_plan(clients[4], topology, plan + upgrades) == 0
    evidence["post_bootstrap_additive_upgrade"] = True
    # The healthy-phase read-after-write tests exercise the strict policy on
    # every shard. Keep the separate survivor client on its *server default*.
    admin.set_client_setting("insert_quorum", 2)
    project, session, user = [str(uuid.uuid4()) for _ in range(3)]
    ids = [str(uuid.uuid4()) for _ in range(90)]
    stamp = datetime(2026, 10, 1, 1, tzinfo=UTC)
    # Curated dimensions use named identities, not an `id` column. Updates
    # must route with the same project/entity key and collapse under FINAL.
    organization = str(uuid.uuid4())
    for offset, label in enumerate(("before", "after")):
        version = stamp + timedelta(seconds=offset)
        admin.insert(
            "acceptance_v1.end_users",
            [[project, user, organization, label, stamp, version]],
            column_names=[
                "project_id",
                "end_user_id",
                "organization_id",
                "user_id",
                "first_seen",
                "version",
            ],
        )
        admin.insert(
            "acceptance_v1.trace_sessions",
            [[project, session, label, stamp, version]],
            column_names=[
                "project_id",
                "trace_session_id",
                "external_session_id",
                "first_seen",
                "version",
            ],
        )
    assert admin.query(
        "SELECT user_id FROM acceptance_v1.end_users FINAL WHERE project_id = %(project)s AND end_user_id = %(entity)s",
        parameters={"project": project, "entity": user},
    ).result_rows == [("after",)]
    assert admin.query(
        "SELECT external_session_id FROM acceptance_v1.trace_sessions FINAL WHERE project_id = %(project)s AND trace_session_id = %(entity)s",
        parameters={"project": project, "entity": session},
    ).result_rows == [("after",)]
    evidence["curated_dimension_updates"] = True
    rows = [
        [str(uuid.uuid4()), project, trace, session, user, stamp, 1, stamp, stamp]
        for trace in ids
    ]
    columns = [
        "id",
        "project_id",
        "trace_id",
        "trace_session_id",
        "end_user_id",
        "start_time",
        "_version",
        "created_at",
        "updated_at",
    ]
    admin.insert("acceptance_v1.spans", rows, column_names=columns)
    # Block retries must not re-fire rollups on replicas or on the initiator.
    admin.insert("acceptance_v1.spans", rows, column_names=columns)
    for client in clients:
        client.command("SYSTEM SYNC REPLICA acceptance_v1.spans_local")
        client.command("SYSTEM SYNC REPLICA acceptance_v1.spans_per_session_local")
        client.command("SYSTEM SYNC REPLICA acceptance_v1.span_user_rollup_local")
        client.command(
            "SYSTEM SYNC REPLICA acceptance_v1.acceptance_upgrade_counts_local"
        )
    assert (
        admin.query("SELECT count() FROM acceptance_v1.spans FINAL").first_row[0] == 90
    )
    assert (
        admin.query(
            "SELECT countMerge(span_count) FROM acceptance_v1.spans_per_session"
        ).first_row[0]
        == 90
    )
    assert (
        admin.query(
            "SELECT countMerge(span_count) FROM acceptance_v1.span_user_rollup"
        ).first_row[0]
        == 90
    )
    assert (
        admin.query(
            "SELECT countMerge(n) FROM acceptance_v1.acceptance_upgrade_counts"
        ).first_row[0]
        == 90
    )
    shards = admin.query(
        "SELECT _shard_num, count() FROM acceptance_v1.spans GROUP BY _shard_num"
    ).result_rows
    assert len(shards) == 3 and sum(n for _, n in shards) == 90
    assert admin.query(
        "SELECT trace_session_id, count() FROM acceptance_v1.spans FINAL GROUP BY trace_session_id"
    ).result_rows == [(uuid.UUID(session), 90)]
    # Outbox/update-engine-style versioned replacement preserves physical shard.
    update = rows[0].copy()
    update[6] = 2
    admin.insert("acceptance_v1.spans", [update], column_names=columns)
    assert (
        admin.query("SELECT count() FROM acceptance_v1.spans FINAL").first_row[0] == 90
    )
    old, new = str(uuid.uuid4()), str(uuid.uuid4())
    admin.insert(
        "acceptance_v1.end_user_id_remap",
        [[old, new]],
        column_names=["old_id", "new_id"],
    )
    # Cross-shard membership must be a global set, not local remap joins.
    query = "SELECT count() FROM acceptance_v1.spans WHERE project_id IN (SELECT project_id FROM acceptance_v1.traces)"
    admin.insert(
        "acceptance_v1.traces",
        [[ids[0], project, stamp]],
        column_names=["id", "project_id", "created_at"],
    )
    assert admin.query(query).first_row[0] >= 90
    evaluation = str(uuid.uuid4())
    admin.insert(
        "acceptance_v1.tracer_eval_logger_v2",
        [[str(uuid.uuid4()), evaluation, stamp, stamp, 1, 0.5]],
        column_names=[
            "id",
            "custom_eval_config_id",
            "created_at",
            "updated_at",
            "output_bool",
            "output_float",
        ],
    )
    assert (
        admin.query(
            "SELECT countMerge(n) FROM acceptance_v1.eval_per_config"
        ).first_row[0]
        == 1
    )
    print(
        "PASS schema reapply, 3-shard reads, same-block dedup, MV once-per-shard, cross-shard grouping, RMT replacement, GLOBAL membership"
    )
    evidence.update(
        logical_span_count=90,
        shard_count=3,
        local_mv_fanout=True,
        eval_insert=True,
        rmt_update=True,
        global_membership=True,
    )
    evidence.update(prove_cross_shard_groups(admin, clients, stamp))
    evidence.update(prove_dictionary_collection(clients, fixture["password"], ids[0], project))
    evidence.update(prove_ddl_queue_secret_free(admin, fixture["password"]))
    evidence.update(
        prove_rmt_replacement(
            admin,
            NATIVE_IDENTITY_TABLES | set(application_evidence.get("cdc_tables", ())),
        )
    )
    applied = plan + upgrades
    evidence.update(prove_health_baseline(admin, topology, applied))
    (directory / "evidence.json").write_text(json.dumps(evidence, indent=2))
    if not allow_faults:
        print(
            "NOT RUN replica/queue fault gates: rerun a fresh fixture with --allow-faults"
        )
        return
    stopped = []
    try:
        subprocess.run(compose + ["stop", "ch11"], check=True)
        stopped.append("ch11")
        survivor = clients[1]
        # Runtime detection, timed from the stop: node and replica loss.
        evidence.update(prove_health_detects_replica_loss(survivor, topology, (1, 1)))
        scope = {"project": project}
        assert (
            survivor.query(
                "SELECT count() FROM acceptance_v1.spans FINAL WHERE project_id = %(project)s",
                parameters=scope,
            ).first_row[0]
            == 90
        )
        # Route to the affected shard by taking an existing identity known there
        # (this project's: the routing key is (project_id, trace_id)).
        trace = survivor.query(
            "SELECT trace_id FROM acceptance_v1.spans_local WHERE project_id = %(project)s LIMIT 1",
            parameters=scope,
        ).first_row[0]
        fault_row = [
            str(uuid.uuid4()),
            project,
            trace,
            session,
            user,
            stamp,
            3,
            stamp,
            stamp,
        ]
        try:
            survivor.insert(
                "acceptance_v1.spans",
                [fault_row],
                column_names=columns,
                settings={"insert_quorum": 2, "insert_quorum_timeout": 1000},
            )
        except Exception as exc:
            # Do not count arbitrary connection, permission or schema errors as
            # a strict-quorum refusal. ClickHouse reports TOO_FEW_LIVE_REPLICAS
            # immediately or an UNKNOWN_STATUS_OF_INSERT on quorum timeout.
            message = str(exc)
            if not ("TOO_FEW_LIVE_REPLICAS" in message or (
                "UNKNOWN_STATUS_OF_INSERT" in message and "quorum" in message.lower()
            )):
                raise
        else:
            raise AssertionError("quorum=2 incorrectly acknowledged one available copy")
        # Fresh project/session/user for confirmed writes ONLY. A refused strict
        # write is ambiguous and must not contribute to the expected rollup.
        fault_row = outage_row(clients[2], stamp)
        survivor.insert("acceptance_v1.spans", [fault_row], column_names=columns, settings={"insert_quorum": 1})
        bundled_row = [str(uuid.uuid4()), *fault_row[1:]]
        prove_bundled_outage_insert(clients[2], survivor, bundled_row, columns)
        confirmed_ids = [fault_row[0], bundled_row[0]]
        check_fault_rows(survivor, fault_row, confirmed_ids)
        if application:
            from fault_writers import write_backend, write_collector

            collector_row = [str(uuid.uuid4()), *fault_row[1:]]
            bundled = (fixture, "fault_bundled", policies["fault_bundled"], collector_row, columns)
            write_collector(collector_probe, *bundled)
            confirmed_ids.append(collector_row[0])
            check_fault_rows(survivor, fault_row, confirmed_ids)  # at ACK, before any retry or sync
            write_backend(*bundled)
            assert_trace_copy(survivor, collector_row)
            # Separate production client processes/profiles, same coordinator,
            # same affected shard, independent identities for uncertain inserts.
            strict_row = outage_row(clients[2], stamp)
            strict = (fixture, "fault_strict", policies["fault_strict"], strict_row, columns)
            write_collector(collector_probe, *strict)
            write_backend(*strict)
        check_distribution_files(clients[1:])  # every live coordinator
        subprocess.run(compose + ["start", "ch11"], check=True)
        stopped.remove("ch11")
        deadline = time.monotonic() + 90
        while True:
            try:
                clients[0].command("SYSTEM SYNC REPLICA acceptance_v1.spans_local")
                break
            except Exception:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(1)
        # Acknowledged pre-fault rows all survive; ambiguous failed quorum rows
        # may exist and are deliberately NOT assumed absent or exactly-once.
        found = (
            clients[0]
            .query(
                "SELECT uniqExact(id) FROM acceptance_v1.spans FINAL WHERE id IN %(ids)s",
                parameters={"ids": tuple(row[0] for row in rows)},
            )
            .first_row[0]
        )
        assert found == 90
        evidence.update(prove_recovery_convergence(clients, fault_row, confirmed_ids))
        check_distribution_files(clients)
        evidence.update(fault_rollups_exact_on_survivor_and_recovered=True, no_pending_or_broken_files=True)
        if application:
            for client in clients[:2]:
                _sync(client, "traces_local")
                assert_trace_copy(client, collector_row)
            evidence.update(collector_bundled_storage_confirmed=True, backend_bundled_storage_confirmed=True,
                            collector_strict_unconfirmed=True, backend_strict_unconfirmed=True)
        evidence["bundled_default_write_during_replica_loss"] = True
        evidence.update(prove_health_after_recovery(clients[0], topology, applied))
        evidence.update(
            replica_loss=True,
            strict_quorum_refused_unsafe_ack=True,
            explicit_availability_mode=True,
            acknowledged_rows_survived=found,
        )
        (directory / "evidence.json").write_text(json.dumps(evidence, indent=2))
        print(
            "PASS acknowledged pre-fault data survived; strict quorum refused unsafe ack; bundled default and explicit quorum=1 writes continued; queue empty; replica caught up and converged"
        )
    finally:
        for name in stopped:
            subprocess.run(compose + ["start", name], check=True)
        for client in clients:
            client.close()


def prove_bundled_outage_insert(coordinator, survivor, row, columns):
    """A foreground ACK from a different shard means this exact row is at the survivor."""
    settings = coordinator.query(
        "SELECT toUInt64(getSetting('insert_quorum')), getSetting('distributed_foreground_insert'), getSetting('async_insert')"
    ).first_row
    assert tuple(settings) == (1, 1, 0), settings
    coordinator.insert("acceptance_v1.spans", [row], column_names=columns)
    assert survivor.query(
        "SELECT count() FROM acceptance_v1.spans_local WHERE id = %(id)s",
        parameters={"id": row[0]},
    ).first_row[0] == 1
    assert coordinator.query("SELECT sum(data_files) FROM system.distribution_queue").first_row[0] == 0


def _sync(client, table, seconds=90):
    deadline = time.monotonic() + seconds
    while True:
        try:
            client.command(f"SYSTEM SYNC REPLICA acceptance_v1.{table}")
            return
        except Exception:
            if time.monotonic() >= deadline:
                raise
            time.sleep(1)


def cross_shard_dataset(stamp, sessions=3, users=2, spans=60):
    """Spans whose sessions/users each span several traces (and so shards)."""
    project = str(uuid.uuid4())
    session_ids = [str(uuid.uuid4()) for _ in range(sessions)]
    user_ids = [str(uuid.uuid4()) for _ in range(users)]
    rows = [
        [
            str(uuid.uuid4()),
            project,
            str(uuid.uuid4()),  # one trace per span: routing spreads them
            session_ids[n % sessions],
            user_ids[n % users],
            stamp,
            1,
            stamp,
            stamp,
        ]
        for n in range(spans)
    ]
    return project, session_ids, user_ids, rows


def merged_groups(rows):
    """One row per group key: a repeated key means shards answered unmerged."""
    groups = {}
    for key, *values in rows:
        if key in groups:
            raise AssertionError(f"group {key} returned more than once (unmerged shard answers)")
        groups[key] = values[0] if len(values) == 1 else tuple(values)
    return groups


def prove_cross_shard_groups(admin, clients, stamp):
    """Per-session/per-user groups merge across shards (no local concatenation)."""
    project, session_ids, user_ids, rows = cross_shard_dataset(stamp)
    admin.insert("acceptance_v1.spans", rows, column_names=SPAN_COLUMNS)
    for client in clients:
        for table in ("spans_local", "spans_per_session_local", "span_user_rollup_local"):
            _sync(client, table)
    scope = {"project": project}
    per_session = merged_groups(
        admin.query(
            "SELECT toString(trace_session_id), count() FROM acceptance_v1.spans FINAL "
            "WHERE project_id = %(project)s GROUP BY trace_session_id",
            parameters=scope,
        ).result_rows
    )
    assert per_session == {s: len(rows) // len(session_ids) for s in session_ids}, per_session
    per_user = merged_groups(
        admin.query(
            "SELECT toString(end_user_id), count() FROM acceptance_v1.spans FINAL "
            "WHERE project_id = %(project)s GROUP BY end_user_id",
            parameters=scope,
        ).result_rows
    )
    assert per_user == {u: len(rows) // len(user_ids) for u in user_ids}, per_user
    spread = admin.query(
        "SELECT min(n) FROM (SELECT trace_session_id, uniqExact(_shard_num) AS n "
        "FROM acceptance_v1.spans WHERE project_id = %(project)s GROUP BY trace_session_id)",
        parameters=scope,
    ).first_row[0]
    assert spread >= 2, "every session must have spans on more than one shard"
    sessions = merged_groups(
        admin.query(
            "SELECT toString(trace_session_id), countMerge(span_count) FROM acceptance_v1.spans_per_session "
            "WHERE project_id = %(project)s GROUP BY trace_session_id",
            parameters=scope,
        ).result_rows
    )
    assert sessions == per_session, sessions
    users = merged_groups(
        admin.query(
            "SELECT toString(end_user_id), countMerge(span_count), uniqMerge(trace_count) "
            "FROM acceptance_v1.span_user_rollup WHERE project_id = %(project)s GROUP BY end_user_id",
            parameters=scope,
        ).result_rows
    )
    expected = len(rows) // len(user_ids)
    assert users == {u: (expected, expected) for u in user_ids}, users
    # The rollup states really live on several shards: the merge is exercised.
    partial = admin.query(
        "SELECT min(n) FROM (SELECT end_user_id, uniqExact(_shard_num) AS n FROM "
        "acceptance_v1.span_user_rollup WHERE project_id = %(project)s GROUP BY end_user_id)",
        parameters=scope,
    ).first_row[0]
    assert partial >= 2, "user rollup states must be split across shards"
    print("PASS per-session/per-user merged groups and user trace-count uniq across shards")
    return {"session_user_merged_groups": True, "user_rollup_trace_uniq": True}


def prove_dictionary_collection(clients, password, trace_id, project):
    """Every node loads dictionaries via the node-local collection; no secret in DDL."""
    for client in clients:
        client.command("SYSTEM RELOAD DICTIONARY acceptance_v1.trace_dict")
        value = client.query(
            "SELECT toString(dictGet('acceptance_v1.trace_dict', 'project_id', tuple(toUUID(%(id)s))))",
            parameters={"id": trace_id},
        ).first_row[0]
        assert value == project, value
    ddl = clients[0].query(
        "SELECT hostName(), create_table_query FROM clusterAllReplicas('acceptance', system.tables) "
        "WHERE database = 'acceptance_v1' AND engine = 'Dictionary'"
    ).result_rows
    assert len(ddl) >= 3 * len(clients), len(ddl)
    for _, sql in ddl:
        assert password not in sql, "dictionary DDL carries the server password"
        assert "futureagi_dictionary_source" in sql, "dictionary is not bound to the collection"
    print("PASS dictionaries load on every node through the node-local named collection")
    return {"dictionary_named_collection": True}


def ddl_queue_problems(entries, secret, collection="futureagi_dictionary_source"):
    """Problems in raw Keeper DDL-queue entries (``query-*`` znode values)."""
    queries = [value for name, value in entries if name.startswith("query-")]
    problems = [] if queries else ["no ON CLUSTER DDL entries in the Keeper queue"]
    for value in queries:
        if secret in value:
            problems.append("a replicated DDL entry carries the server password")
        if re.search(r"\bCREATE (?:OR REPLACE )?DICTIONARY\b", value) and f"NAME {collection}" not in value:
            problems.append("a replicated dictionary is not bound to the named collection")
        if re.search(r"\b(CREATE|ALTER) USER\b", value) and "sha256_hash" not in value:
            problems.append("a replicated login is not created from a salted digest")
    if not any(re.search(r"\bCREATE (?:OR REPLACE )?DICTIONARY\b", value) for value in queries):
        problems.append("no replicated dictionary DDL to inspect")
    return problems


def prove_ddl_queue_secret_free(client, secret, path="/acceptance/ddl"):
    """Read the raw Keeper DDL queue: no replicated statement carries a password."""
    entries = client.query(
        "SELECT name, value FROM system.zookeeper WHERE path = %(path)s",
        parameters={"path": path},
    ).result_rows
    problems = ddl_queue_problems(entries, secret)
    assert not problems, sorted(set(problems))
    print(f"PASS {len(entries)} raw Keeper DDL-queue entries carry no password")
    return {"ddl_queue_secret_free": True}


def _engine_arguments(engine_full):
    start = engine_full.index("(") + 1
    depth, current, arguments = 0, "", []
    quote = False
    for char in engine_full[start:]:
        if char == "'" and not current.endswith("\\"):
            quote = not quote
        if not quote and char == "(":
            depth += 1
        if not quote and char == ")":
            if depth == 0:
                break
            depth -= 1
        if char == "," and depth == 0 and not quote:
            arguments.append(current.strip())
            current = ""
            continue
        current += char
    arguments.append(current.strip())
    return arguments


def _base_type(data_type):
    """``Nullable(LowCardinality(String))`` -> ``String``."""
    while True:
        match = re.fullmatch(r"(?:Nullable|LowCardinality)\((.*)\)", data_type.strip())
        if not match:
            return data_type.strip()
        data_type = match[1]


# Every native ReplacingMergeTree identity table (test_acceptance_proofs keeps
# this equal to the packaged plan). Application mode adds every CDC mirror.
NATIVE_IDENTITY_TABLES = frozenset(
    {
        "backfill_checkpoints",
        "derived_metric_commits",
        "metric_field_values",
        "metric_field_values_checkpoint",
        "metric_bucket_totals",
        "metric_bucket_totals_checkpoint",
        "metric_unit_state",
        "metric_source_dependencies",
        "metric_bucket_retired_parts",
        "list_current_root_facts",
        "list_current_members",
        "list_current_user_activity",
        "trajectory_items",
        "end_user_id_remap",
        "end_users",
        "property_catalog_activations",
        "property_catalog_checkpoints",
        "property_catalog_source_streams",
        "spans",
        "trace_session_id_remap",
        "trace_sessions",
        "traces",
        "tracer_eval_logger_v2",
    }
)


def replacement_statements(table, columns, sorting_key, version, deleted, database="acceptance_v1"):
    """Two versions (and, with is_deleted, a tombstone) of one synthetic identity."""
    key = [name for name, _ in columns if re.search(rf"\b{re.escape(name)}\b", sorting_key)]
    if not key or version in key:
        raise AssertionError(f"{table}: cannot derive a stable identity")
    types = dict(columns)

    def value(name):
        # A non-NULL value of the column's base type, cast to the column type:
        # a NULL identity (Nullable key columns) would never compare equal.
        data_type = types[name]
        base = _base_type(data_type)
        if base == "String":
            # A valid UUID text keeps dictGet/toUUID-derived columns parseable.
            literal = "'00000000-0000-0000-0000-000000000000'"
        elif base.startswith("Date"):
            # Inside any retention TTL, unlike the type default (the epoch).
            literal = "toDateTime64('2026-10-01 00:00:00', 6, 'UTC')"
        else:
            quoted = base.replace("\\", "\\\\").replace("'", "\\'")
            literal = f"defaultValueOfTypeName('{quoted}')"
        return f"CAST({literal} AS {data_type})"

    def insert(version_value, tombstone=False):
        names = [*key, version] + ([deleted] if tombstone else [])
        values = [value(n) for n in key] + [f"CAST({version_value} AS {types[version]})"]
        if tombstone:
            values.append("1")
        return (
            f"INSERT INTO {database}.{table} ({', '.join(names)}) SELECT {', '.join(values)}"
        )

    identity = " AND ".join(f"{name} = {value(name)}" for name in key)
    statements = [insert(1), insert(2)]
    if deleted:
        statements.append(insert(3, tombstone=True))
    return statements, identity


def prove_rmt_replacement(admin, required=NATIVE_IDENTITY_TABLES):
    """Every ReplacingMergeTree identity table keeps exactly its newest version."""
    tables = admin.query(
        "SELECT name, engine_full, sorting_key FROM system.tables WHERE database = 'acceptance_v1' "
        "AND engine = 'ReplicatedReplacingMergeTree' ORDER BY name"
    ).result_rows
    proven = []
    for local, engine_full, sorting_key in tables:
        table = local.removesuffix("_local")
        arguments = _engine_arguments(engine_full)[2:]
        version = arguments[0].strip("`")
        deleted = arguments[1].strip("`") if len(arguments) > 1 else None
        columns = admin.query(
            "SELECT name, type FROM system.columns WHERE database = 'acceptance_v1' AND table = %(t)s "
            "AND default_kind NOT IN ('MATERIALIZED', 'ALIAS', 'EPHEMERAL')",
            parameters={"t": table},
        ).result_rows
        statements, identity = replacement_statements(table, columns, sorting_key, version, None)
        for sql in statements:
            admin.command(sql)
        latest = admin.query(
            f"SELECT count(), toString(max({version})), uniqExact(_shard_num) "
            f"FROM acceptance_v1.{table} FINAL WHERE {identity}"
        ).first_row
        newest = admin.query(f"SELECT toString(CAST(2 AS {dict(columns)[version]}))").first_row[0]
        assert latest == (1, newest, 1), (table, latest)
        if deleted:
            tombstone, _ = replacement_statements(table, columns, sorting_key, version, deleted)
            admin.command(tombstone[-1])
            remaining = admin.query(
                f"SELECT count() FROM acceptance_v1.{table} FINAL WHERE {identity}"
            ).first_row[0]
            assert remaining == 0, (table, remaining)
        proven.append(table)
    missing = sorted(set(required) - set(proven))
    assert not missing, f"identity tables without a replacement proof: {missing}"
    print(f"PASS ReplacingMergeTree replacement on {len(proven)} identity tables")
    return {"rmt_replacement_all_identity_tables": True, "rmt_replacement_tables": proven}


# The hosted runner's own disk is not a cluster property: its free-space
# warnings are recorded, never waived when critical.
ENVIRONMENT_CONDITIONS = frozenset({"disk_free"})


def health_report(client, topology, steps=None, sample_seconds=1.0):
    from tracer.services.clickhouse.v2.cluster_health import check_health

    return check_health(client, topology, steps=steps, sample_seconds=sample_seconds)


def health_problems(report):
    """Why ``report`` is not healthy (empty list = healthy, every condition checked)."""
    problems = [
        f"{c} not checked" for c, state in report.conditions.items() if state == "not_checked"
    ]
    problems += [
        f"{f.severity} {f.condition}: {f.subject}: {f.detail}"
        for f in report.findings
        if f.severity == "critical" or f.condition not in ENVIRONMENT_CONDITIONS
    ]
    return problems


def wait_for_health(probe, accept, deadline_s, interval_s=2.0, clock=time.monotonic, sleep=time.sleep):
    """Poll ``probe()`` until ``accept(report)`` is empty; (report, seconds) or raise."""
    start = clock()
    while True:
        report = probe()
        problems = accept(report)
        if not problems:
            return report, round(clock() - start, 3)
        if clock() - start >= deadline_s:
            raise AssertionError(f"health not reached in {deadline_s} s: {problems}")
        sleep(interval_s)


def prove_health_baseline(client, topology, steps, deadline_s=120, **wait):
    """ch25_cluster_health's library reports every condition ok on the fresh cluster."""
    report, seconds = wait_for_health(
        lambda: health_report(client, topology, steps), health_problems, deadline_s, **wait
    )
    print(f"PASS cluster health baseline: all {len(report.conditions)} conditions checked, healthy after {seconds} s")
    return {"cluster_health_baseline": True, "health_baseline_seconds": seconds}


def prove_health_detects_replica_loss(survivor, topology, stopped, deadline_s=60, **wait):
    """With ``stopped`` = (shard, replica) down, health reports it within ``deadline_s``."""
    shard, replica = stopped

    def detected(report):
        names = {(f.condition, f.severity, f.subject.split(" (")[0]) for f in report.findings}
        missing = []
        if ("node_unreachable", "critical", f"shard {shard} replica {replica}") not in names:
            missing.append("node_unreachable")
        if not any(
            c == "replica_inactive" and s == "critical" and subject.startswith(f"shard {shard} ")
            for c, s, subject in names
        ):
            missing.append("replica_inactive")
        return missing

    # No counter sampling: every fan-out query already pays the stopped
    # node's connection timeout, and detection needs only the two findings.
    report, seconds = wait_for_health(
        lambda: health_report(survivor, topology, sample_seconds=0), detected, deadline_s, **wait
    )
    conditions = sorted({f.condition for f in report.findings if f.severity == "critical"})
    print(f"PASS cluster health detected the stopped replica in {seconds} s: {conditions}")
    return {
        "health_detected_replica_loss": True,
        "health_detection_seconds": seconds,
        "health_detection_conditions": conditions,
    }


def prove_health_after_recovery(client, topology, steps, deadline_s=180, **wait):
    """After the replica returns, every condition is checked and healthy again."""
    report, seconds = wait_for_health(
        lambda: health_report(client, topology, steps), health_problems, deadline_s, **wait
    )
    print(f"PASS cluster health after recovery: healthy after {seconds} s")
    return {
        "cluster_health_after_recovery": True,
        "health_recovery_seconds": seconds,
        "health_conditions": dict(report.conditions),
        "health_environment_findings": [
            f"{f.severity} {f.condition}: {f.subject}: {f.detail}" for f in report.findings
        ],
    }


def outage_row(coordinator, stamp):
    project, session, user = (str(uuid.uuid4()) for _ in range(3))
    # Three equal-weight shards. Ask CH to hash the actual UUID/String types
    # used by the reviewed routing expression. The survivor read independently
    # establishes that we really did reach the stopped replica's shard.
    trace = coordinator.query(
        "SELECT trace FROM (SELECT arrayJoin(%(candidates)s) AS trace) "
        "WHERE modulo(cityHash64(toUUID(%(project)s), trace), 3) = 0 LIMIT 1",
        parameters={"project": project, "candidates": [str(uuid.uuid4()) for _ in range(100)]},
    ).first_row[0]
    return [str(uuid.uuid4()), project, trace, session, user, stamp, 1, stamp, stamp]


def assert_trace_copy(client, row):
    assert client.query(
        "SELECT toString(id), toString(session_id) FROM acceptance_v1.traces_local WHERE project_id = %(project)s",
        parameters={"project": row[1]},
    ).result_rows == [(row[2], row[3])]


def check_distribution_files(clients):
    for client in clients:
        files = client.query("SELECT sum(data_files), sum(broken_data_files) FROM system.distribution_queue").first_row
        assert tuple(files) == (0, 0), files


def check_fault_rows(client, row, ids):
    project, trace, session, user = row[1:5]
    scope = {"p": project}
    actual = client.query(
        "SELECT id, trace_id, toString(trace_session_id), toString(end_user_id) FROM acceptance_v1.spans_local "
        "WHERE project_id = %(p)s ORDER BY id", parameters=scope,
    ).result_rows
    assert actual == [(i, trace, session, user) for i in sorted(ids)], actual
    # No FINAL, no count comparison between peers: each replica must have the
    # exact group and contribution predicted by the input IDs (including zero
    # extra groups and zero duplicate rows).
    for table, dimension, expected in (("spans_per_session_local", "trace_session_id", session),
                                       ("span_user_rollup_local", "end_user_id", user)):
        states = client.query(
            f"SELECT toString({dimension}), countMerge(span_count) FROM acceptance_v1.{table} "
            f"WHERE project_id = %(p)s GROUP BY {dimension}", parameters=scope,
        ).result_rows
        assert states == [(expected, len(ids))], (table, states)


def prove_recovery_convergence(clients, row, ids):
    for client in clients[:2]:
        for table in ("spans_local", "spans_per_session_local", "span_user_rollup_local"):
            _sync(client, table)
        check_fault_rows(client, row, ids)
    return {"post_recovery_convergence": True}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", required=True)
    parser.add_argument("--allow-faults", action="store_true")
    parser.add_argument(
        "--application",
        action="store_true",
        help="Require real app migrations, full CDC bootstrap and insert/update/delete",
    )
    parser.add_argument("--collector-probe", help="Compiled cluster_acceptance Go test binary for the real span writer.")
    args = parser.parse_args()
    run(args.directory, args.allow_faults, args.application, args.collector_probe)
