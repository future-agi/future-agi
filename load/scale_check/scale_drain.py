"""The drain adapter (version 1, for the current Postgres tables).

One pluggable place that turns "is the run's work all finished?" into the canonical JSON the
checker reads, so the checker itself never names a table. Every state check is an allowlist: a
row passes only when its state is in the model's `finished` set, so a state nobody classified
counts as stuck. Queries are text built from finished_sets.json plus validated UUIDs and run
through one psql call with no shell.

Unproven until the scale stack exists: the Temporal, Kafka, mock-daytona and collector readers.
Each has no default; a reader that is not configured stops the adapter instead of reading zero.
"""

import json
import pathlib
import re
import subprocess
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
SCHEMA = "scale-drain/1"
UUID = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
WORD = re.compile(r"^[A-Za-z0-9_]+$")
NAME = re.compile(r"^[A-Za-z0-9_.]+$")
FORBIDDEN_SQL = (";", "--", "/*", "*/")
SQL_FIELDS = ("from", "org", "column", "where", "violation")


class DrainError(Exception):
    pass


def validate_sets(sets):
    if sets.get("schema") != "scale-finished-sets/1":
        raise DrainError("finished_sets.json has the wrong schema")
    for name, check in sets["checks"].items():
        if not NAME.match(name):
            raise DrainError(f"bad check name {name!r}")
        if check["kind"] not in ("state", "violation"):
            raise DrainError(f"{name}: kind must be state or violation")
        for field in SQL_FIELDS:
            text = check.get(field, "")
            if any(bad in text for bad in FORBIDDEN_SQL):
                raise DrainError(
                    f"{name}.{field} holds a character a query must not carry"
                )
        for field in ("finished", "non_terminal"):
            for value in check.get(field, []):
                if not WORD.match(value):
                    raise DrainError(
                        f"{name}.{field} holds a value that is not a plain word"
                    )
    for name in sets["infra"]:
        if not NAME.match(name):
            raise DrainError(f"bad infra name {name!r}")
    for journey, spec in sets["work"].items():
        for group in ("terminal", "failed", "reaped"):
            for item in spec[group]:
                if item["check"] not in sets["checks"]:
                    raise DrainError(
                        f"work.{journey}.{group} names a check that does not exist"
                    )
                if "and" in item and any(bad in item["and"] for bad in FORBIDDEN_SQL):
                    raise DrainError(
                        f"work.{journey}.{group} holds a character a query must not carry"
                    )
    return sets


def load_sets(path=None):
    path = pathlib.Path(path) if path else HERE / "finished_sets.json"
    return validate_sets(json.loads(path.read_text()))


def _orgs(org_ids):
    for org in org_ids:
        if not UUID.match(org):
            raise ValueError("an organization id is not a UUID")
    if not org_ids:
        return "ARRAY[]::uuid[]"
    return "ARRAY[" + ", ".join(f"'{o}'" for o in org_ids) + "]::uuid[]"


def _in(values):
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


def _base(name, check, org_ids):
    sql = f"SELECT COUNT(*) /* {name} */ FROM {check['from']} WHERE {check['org']} = ANY({_orgs(org_ids)})"
    if check.get("where"):
        sql += f" AND {check['where']}"
    return sql


def query(name, check, org_ids):
    """Count the rows of one drain check that are NOT finished (state) or that break its rule."""
    sql = _base(name, check, org_ids)
    if check["kind"] == "violation":
        return sql + f" AND ({check['violation']})"
    col = check["column"]
    return sql + f" AND ({col} IS NULL OR {col} NOT IN {_in(check['finished'])})"


def work_query(name, check, org_ids, values, extra):
    """Count rows for the failed-rate and reaped-rate: those in `values`, all rows, or finished ones."""
    sql = _base(name, check, org_ids)
    if values == "finished":
        sql += f" AND {check['column']} IN {_in(check['finished'])}"
    elif values != "any":
        sql += f" AND {check['column']} IN {_in(values)}"
    if extra:
        sql += f" AND ({extra})"
    return sql


def collect(journey, org_ids, fetch, sets=None, intentional_failures=0):
    """Read one snapshot of everything the journey could have left behind."""
    sets = sets or load_sets()
    checks = [(n, c) for n, c in sets["checks"].items() if journey in c["journeys"]]
    infra = [n for n, journeys in sets["infra"].items() if journey in journeys]
    if journey not in ("j1", "j2", "j3", "j4", "j5", "j6", "j7", "smoke"):
        raise DrainError("unknown journey")
    out_checks, in_flight = [], 0
    for name, check in checks:
        violations = fetch.count(query(name, check, org_ids))
        out_checks.append({"name": name, "violations": violations})
        if check["kind"] == "state":
            in_flight += violations
    out_infra = [{"name": name, "value": fetch.infra(name)} for name in infra]
    spec = sets["work"].get(journey)
    terminal = failed = reaped = 0
    if spec:
        for group in ("terminal", "failed", "reaped"):
            for i, item in enumerate(spec[group]):
                counted = fetch.count(
                    work_query(
                        f"work.{group}.{i}",
                        sets["checks"][item["check"]],
                        org_ids,
                        item["values"],
                        item.get("and"),
                    )
                )
                if group == "terminal":
                    terminal += counted
                elif group == "failed":
                    failed += counted
                else:
                    reaped += counted
    return {
        "schema": SCHEMA,
        "journey": journey,
        "in_flight": in_flight,
        "failed_unexpected": max(0, failed - intentional_failures),
        "reaped_count": reaped,
        "total_terminal": terminal,
        "drain_seconds": 0.0,
        "details": {"checks": out_checks, "infra": out_infra, "timed_out": False},
    }


def is_drained(snapshot):
    details = snapshot["details"]
    return (
        snapshot["in_flight"] == 0
        and all(c["violations"] == 0 for c in details["checks"])
        and all(i["value"] == 0 for i in details["infra"])
    )


def poll_until_drained(collect_once, clock, sleep, timeout=300, interval=5):
    """Poll until a clean snapshot or `timeout` seconds after traffic stopped; time it."""
    started = clock()
    while True:
        snapshot = collect_once()
        elapsed = clock() - started
        if is_drained(snapshot):
            timed_out = False
            break
        if elapsed >= timeout:
            timed_out = True
            break
        sleep(min(interval, timeout - elapsed))
    result = json.loads(json.dumps(snapshot))
    result["drain_seconds"] = float(elapsed)
    result["details"]["timed_out"] = timed_out
    return result


def run_command(argv):
    """Run a command with no shell and return its text output."""
    done = subprocess.run(
        argv, capture_output=True, text=True, timeout=120, check=False
    )
    if done.returncode != 0:
        raise DrainError(f"{argv[0]} exited {done.returncode}")
    return done.stdout


def fetch_url(url):
    # Only ever the scale stack's own internal address, named in the drain config.
    with urllib.request.urlopen(url, timeout=10) as answer:
        return answer.read().decode()


def _first_int(text, what):
    found = re.search(r"-?\d+", text)
    if not found:
        raise DrainError(f"{what} did not answer with a number")
    return int(found.group(0))


class PsqlFetcher:
    """Counts rows through one psql command and reads infra numbers through configured readers."""

    def __init__(self, psql_argv, runner, infra_sources):
        self.psql_argv = list(psql_argv)
        self.runner = runner
        self.infra_sources = infra_sources

    def count(self, sql):
        answer = self.runner(self.psql_argv + ["-At", "-c", sql])
        text = answer.strip()
        if not re.fullmatch(r"\d+", text):
            raise DrainError("psql did not answer with a count")
        return int(text)

    def infra(self, name):
        source = self.infra_sources.get(name)
        if source is None:
            raise DrainError(f"no reader is configured for {name}")
        if callable(source):
            return source()
        return _first_int(self.runner(list(source)), name)


def mock_daytona_reader(base_url, opener):
    """Count active sandboxes from mock-daytona's `GET /_debug/sandboxes` (shape to confirm with the stack)."""

    def read():
        try:
            body = json.loads(opener(base_url.rstrip("/") + "/_debug/sandboxes"))
        except ValueError:
            raise DrainError("mock-daytona did not answer with JSON") from None
        if isinstance(body, list):
            return len(body)
        if (
            isinstance(body, dict)
            and isinstance(body.get("count"), int)
            and not isinstance(body["count"], bool)
        ):
            return body["count"]
        raise DrainError("mock-daytona answered in a shape the adapter does not know")

    return read
