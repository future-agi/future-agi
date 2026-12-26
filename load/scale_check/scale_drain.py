"""The drain adapter (version 1, for the current Postgres tables).

One pluggable place that turns "is the run's work all finished?" into the canonical JSON the
checker reads, so the checker itself never names a table. Every state check is an allowlist: a
row passes only when its state is in the model's `finished` set, so a state nobody classified
counts as stuck. Queries are text built from finished_sets.json plus validated UUIDs and run
through one psql call with no shell.

Unproven until the scale stack exists: the Temporal, Kafka, mock-daytona and collector readers.
Each has no default; a reader that is not configured stops the adapter instead of reading zero.
"""

import http.client
import json
import pathlib
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
SCHEMA = "scale-drain/1"
UUID = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
WORD = re.compile(r"[A-Za-z0-9_]+")
NAME = re.compile(r"[A-Za-z0-9_.]+")
WHOLE_NUMBER = re.compile(r"(?<![\w.\-])-?\d+(?![\w.])")
WORK_KEYWORDS = ("finished", "any")
MAX_ANSWER_BYTES = 1024 * 1024
FORBIDDEN_SQL = (";", "--", "/*", "*/")
SQL_FIELDS = ("from", "org", "column", "where", "violation")


class DrainError(Exception):
    pass


def _plain(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _work_values(where, values, check):
    if isinstance(values, str):
        if values not in WORK_KEYWORDS:
            raise DrainError(f"{where} must be finished, any or a list of states")
        return
    if not isinstance(values, list) or not values:
        raise DrainError(f"{where} must be finished, any or a list of states")
    known = set(check.get("finished", [])) | set(check.get("non_terminal", []))
    for value in values:
        if not _plain(WORD, value) or value not in known:
            raise DrainError(f"{where} names a state that check does not have")


def validate_sets(sets):
    if sets.get("schema") != "scale-finished-sets/1":
        raise DrainError("finished_sets.json has the wrong schema")
    for name, check in sets["checks"].items():
        if not _plain(NAME, name):
            raise DrainError(f"bad check name {name!r}")
        if check["kind"] not in ("state", "violation"):
            raise DrainError(f"{name}: kind must be state or violation")
        for field in SQL_FIELDS:
            text = check.get(field, "")
            if not isinstance(text, str) or any(bad in text for bad in FORBIDDEN_SQL):
                raise DrainError(
                    f"{name}.{field} holds a character a query must not carry"
                )
        if check["kind"] == "state":
            if not _plain(NAME, check.get("column")):
                raise DrainError(f"{name}: a state check needs a column")
            if not isinstance(check.get("finished"), list) or not check["finished"]:
                raise DrainError(f"{name}: a state check needs a finished set")
        for field in ("finished", "non_terminal"):
            for value in check.get(field, []):
                if not _plain(WORD, value):
                    raise DrainError(
                        f"{name}.{field} holds a value that is not a plain word"
                    )
    for name in sets["infra"]:
        if not _plain(NAME, name):
            raise DrainError(f"bad infra name {name!r}")
    for journey, spec in sets["work"].items():
        for group in ("terminal", "failed", "reaped"):
            for item in spec[group]:
                where = f"work.{journey}.{group}"
                if item["check"] not in sets["checks"]:
                    raise DrainError(f"{where} names a check that does not exist")
                _work_values(where, item.get("values"), sets["checks"][item["check"]])
                extra = item.get("and", "")
                if not isinstance(extra, str) or any(
                    bad in extra for bad in FORBIDDEN_SQL
                ):
                    raise DrainError(
                        f"{where} holds a character a query must not carry"
                    )
    return sets


def load_sets(path=None):
    path = pathlib.Path(path) if path else HERE / "finished_sets.json"
    return validate_sets(json.loads(path.read_text()))


def _text_list(value):
    return (
        isinstance(value, list)
        and bool(value)
        and all(isinstance(v, str) for v in value)
    )


def validate_config(config):
    """Check a drain config file's shape. A shape that would read zero everywhere is refused."""
    if not isinstance(config, dict):
        raise DrainError("the drain config must be a JSON object")
    if not _text_list(config.get("psql")):
        raise DrainError("psql must be a list of text, the command that opens psql")
    if not _text_list(config.get("orgs")):
        raise DrainError("orgs must list the organization ids the run used")
    commands = config.get("infra_commands")
    if not isinstance(commands, dict) or not all(
        isinstance(name, str) and _text_list(argv) for name, argv in commands.items()
    ):
        raise DrainError("infra_commands must map each reading to a command list")
    timeout = config.get("timeout_seconds", 300)
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or timeout <= 0
    ):
        raise DrainError("timeout_seconds must be a number above zero")
    url = config.get("daytona_url")
    if url is not None and not isinstance(url, str):
        raise DrainError("daytona_url must be text")
    return config


def _orgs(org_ids):
    for org in org_ids:
        if not _plain(UUID, org):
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


def collect(journey, org_ids, fetch, sets=None):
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
        "failed_count": failed,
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


def run_command(argv, timeout=120):
    """Run a command with no shell and return its text output.

    A failure names the program only: the arguments may carry a password.
    """
    try:
        done = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, check=False
        )
    except subprocess.TimeoutExpired:
        raise DrainError(f"{argv[0]} did not finish in {timeout} seconds") from None
    except OSError:
        raise DrainError(f"{argv[0]} could not be started") from None
    if done.returncode != 0:
        raise DrainError(f"{argv[0]} exited {done.returncode}")
    return done.stdout


def fetch_url(url):
    # Only ever the scale stack's own internal address, named in the drain config.
    if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
        raise DrainError("a drain address must be http or https")
    try:
        with urllib.request.urlopen(url, timeout=10) as answer:
            body = answer.read(MAX_ANSWER_BYTES + 1)
        if len(body) > MAX_ANSWER_BYTES:
            raise DrainError("a drain address answered with more than 1 MiB")
        return body.decode()
    except (
        urllib.error.URLError,
        http.client.HTTPException,
        OSError,
        UnicodeDecodeError,
    ):
        raise DrainError("a drain address could not be read") from None


def _first_int(text, what):
    """The one whole number in a command's answer; anything murkier stops the adapter."""
    found = WHOLE_NUMBER.findall(text)
    if len(found) != 1:
        raise DrainError(f"{what} did not answer with exactly one number")
    number = int(found[0])
    if number < 0:
        raise DrainError(f"{what} answered with a negative number")
    return number


class PsqlFetcher:
    """Counts rows through one psql command and reads infra numbers through configured readers."""

    def __init__(self, psql_argv, runner, infra_sources):
        self.psql_argv = list(psql_argv)
        self.runner = runner
        self.infra_sources = infra_sources

    def count(self, sql):
        answer = self.runner(
            self.psql_argv + ["-X", "-v", "ON_ERROR_STOP=1", "-At", "-c", sql]
        )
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
            and body["count"] >= 0
        ):
            return body["count"]
        raise DrainError("mock-daytona answered in a shape the adapter does not know")

    return read
