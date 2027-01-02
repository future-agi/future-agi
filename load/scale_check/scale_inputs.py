"""Read and check a run bundle (the five JSON files one journey run leaves behind).

The checker never guesses: a file in the wrong shape stops the check with a named code. Error
text names files and keys only, never what a file contained.
"""

import json
import math
import pathlib

JOURNEYS = ("j1", "j2", "j3", "j4", "j5", "j6", "j7", "smoke")
ROW_CLASSES = ("read", "write", "span_ingest", "other")
SERIES = {
    "gateway_overhead_ms": "gateway_overhead",
    "relay_overhead_ms": "relay_overhead",
}
FAILURE_KINDS = (
    "unexpected_5xx",
    "unexpected_429",
    "injected",
    "intentional_backpressure",
    "other",
)
PHASES = ("hold", "burst")
FILES = ("run", "load", "drain", "resources", "probes")
SCHEMAS = {
    "run": "scale-run/1",
    "load": "scale-load/1",
    "drain": "scale-drain/1",
    "resources": "scale-resources/1",
    "probes": "scale-probes/1",
}
INTERRUPTED_EXIT = 75


class InputError(Exception):
    def __init__(self, code, message):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _bad(where, what):
    raise InputError("bad_value", f"{where}: {what}")


def _number(where, value, minimum=0.0):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _bad(where, "must be a number")
    if not math.isfinite(value) or value < minimum:
        _bad(where, f"must be a finite number of at least {minimum}")
    return value


def _integer(where, value):
    if isinstance(value, bool) or not isinstance(value, int):
        _bad(where, "must be a whole number")
    if value < 0:
        _bad(where, "must not be negative")
    return value


def _string(where, value, allow_empty=False):
    if not isinstance(value, str) or (not value and not allow_empty):
        _bad(where, "must be a text value")
    return value


def _boolean(where, value):
    if not isinstance(value, bool):
        _bad(where, "must be true or false")
    return value


def _object(where, value):
    if not isinstance(value, dict):
        _bad(where, "must be an object")
    return value


def _list(where, value):
    if not isinstance(value, list):
        _bad(where, "must be a list")
    return value


def _key(where, obj, key):
    if key not in obj:
        _bad(f"{where}.{key}", "is missing")
    return obj[key]


def _schema(name, obj):
    _object(name, obj)
    if obj.get("schema") != SCHEMAS[name]:
        raise InputError("bad_schema", f"{name}.json must be {SCHEMAS[name]}")


def _journey(name, obj):
    journey = obj.get("journey")
    if journey not in JOURNEYS:
        raise InputError(
            "unknown_journey", f"{name}.json names a journey this checker does not know"
        )
    return journey


def validate_run(run):
    _schema("run", run)
    _journey("run", run)
    if run.get("mode") not in ("full", "smoke"):
        _bad("run.mode", "must be full or smoke")
    _string("run.run_id", _key("run", run, "run_id"))
    _string("run.head", _key("run", run, "head"), allow_empty=True)
    _string("run.implementation", _key("run", run, "implementation"), allow_empty=True)
    _string("run.version", _key("run", run, "version"), allow_empty=True)
    outcome = _key("run", run, "outcome")
    if outcome not in ("completed", "interrupted", "failed"):
        _bad("run.outcome", "must be completed, interrupted or failed")
    exit_code = _integer("run.exit_code", _key("run", run, "exit_code"))
    if exit_code == INTERRUPTED_EXIT and outcome != "interrupted":
        _bad("run.exit_code", "75 means interrupted")
    if outcome == "failed" and exit_code == 0:
        _bad("run.exit_code", "a failed run must have a non-zero exit_code")
    if "reason" in run and run["reason"] is not None:
        _string("run.reason", run["reason"], allow_empty=True)
    _integer("run.intentional_failures", run.get("intentional_failures", 0))
    _object("run.phases", _key("run", run, "phases"))


def _validate_row(where, row):
    _object(where, row)
    _string(f"{where}.name", _key(where, row, "name"))
    if _key(where, row, "class") not in ROW_CLASSES:
        _bad(f"{where}.class", f"must be one of {', '.join(ROW_CLASSES)}")
    _integer(f"{where}.count", _key(where, row, "count"))
    for field in ("p50_ms", "p95_ms", "p99_ms"):
        _number(f"{where}.{field}", _key(where, row, field))
    failures = _object(f"{where}.failures", _key(where, row, "failures"))
    for kind in FAILURE_KINDS:
        _integer(f"{where}.failures.{kind}", _key(f"{where}.failures", failures, kind))


def validate_load(load):
    _schema("load", load)
    _journey("load", load)
    phases = _object("load.phases", _key("load", load, "phases"))
    if "hold" not in phases:
        _bad("load.phases.hold", "is missing")
    for phase, body in phases.items():
        if phase not in PHASES:
            _bad(f"load.phases.{phase}", "is not a known phase")
        rows = _list(
            f"load.phases.{phase}.requests",
            _key(
                f"load.phases.{phase}",
                _object(f"load.phases.{phase}", body),
                "requests",
            ),
        )
        for i, row in enumerate(rows):
            _validate_row(f"load.phases.{phase}.requests.{i}", row)
    for name, by_phase in _object("load.series", load.get("series", {})).items():
        if name not in SERIES:
            _bad(f"load.series.{name}", "is not a known series")
        for phase, reading in _object(f"load.series.{name}", by_phase).items():
            if phase not in PHASES:
                _bad(f"load.series.{name}.{phase}", "is not a known phase")
            reading = _object(f"load.series.{name}.{phase}", reading)
            _integer(
                f"load.series.{name}.{phase}.count",
                _key(f"load.series.{name}.{phase}", reading, "count"),
            )
            _number(
                f"load.series.{name}.{phase}.p95_ms",
                _key(f"load.series.{name}.{phase}", reading, "p95_ms"),
            )
    if "fairness" in load:
        fairness = _object("load.fairness", load["fairness"])
        for field in ("normal_p95_ms", "quiet_p95_ms"):
            _number(f"load.fairness.{field}", _key("load.fairness", fairness, field))


def validate_drain(drain):
    _schema("drain", drain)
    _journey("drain", drain)
    for field in ("in_flight", "failed_count", "reaped_count", "total_terminal"):
        _integer(f"drain.{field}", _key("drain", drain, field))
    _number("drain.drain_seconds", _key("drain", drain, "drain_seconds"))
    details = _object("drain.details", _key("drain", drain, "details"))
    for i, check in enumerate(
        _list("drain.details.checks", _key("drain.details", details, "checks"))
    ):
        _object(f"drain.details.checks.{i}", check)
        _string(
            f"drain.details.checks.{i}.name",
            _key(f"drain.details.checks.{i}", check, "name"),
        )
        _integer(
            f"drain.details.checks.{i}.violations",
            _key(f"drain.details.checks.{i}", check, "violations"),
        )
    for i, item in enumerate(
        _list("drain.details.infra", _key("drain.details", details, "infra"))
    ):
        _object(f"drain.details.infra.{i}", item)
        _string(
            f"drain.details.infra.{i}.name",
            _key(f"drain.details.infra.{i}", item, "name"),
        )
        _number(
            f"drain.details.infra.{i}.value",
            _key(f"drain.details.infra.{i}", item, "value"),
        )
    _boolean("drain.details.timed_out", _key("drain.details", details, "timed_out"))


def validate_resources(res):
    _schema("resources", res)
    containers = _list("resources.containers", _key("resources", res, "containers"))
    for i, c in enumerate(containers):
        where = f"resources.containers.{i}"
        _object(where, c)
        _string(f"{where}.name", _key(where, c, "name"))
        _boolean(f"{where}.oom_killed", _key(where, c, "oom_killed"))
        _integer(f"{where}.restart_count", _key(where, c, "restart_count"))
        _integer(f"{where}.cgroup_oom_kill", _key(where, c, "cgroup_oom_kill"))
        _number(f"{where}.memory_peak_bytes", _key(where, c, "memory_peak_bytes"))
    host = _object("resources.host", _key("resources", res, "host"))
    _integer(
        "resources.host.oom_kill_delta", _key("resources.host", host, "oom_kill_delta")
    )
    _number(
        "resources.host.ram_peak_bytes", _key("resources.host", host, "ram_peak_bytes")
    )
    _number(
        "resources.host.ram_total_bytes",
        _key("resources.host", host, "ram_total_bytes"),
        minimum=1,
    )
    pg = _object("resources.postgres", _key("resources", res, "postgres"))
    _integer(
        "resources.postgres.total_connections_peak",
        _key("resources.postgres", pg, "total_connections_peak"),
    )
    _integer(
        "resources.postgres.active_plus_idle_in_tx_peak",
        _key("resources.postgres", pg, "active_plus_idle_in_tx_peak"),
    )
    ch = _object("resources.clickhouse", _key("resources", res, "clickhouse"))
    _number(
        "resources.clickhouse.memory_peak_bytes",
        _key("resources.clickhouse", ch, "memory_peak_bytes"),
    )
    _number(
        "resources.clickhouse.memory_limit_bytes",
        _key("resources.clickhouse", ch, "memory_limit_bytes"),
        minimum=1,
    )
    _integer(
        "resources.clickhouse.pool_wait_timeouts",
        _key("resources.clickhouse", ch, "pool_wait_timeouts"),
    )
    cores = _object("resources.stack_cores", _key("resources", res, "stack_cores"))
    _number(
        "resources.stack_cores.max_seconds_at_or_above_95_pct_during_hold",
        _key(
            "resources.stack_cores", cores, "max_seconds_at_or_above_95_pct_during_hold"
        ),
    )


def validate_probes(probes):
    _schema("probes", probes)
    _journey("probes", probes)
    _string("probes.route", _key("probes", probes, "route"))
    _integer("probes.probe_count", _key("probes", probes, "probe_count"))
    _number("probes.main_content_p95_ms", _key("probes", probes, "main_content_p95_ms"))
    _number("probes.first_click_p95_ms", _key("probes", probes, "first_click_p95_ms"))
    _integer("probes.page_errors", _key("probes", probes, "page_errors"))


VALIDATORS = {
    "run": validate_run,
    "load": validate_load,
    "drain": validate_drain,
    "resources": validate_resources,
    "probes": validate_probes,
}


def validate_baseline(found):
    """Check a stored baseline the way a run file is checked: a number that is not a real number
    would otherwise read as no regression."""
    _object("baseline", found)
    _string("baseline.journey", _key("baseline", found, "journey"))
    _string("baseline.implementation", _key("baseline", found, "implementation"))
    _string("baseline.version", _key("baseline", found, "version"))
    metrics = _object("baseline.metrics", _key("baseline", found, "metrics"))
    if not metrics:
        _bad("baseline.metrics", "must hold at least one number")
    for key, value in metrics.items():
        _number(f"baseline.metrics.{key}", value)
    if "probes" in found:
        for key, value in _object("baseline.probes", found["probes"]).items():
            _number(f"baseline.probes.{key}", value)
    return found


def validate(bundle):
    """Check every file in `bundle` and that they agree on the journey. Returns the bundle."""
    validate_run(bundle["run"])
    outcome = bundle["run"]["outcome"]
    if outcome == "interrupted":
        return bundle
    if outcome == "completed":
        for name in ("load", "drain", "resources"):
            if name not in bundle:
                raise InputError("missing_file", f"{name}.json is missing")
    for name in FILES[1:]:
        if name in bundle:
            VALIDATORS[name](bundle[name])
    journey = bundle["run"]["journey"]
    for name in ("load", "drain", "probes"):
        if name in bundle and bundle[name]["journey"] != journey:
            raise InputError(
                "journey_mismatch",
                f"{name}.json is for a different journey than run.json",
            )
    return bundle


_MISSING = object()


def _read(directory, name, required):
    path = directory / f"{name}.json"
    if not path.is_file():
        if required:
            raise InputError("missing_file", f"{name}.json is missing")
        return _MISSING
    try:
        return json.loads(path.read_text())
    except (ValueError, OSError):
        raise InputError("bad_json", f"{name}.json is not valid JSON") from None


def load_bundle(path):
    directory = pathlib.Path(path)
    if not directory.is_dir():
        raise InputError("missing_file", "the run folder does not exist")
    run = _read(directory, "run", True)
    validate_run(run)
    if run["outcome"] == "interrupted":
        return {"run": run}
    bundle = {"run": run}
    require_completed = run["outcome"] == "completed"
    for name in FILES[1:]:
        found = _read(directory, name, require_completed and name != "probes")
        if found is not _MISSING:
            bundle[name] = found
    return validate(bundle)
