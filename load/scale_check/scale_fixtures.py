"""Constructed run bundles for the scale checker's tests.

No scale stack exists yet, so every file here is built in the shape CONTRACT.md fixes. When the
Locust journeys and the drain adapter run for real, replace these with recorded bundles and keep
the mutation tests: they are what shows each gate can fail.
"""

import copy
import json
import pathlib

HERE = pathlib.Path(__file__).resolve().parent
SETS = json.loads((HERE / "finished_sets.json").read_text())
JOURNEYS = ["j1", "j2", "j3", "j4", "j5", "j6", "j7", "smoke"]
SANDBOX_JOURNEYS = ["j1", "j2", "j7", "smoke"]
CLASS_OF = {"j5": "read", "j6": "span_ingest", "smoke": "read"}
SERIES_OF = {"j6": "gateway_overhead_ms", "j7": "relay_overhead_ms"}


def required_checks(journey):
    return [n for n, c in SETS["checks"].items() if journey in c["journeys"]]


def required_infra(journey):
    return [n for n, js in SETS["infra"].items() if journey in js]


def _row(name, cls, count=400, p95=200.0):
    return {
        "name": name,
        "class": cls,
        "count": count,
        "p50_ms": p95 / 4,
        "p95_ms": p95,
        "p99_ms": p95 * 1.5,
        "failures": {
            "unexpected_5xx": 0,
            "unexpected_429": 0,
            "injected": 0,
            "intentional_backpressure": 0,
            "other": 0,
        },
    }


def _phase(journey, p95):
    cls = CLASS_OF.get(journey, "write")
    rows = [
        _row(f"{journey} main", cls, p95=p95),
        _row(f"{journey} aux", cls, p95=p95 / 4),
    ]
    if journey in SERIES_OF:
        rows.append(_row(f"{journey} chat", "other", p95=2500))
    return {"requests": rows}


def bundle(journey="j1", mode=None):
    mode = mode or ("smoke" if journey == "smoke" else "full")
    load = {
        "schema": "scale-load/1",
        "journey": journey,
        "phases": {"hold": _phase(journey, 180.0), "burst": _phase(journey, 260.0)},
    }
    if journey in SERIES_OF:
        load["series"] = {
            SERIES_OF[journey]: {
                "hold": {"count": 300, "p95_ms": 90.0},
                "burst": {"count": 90, "p95_ms": 120.0},
            }
        }
    if journey == "j4":
        load["fairness"] = {"normal_p95_ms": 300.0, "quiet_p95_ms": 200.0}
    checks = [{"name": n, "violations": 0} for n in required_checks(journey)]
    infra = [{"name": n, "value": 0} for n in required_infra(journey)]
    return {
        "run": {
            "schema": "scale-run/1",
            "journey": journey,
            "mode": mode,
            "run_id": f"{journey}-0001",
            "head": "a" * 40,
            "implementation": "python-django",
            "version": "b" * 40,
            "outcome": "completed",
            "exit_code": 0,
            "intentional_failures": 0,
            "phases": {
                "warmup": {"seconds": 60},
                "ramp": {"seconds": 180},
                "hold": {"seconds": 120, "users": 30},
                "burst": {"seconds": 30, "users": 50},
            },
        },
        "load": load,
        "drain": {
            "schema": "scale-drain/1",
            "journey": journey,
            "in_flight": 0,
            "failed_unexpected": 2,
            "reaped_count": 1,
            "total_terminal": 1000,
            "drain_seconds": 60.0,
            "details": {"checks": checks, "infra": infra, "timed_out": False},
        },
        "resources": {
            "schema": "scale-resources/1",
            "containers": [
                {
                    "name": "backend",
                    "oom_killed": False,
                    "restart_count": 0,
                    "cgroup_oom_kill": 0,
                    "memory_peak_bytes": 2 * 1024**3,
                },
                {
                    "name": "clickhouse",
                    "oom_killed": False,
                    "restart_count": 0,
                    "cgroup_oom_kill": 0,
                    "memory_peak_bytes": 2 * 1024**3,
                },
            ],
            "host": {
                "oom_kill_delta": 0,
                "ram_peak_bytes": 20 * 1024**3,
                "ram_total_bytes": 32 * 1024**3,
            },
            "postgres": {
                "total_connections_peak": 150,
                "active_plus_idle_in_tx_peak": 100,
            },
            "clickhouse": {
                "memory_peak_bytes": 2 * 1024**3,
                "memory_limit_bytes": 3 * 1024**3,
                "pool_wait_timeouts": 0,
            },
            "stack_cores": {"max_seconds_at_or_above_95_pct_during_hold": 10},
        },
        "probes": {
            "schema": "scale-probes/1",
            "journey": journey,
            "route": "/dashboard/example",
            "probe_count": 25,
            "main_content_p95_ms": 1200.0,
            "first_click_p95_ms": 90.0,
            "page_errors": 0,
        },
    }


def mutate(b, path, value):
    """Return a deep copy of bundle `b` with the item at dotted `path` set to `value`.

    A path part that is all digits indexes a list.
    """
    out = copy.deepcopy(b)
    node = out
    parts = path.split(".")
    for part in parts[:-1]:
        node = node[int(part)] if part.isdigit() else node[part]
    last = parts[-1]
    if last.isdigit():
        node[int(last)] = value
    else:
        node[last] = value
    return out


def write_bundle(directory, b):
    directory = pathlib.Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    for key in ("run", "load", "drain", "resources", "probes"):
        if key in b and b[key] is not None:
            (directory / f"{key}.json").write_text(json.dumps(b[key], indent=2))
    return directory
