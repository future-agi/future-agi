"""Driver for the FA v1.59.1 -> FINAL migration qualification (OME-194/533).

The suite runs only when ``QUAL_FROM_TREE`` names a checkout of the FROM tree
(v1.59.1, 1cca6b23) and ``QUAL_WORK`` a writable directory; otherwise every
test skips. It needs PostgreSQL (``PG_HOST``/``PG_PORT``/``PG_USER``/
``PG_PASSWORD``, a role that may create databases), and the Redis/ClickHouse
that ``manage.py migrate`` needs, all in the test environment only.

Every database state is a real ``manage.py migrate`` run, in a child process,
of the FROM tree (``QUAL_FROM_TREE``) or the TO tree (``QUAL_TO_TREE``,
default: this checkout). Child output goes to ``$QUAL_WORK/logs`` and is
never echoed; reports carry counts, migration names and row ids only. The
synthetic encryption key comes from the test environment
(``INTEGRATION_ENCRYPTION_KEY``) and is never written by this suite.
"""

import fcntl
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
FROM_TREE = os.environ.get("QUAL_FROM_TREE", "")
TO_TREE = os.environ.get("QUAL_TO_TREE", str(HERE.parents[1]))
WORK = Path(os.environ.get("QUAL_WORK", "/nonexistent-qual-work"))
FROM_SHA = "1cca6b23710ca1a2b7aeae1fe974556173c4a71c"
REFUSAL_A = "Webhook credential migration refused"
REFUSAL_B_0104 = "An agent definition still has an API key that is not stored encrypted"
REFUSAL_B_0103 = "Agent credential storage is unavailable"
REFUSAL_B_0104_UNREADABLE = "An agent definition's stored API key does not decrypt"
KEY_REFUSAL = "INTEGRATION_ENCRYPTION_KEY must be set to a stable Fernet key"
KEY_REFUSAL_B = "Agent credential migration requires a valid persistent"

requires_qual_env = pytest.mark.skipif(
    not (FROM_TREE and Path(FROM_TREE, "manage.py").is_file() and WORK.is_dir()),
    reason="FA migration qualification needs QUAL_FROM_TREE (v1.59.1 checkout) and QUAL_WORK",
)


# --- marker and logs ---------------------------------------------------------


def marker():
    """The run marker every seeded value carries (random, kept in QUAL_WORK)."""
    if os.environ.get("QUAL_MARKER"):
        return os.environ["QUAL_MARKER"]
    path = WORK / "marker"
    with _file_lock("marker"):
        if not path.exists():
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as handle:
                handle.write("qualmark" + secrets.token_hex(12))
        os.environ["QUAL_MARKER"] = path.read_text().strip()
    return os.environ["QUAL_MARKER"]


PREFIX = os.environ.get("QUAL_DB_PREFIX", "qual")  # a scratch run uses its own databases


def log_dir():
    path = WORK / os.environ.get("QUAL_LOG_DIR", "logs")
    path.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def _file_lock(name):
    WORK.mkdir(parents=True, exist_ok=True)
    with open(WORK / f".{name}.lock", "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def tag():
    return hashlib.sha256(marker().encode()).hexdigest()[:8]


# --- databases ---------------------------------------------------------------


def _admin():
    import psycopg

    return psycopg.connect(
        host=os.environ["PG_HOST"], port=int(os.environ.get("PG_PORT", "5432")),
        user=os.environ["PG_USER"], password=os.environ.get("PG_PASSWORD", ""),
        dbname=os.environ.get("QUAL_ADMIN_DB", "postgres"), autocommit=True,
    )


def db_exists(name):
    with _admin() as conn:
        return conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", [name]).fetchone() is not None


def drop_db(name):
    with _admin() as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def clone_db(source, target):
    drop_db(target)
    with _admin() as conn:
        conn.execute(f'CREATE DATABASE "{target}" TEMPLATE "{source}"')
    return target


def create_db(name):
    drop_db(name)
    with _admin() as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    return name


def sql(db, statement, params=None):
    import psycopg

    with psycopg.connect(
        host=os.environ["PG_HOST"], port=int(os.environ.get("PG_PORT", "5432")),
        user=os.environ["PG_USER"], password=os.environ.get("PG_PASSWORD", ""),
        dbname=db, autocommit=True,
    ) as conn:
        cursor = conn.execute(statement, params or [])
        return cursor.fetchall() if cursor.description else cursor.rowcount


def applied(db, app):
    return [r[0] for r in sql(db, "SELECT name FROM django_migrations WHERE app = %s ORDER BY id", [app])]


def columns(db, table):
    return {r[0] for r in sql(db, "SELECT column_name FROM information_schema.columns WHERE table_name = %s", [table])}


def table_digest(db, table, cols):
    """sha256 over the ordered rows of ``cols`` (compared in-test, never shown)."""
    rows = sql(db, f"SELECT {', '.join(cols)} FROM {table} ORDER BY id")
    return hashlib.sha256(repr(rows).encode()).hexdigest()


# --- child processes ---------------------------------------------------------


class Run:
    def __init__(self, args, code, output, seconds, log):
        self.args, self.code, self.output, self.seconds, self.log = args, code, output, seconds, log

    @property
    def ok(self):
        return self.code == 0

    def tail(self, lines=12):
        """The last lines, with every line that could carry a value redacted:
        the marker, the key, a Fernet-shaped token, a PostgreSQL row DETAIL."""
        return "\n".join(_redact(line) for line in self.output.splitlines()[-lines:])

    def says(self, text):
        """Whether the child output contains ``text`` (a bool, so a failing
        assert never shows the output itself)."""
        return text in self.output


_FERNETISH = re.compile(r"gAAAAA[A-Za-z0-9_-]{20,}")


def _redact(line):
    key = os.environ.get("INTEGRATION_ENCRYPTION_KEY", "")
    if marker() in line or (key and key in line) or _FERNETISH.search(line) or "DETAIL" in line or "Failing row" in line:
        return "<redacted line>"
    return line


def _env(db, extra=None, drop=()):
    env = dict(os.environ)
    env.update({"PG_DB": db, "QUAL_MARKER": marker(), "PYTHONDONTWRITEBYTECODE": "1",
                "STARTUP_DB_MUTATION_MODE": "operator", "SERVICE_TYPE": "bootstrap"})
    for name in drop:
        env.pop(name, None)
    env.update(extra or {})
    return env


def run(tree, db, args, name, extra_env=None, drop_env=(), timeout=3600):
    """Run ``python <args>`` in ``tree`` against database ``db``; log to a file."""
    log = log_dir() / f"{name}.log"
    start = time.monotonic()
    with open(log, "w") as handle:
        proc = subprocess.run(
            [sys.executable, *args], cwd=tree, env=_env(db, extra_env, drop_env),
            stdout=handle, stderr=subprocess.STDOUT, timeout=timeout,
        )
    return Run(args, proc.returncode, log.read_text(errors="replace"), time.monotonic() - start, log)


def manage(tree, db, *args, name, **kw):
    return run(tree, db, ["manage.py", *args], name, **kw)


def spawn(tree, db, args, name, extra_env=None):
    log = open(log_dir() / f"{name}.log", "w")
    return subprocess.Popen([sys.executable, *args], cwd=tree, env=_env(db, extra_env),
                            stdout=log, stderr=subprocess.STDOUT)


def result_line(run_, prefix):
    for line in reversed(run_.output.splitlines()):
        if line.startswith(prefix + " "):
            return json.loads(line[len(prefix) + 1:])
    raise AssertionError(f"{prefix} line missing (exit {run_.code}):\n{run_.tail()}")


APPLY = re.compile(r"^\s*Applying (\S+)\.\.\.")
DONE = re.compile(r"\bOK \(([\d.]+)s\)\s*$")


def durations(output):
    """[(app.migration, seconds or None)] in order, from ``migrate -v 2``. A
    migration that prints puts its `` OK (n.nnns)`` at the end of a later line."""
    found = []
    for line in output.splitlines():
        m = APPLY.match(line)
        if m:
            found.append([m.group(1), None])
        done = DONE.search(line)
        if done and found and found[-1][1] is None:
            found[-1][1] = float(done.group(1))
    return [tuple(item) for item in found]


UNAPPLY = re.compile(r"^\s*Unapplying (\S+)\.\.\.")


def unapplying(output):
    """[app.migration] in the order ``migrate <app> <prev>`` started reversing them."""
    return [m.group(1) for m in map(UNAPPLY.match, output.splitlines()) if m]


def unapplied_in_reverse_order(db_before, db_after, output, app):
    """The migrations a reverse committed, in the order it reversed them."""
    gone = set(db_before) - set(db_after)
    order = [n.split(".", 1)[1] for n in unapplying(output) if n.startswith(app + ".")]
    return [n for n in order if n in gone]


def last_started(output):
    names = [n for n, _ in durations(output)]
    return names[-1] if names else None


def readback(db, name, tree=None, writes=None, chains="A,B,C", expect_clear=False):
    args = [str(HERE / "readback_to.py"), "--chains", chains]
    if writes:
        args += ["--writes", str(writes)]
    if expect_clear:
        args.append("--expect-clear")
    out = run(tree or TO_TREE, db, args, name)
    return result_line(out, "QUAL-READBACK")


def record(name, payload):
    """Value-free evidence (counts, names, ids) for RESULT.md."""
    path = WORK / "evidence"
    path.mkdir(parents=True, exist_ok=True)
    (path / f"{name}.json").write_text(json.dumps(payload, indent=1, sort_keys=True))


# --- shared states (built once per marker, under a file lock) ---------------


def _state_ready(db):
    if not db_exists(db):
        return False
    return bool(sql(db, "SELECT to_regclass('qual_harness_state') IS NOT NULL")[0][0])


def _mark_ready(db, payload):
    sql(db, "CREATE TABLE qual_harness_state (payload text)")
    sql(db, "INSERT INTO qual_harness_state VALUES (%s)", [json.dumps(payload)])


def state_payload(db):
    return json.loads(sql(db, "SELECT payload FROM qual_harness_state")[0][0])


def from_migrated():
    """An empty database migrated to FROM (marker independent)."""
    db = "qual_from_migrated"
    with _file_lock(db):
        if not _state_ready(db):
            create_db(db)
            out = manage(FROM_TREE, db, "migrate", "-v", "2", name="step1-from-migrate")
            assert out.ok, f"migrate to FROM failed:\n{out.tail()}"
            _mark_ready(db, {"seconds": out.seconds, "migrations": len(durations(out.output))})
    return db


def from_seeded():
    """FROM-migrated plus the synthetic seed written through FROM's models."""
    db = f"qual_from_seeded_{tag()}"
    with _file_lock(db):
        if not _state_ready(db):
            clone_db(from_migrated(), db)
            sql(db, "DROP TABLE qual_harness_state")
            out = run(FROM_TREE, db, [str(HERE / "seed_from.py")], "step1-seed")
            assert out.ok, f"seed failed:\n{out.tail()}"
            seed = result_line(out, "QUAL-SEED")
            check = readback(db, "step1-seed-readback", tree=FROM_TREE, expect_clear=True)
            _mark_ready(db, {"seed": seed, "check": check})
    return db


def to_upgraded():
    """from_seeded() migrated to TO in ONE ``manage.py migrate`` run."""
    db = f"qual_to_upgraded_{tag()}"
    with _file_lock(db):
        if not _state_ready(db):
            clone_db(from_seeded(), db)
            sql(db, "DROP TABLE qual_harness_state")
            plan = manage(TO_TREE, db, "migrate", "--plan", name="step2-plan")
            assert plan.ok, f"migrate --plan failed:\n{plan.tail()}"
            out = manage(TO_TREE, db, "migrate", "-v", "2", name="step2-migrate")
            assert out.ok, f"FROM -> TO migrate failed at {last_started(out.output)}:\n{out.tail()}"
            _mark_ready(db, {"plan_lines": [l for l in plan.output.splitlines() if l.startswith("  ")],
                             "durations": durations(out.output), "seconds": out.seconds})
    return db


def migrated_to(target_app, target, name):
    """from_seeded() migrated by TO to ``target_app target`` (and what it needs)."""
    db = f"{PREFIX}_{name}_{tag()}"
    clone_db(from_seeded(), db)
    sql(db, "DROP TABLE qual_harness_state")
    out = manage(TO_TREE, db, "migrate", target_app, target, "-v", "2", name=f"{name}-to-{target_app}-{target}")
    if not out.ok:  # not an AssertionError: a strict xfail must not absorb it
        raise RuntimeError(f"migrate {target_app} {target} failed:\n{out.tail()}")
    return db


def fernet_key():
    from cryptography.fernet import Fernet

    return Fernet.generate_key().decode()
