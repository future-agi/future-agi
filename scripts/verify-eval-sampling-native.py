#!/usr/bin/env python3
"""Small sampling proof on a real TrajectDB, without Docker or a shared server.

Run with the backend's Python environment and a TrajectDB binary
(futureagi/.ci/trajectdb-binary.sh copies one out of the pinned image):

    python scripts/verify-eval-sampling-native.py --trajectdb /path/to/trajectdb

Every case gets a server of its own on a free loopback port, with the
application's schema pack and rows from the application's span writer. The
servers and their data are removed at the end.
This is a SQL correctness fixture, not a production-scale benchmark or a
substitute for PostgreSQL migrations and the managed browser flow.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
PROJECT = "ba052ed0-921f-4aa9-972d-7bbbc79e5d30"
NOW = datetime(2026, 10, 21, tzinfo=UTC)
STARTED = datetime(2026, 10, 19, 12, tzinfo=UTC)


def load_application() -> None:
    sys.path.insert(0, str(ROOT / "futureagi"))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.test")
    import django

    django.setup()


def span_rows(rows: list[dict]) -> list[dict]:
    """The stored form of the fixture rows, made by the application's writer."""
    from tracer.services.trajectdb.writers.adapter import (
        SPAN_FIELDS,
        epoch_ns,
        span_row,
    )

    created = STARTED + timedelta(seconds=1)
    stored = []
    for row in rows:
        span = {
            **dict.fromkeys(SPAN_FIELDS),
            "project_id": PROJECT,
            "trace_id": row["trace"],
            "id": row["id"],
            "parent_span_id": row.get("parent", ""),
            "trace_session_id": row.get("session"),
            "end_user_id": row.get("user"),
            "observation_type": row.get("type", "llm"),
            "status": "OK",
            "start_time": STARTED,
            "end_time": created,
            "created_at": created,
            "updated_at": created,
            "span_attributes": {
                **row.get("attributes", {}),
                **row.get("numbers", {}),
                "positive": bool(row.get("positive", False)),
            },
        }
        converted = span_row(span, ingested_at_ns=epoch_ns(created))
        if "version" in row:
            converted["_version"] = row["version"]
        stored.append(converted)
    return stored


def build_cases() -> list[SimpleNamespace]:
    from tracer.services.eval_tasks.sampling.policy import (
        rate_selects,
        unit_hash,
        validate_policy,
    )

    def identity(name):
        return str(uuid.uuid5(uuid.NAMESPACE_URL, name))

    def contact(name, **extra):
        session = identity(name)
        rows = []
        for trace_index in range(2):
            trace = identity(f"{name}/trace/{trace_index}")
            root = uuid.uuid5(uuid.NAMESPACE_URL, trace).hex[:16]
            for child in range(2):
                rows.append(
                    {
                        "id": root
                        if not child
                        else uuid.uuid5(uuid.NAMESPACE_URL, f"{trace}/child").hex[:16],
                        "trace": trace,
                        "session": session,
                        "parent": "" if not child else root,
                        **extra,
                    }
                )
        return rows

    base = {
        "version": 1,
        "sampling_unit": "session",
        "mode": "closed",
        "window": {"start": "2026-10-19T00:00:00Z", "end": "2026-10-20T00:00:00Z"},
        "default": {"target_n": 1},
    }
    cases = []

    def case(
        name,
        rows,
        policy,
        method,
        expected,
        *,
        remap=None,
        row_type="spans",
        filters=None,
        row_options=None,
    ):
        task = SimpleNamespace(
            project_id=PROJECT, row_type=row_type, filters=filters or {}
        )
        if policy.get("mode") == "live":
            window = {"start": policy["window"]["start"], "end": None}
            policy = {**policy, "window": window}
        cases.append(
            SimpleNamespace(
                name=name,
                rows=span_rows(rows),
                traces=sorted({row["trace"] for row in rows}),
                remap=remap,
                task=task,
                policy=validate_policy(policy, now=NOW, row_type=row_type),
                method=method,
                row_options=row_options or {},
                expected=expected,
            )
        )

    rows = contact("first") + contact("second")
    units = [f"session:{identity(name)}" for name in ("first", "second")]
    winner = min(units, key=lambda unit: unit_hash("native-proof", unit))
    case(
        "closed-hash-quota",
        rows,
        base,
        "members",
        {"units": [winner], "probabilities": [0.5], "populations": [2]},
    )
    case(
        "contact-row-counts",
        rows,
        base,
        "preview",
        {"cells": 1, "eligible_units": 2, "selected_units": 1, "selected_rows": 4},
    )
    case(
        "trace-rows-session-unit",
        rows,
        base,
        "preview",
        {"cells": 1, "eligible_units": 2, "selected_units": 1, "selected_rows": 2},
        row_type="traces",
    )
    case(
        "session-rows-session-unit",
        rows,
        base,
        "preview",
        {"cells": 1, "eligible_units": 2, "selected_units": 1, "selected_rows": 1},
        row_type="sessions",
    )
    population = []
    expected_units = []
    for locale in range(5):
        for category in range(4):
            cell = []
            for index in range(2 if category == 3 else 3):
                name = f"l{locale}/c{category}/{index}"
                population.extend(
                    contact(
                        name,
                        attributes={"locale": f"l{locale}", "category": f"c{category}"},
                        positive=category == 3,
                    )
                )
                cell.append(f"session:{identity(name)}")
            expected_units.extend(
                sorted(cell, key=lambda unit: unit_hash("native-proof", unit))[:2]
            )
    stratified = {
        **base,
        "group_by": [{"key": "locale"}, {"key": "category"}],
        "strata": [
            {
                "name": "rare",
                "filters": [{"key": "positive", "op": "in", "values": [True]}],
                "rate": 10,
                "rare_below": 2,
            },
            {"name": "control", "filters": [], "target_n": 2},
        ],
        "default": {"target_n": 0},
    }
    case(
        "twenty-cells-ordered-overlap",
        population,
        stratified,
        "preview",
        {"cells": 20, "eligible_units": 55, "selected_units": 40, "selected_rows": 160},
    )
    case(
        "twenty-cells-exact-members",
        population,
        stratified,
        "members",
        {
            "units": sorted(expected_units),
            "probabilities": [2 / 3, 1],
            "populations": [2, 3],
        },
    )
    missing = contact("custom", attributes={"contact_id": "contact-one"})[:2] + [
        dict(row, session=None) for row in contact("missing")[:2]
    ]
    for behavior, count, row_count in (("exclude", 1, 2), ("row", 3, 4)):
        case(
            f"missing-custom-{behavior}",
            missing,
            {
                **base,
                "sampling_unit": "attribute",
                "unit_attribute": {"key": "contact_id"},
                "missing_id": behavior,
                "default": {"rate": 100},
            },
            "preview",
            {
                "cells": 1,
                "eligible_units": count,
                "selected_units": count,
                "selected_rows": row_count,
            },
        )
    for unit, column, table in (
        ("session", "session", "trace_session_id_remap"),
        ("user", "user", "end_user_id_remap"),
    ):
        old_a, old_b, new = [
            identity(f"{unit}-{name}") for name in ("old-a", "old-b", "new")
        ]
        mapped = []
        for index, value in enumerate((old_a, old_b, new)):
            mapped.extend(
                [
                    dict(row, **{column: value})
                    for row in contact(f"mapped-{unit}-{index}")[:1]
                ]
            )
        remap = (
            table,
            [{"old_id": old, "new_id": new, "version": 1} for old in (old_a, old_b)],
        )
        case(
            f"canonical-{unit}",
            mapped,
            {**base, "sampling_unit": unit},
            "members",
            {
                "units": [f"{unit}:{min(old_a, old_b)}"],
                "probabilities": [1],
                "populations": [1],
            },
            remap=remap,
        )
    live_rows = [row for index in range(32) for row in contact(f"live-{index}")]
    expected_rows = sorted(
        row["id"]
        for row in live_rows
        if rate_selects("native-proof", f"session:{row['session']}", 12.5)
    )
    case(
        "live-contact-hash",
        live_rows,
        {**base, "mode": "live", "default": {"rate": 12.5}},
        "rows",
        {"selected_row_ids": expected_rows},
    )
    filtered = rows + [dict(row, type="embedding") for row in contact("excluded")]
    case(
        "row-filter-before-unit-population",
        filtered,
        base,
        "preview",
        {"cells": 1, "eligible_units": 2, "selected_units": 1, "selected_rows": 4},
        filters={"observation_type": ["llm"]},
    )
    witness_rows = contact("witness")
    for row in witness_rows:
        row["attributes"] = {"locale": "en" if row["parent"] else "excluded"}
    case(
        "filter-bound-trace-inputs",
        witness_rows,
        base,
        "witnesses",
        {
            "witness_span_ids": sorted(
                row["id"] for row in witness_rows if row["parent"]
            ),
        },
        row_type="traces",
        filters={
            "filters": [
                {
                    "column_id": "locale",
                    "filter_config": {
                        "col_type": "SPAN_ATTRIBUTE",
                        "filter_type": "text",
                        "filter_op": "in",
                        "filter_value": ["en"],
                    },
                }
            ]
        },
    )
    late_rows = contact("late-arrival")
    late_rows[-1]["version"] = int(NOW.timestamp()) * 1_000_000_000 - 1_000_000_000
    case(
        "late-physical-arrival-old-event-time",
        late_rows,
        base,
        "rows",
        {
            "row_ids": [late_rows[-1]["id"]],
        },
        row_options={
            "arrival_floor": NOW - timedelta(seconds=5),
            "unit_ids": [f"session:{late_rows[-1]['session']}"],
        },
    )
    # A JSON 42 and 42.0 are one number. TrajectDB renders a stored Float64
    # 42 as '42', so numeric predicates must compare numbers, not text.
    scores = {
        "score-int": contact("score-int", numbers={"score": 42}),
        "score-fraction": contact("score-fraction", numbers={"score": 42.5}),
        "score-text": contact("score-text", attributes={"score": "42"}),
        "score-word": contact("score-word", attributes={"score": "abc"}),
    }
    for op, values, matching in (
        ("in", [42.0], ("score-int", "score-text")),
        ("in", [42], ("score-int", "score-text")),
        ("not_in", [42.0], ("score-fraction", "score-word")),
        ("in", ["abc", 42.5], ("score-fraction", "score-word")),
    ):
        case(
            f"numeric-stratum-{op}-{'-'.join(map(str, values))}",
            [row for rows in scores.values() for row in rows],
            {
                **base,
                "strata": [
                    {
                        "name": "match",
                        "filters": [{"key": "score", "op": op, "values": values}],
                        "rate": 100,
                    }
                ],
                "default": {"rate": 0},
            },
            "members",
            {
                "units": sorted(f"session:{identity(name)}" for name in matching),
                "probabilities": [1],
                "populations": [len(matching)],
            },
        )
    rate_rows = [contact(f"exact-rate-{index}")[0] for index in range(100)]
    ranked_units = sorted(
        [f"session:{row['session']}" for row in rate_rows],
        key=lambda unit: unit_hash("native-proof", unit),
    )
    for rate in (7, 14, 28):
        case(
            f"exact-closed-percent-{rate}",
            rate_rows,
            {**base, "default": {"rate": rate}},
            "members",
            {
                "units": sorted(ranked_units[:rate]),
                "probabilities": [rate / 100],
                "populations": [100],
            },
        )
    return cases


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@contextlib.contextmanager
def server(binary: str, data: Path, *, keep: bool = False):
    """A client of a TrajectDB on ``data``. The server is killed at the end, or
    shut down in order when its data is used again (``keep``)."""
    from tracer.services.trajectdb.client import TrajectDbClient
    from tracer.services.trajectdb.errors import TrajectDbError

    # The server reads TRAJECTDB_* too: keep the caller's settings out of it.
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("TRAJECTDB_")
    }
    environment["TRAJECTDB_AUTO_COST_ESTIMATION"] = "false"
    address = f"127.0.0.1:{free_port()}"
    log = data.with_suffix(".log")
    with log.open("w") as output:
        process = subprocess.Popen(
            [binary, "serve", "--data", str(data), "--bind", address]
            + ["--health-bind", f"127.0.0.1:{free_port()}"]
            + ["--allow-insecure-bind", "--max-query-memory-mb", "512"],
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            env=environment,
        )
    client = TrajectDbClient(f"http://{address}", timeout_seconds=30)
    try:
        for _ in range(200):
            if process.poll() is not None:
                raise RuntimeError(f"TrajectDB stopped: {log.read_text()[-2000:]}")
            try:
                client.select_one()
                break
            except TrajectDbError:
                time.sleep(0.05)
        else:
            raise RuntimeError("TrajectDB did not become ready")
        yield client, address
    finally:
        client.close()
        if keep:
            process.terminate()
        else:
            process.kill()
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


@contextlib.contextmanager
def application_on(url: str):
    """The application's own readers, pointed at ``url``."""
    from django.conf import settings
    from django.test import override_settings

    from tracer.services.trajectdb.client import close_trajectdb_clients

    # A server of ours has no credentials, whatever the caller's settings hold.
    config = {
        key: "" if "KEY" in key or "CA_CERT" in key else value
        for key, value in settings.TRAJECTDB.items()
    }
    close_trajectdb_clients()
    try:
        with override_settings(TRAJECTDB={**config, "TRAJECTDB_URL": url}):
            yield
    finally:
        close_trajectdb_clients()


def ask(case: SimpleNamespace) -> list[dict]:
    """What the application answers for a case, as rows ``check`` can read."""
    from tracer.services.eval_tasks.sampling.query import SamplingQuery
    from tracer.services.eval_tasks.sampling.witnesses import TraceWitnessReader

    if case.method == "witnesses":
        found = TraceWitnessReader(case.task).read(case.traces)
        return [{"witness_span_id": witness.span_id} for witness in found]
    query = SamplingQuery(case.task, case.policy, "native-proof", NOW)
    if case.method == "preview":
        fields = ("stratum", "eligible_units", "eligible_rows", "expected_units")
        fields += ("expected_rows", "selected_units", "selected_rows")
        return [dict(zip(fields, cell, strict=True)) for cell in query.preview()]
    if case.method == "members":
        fields = ("unit_id", "stratum", "inclusion_probability", "population_size")
        return [
            dict(zip(fields, member, strict=True))
            for block in query.members()
            for member in block
        ]
    if case.policy["mode"] == "closed":
        blocks = query.member_rows(**case.row_options)
        return [{"row_id": row_id} for block in blocks for row_id, _ in block]
    rows = [row for block in query.live_rows(None) for row in block]
    decided = query.live_decisions(sorted({unit for _, unit in rows}))
    selected = {decision.unit_id: decision.selected for decision in decided}
    return [{"row_id": row_id, "selected": selected[unit]} for row_id, unit in rows]


def check(expected: dict, rows: list[dict]) -> None:
    if "units" in expected:
        assert sorted(row["unit_id"] for row in rows) == sorted(expected["units"]), rows
        assert (
            sorted({row["inclusion_probability"] for row in rows})
            == expected["probabilities"]
        ), rows
        assert (
            sorted({int(row["population_size"]) for row in rows})
            == expected["populations"]
        ), rows
    elif "row_ids" in expected:
        assert sorted(row["row_id"] for row in rows) == expected["row_ids"], rows
    elif "witness_span_ids" in expected:
        assert (
            sorted(row["witness_span_id"] for row in rows)
            == expected["witness_span_ids"]
        ), rows
    elif "selected_row_ids" in expected:
        assert (
            sorted(row["row_id"] for row in rows if row["selected"])
            == expected["selected_row_ids"]
        ), rows
    else:
        assert len(rows) == expected["cells"], rows
        for key in ("eligible_units", "selected_units", "selected_rows"):
            assert sum(int(row[key]) for row in rows) == expected[key], (key, rows)


def verify(binary: str) -> None:
    from tracer.services.trajectdb.apply_schema import main as apply_schema

    def run(case: SimpleNamespace) -> bool:
        data = directory / case.name
        shutil.copytree(empty, data)
        with server(binary, data) as (client, address):
            client.insert_rows("spans", case.rows)
            if case.remap:
                client.insert_rows(*case.remap)
            try:
                with application_on(f"http://{address}"):
                    check(case.expected, ask(case))
            # Whatever a case raises is its failure, and the others still run.
            except Exception as error:  # noqa: BLE001
                # The client keeps the server's own words out of its message.
                said = getattr(error, "detail", "")
                reason = f"{type(error).__name__}: {str(error)[:600]} {said}"
                print(f"FAIL {case.name}: {reason}", flush=True)
                return False
        print(f"PASS {case.name}", flush=True)
        return True

    cases = build_cases()
    with tempfile.TemporaryDirectory(prefix="sampling-native-") as temporary:
        directory = Path(temporary)
        # The schema pack is applied once; every case starts from a copy.
        empty = directory / "empty"
        with server(binary, empty, keep=True) as (_, address):
            if apply_schema(["--url", f"http://{address}"]):
                raise SystemExit("The TrajectDB schema pack did not apply")
        # One at a time: the application has one TrajectDB per process.
        failed = [run(case) for case in cases].count(False)
    if failed:
        raise SystemExit(f"FAIL {failed} of {len(cases)} TrajectDB sampling cases")
    print(
        f"PASS {len(cases)} TrajectDB sampling cases (at most 220 spans per case; not a load benchmark)"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--trajectdb", required=True, help="Path of the TrajectDB executable"
    )
    options = parser.parse_args()
    load_application()
    verify(options.trajectdb)
