"""Per-worker test resources for opt-in pytest-xdist runs.

Without ``-n`` there is no ``PYTEST_XDIST_WORKER`` and nothing here changes.
Stdlib only: imported by ``tfc/settings/test.py`` before Django settings load.
One ``-n`` run per test stack: two runs would share the ``gwN`` names.
"""

import fcntl
import os
import re
import tempfile
from collections.abc import Iterator, Mapping, MutableMapping
from contextlib import contextmanager
from urllib.parse import urlsplit, urlunsplit

# One Redis db per worker, skipping the serial dbs 0 (REDIS_URL) and 2 (locks).
_WORKER_REDIS_DBS = (1, *range(3, 16))
MAX_XDIST_WORKERS = len(_WORKER_REDIS_DBS)
BASE_CH_DATABASE_VARIABLE = "FI_XDIST_BASE_CH_DATABASE"
_WORKER_ID = re.compile(r"^gw(\d+)$")


def xdist_worker_index(environ: Mapping[str, str] = os.environ) -> int | None:
    """``N`` for xdist worker ``gwN``; ``None`` outside xdist."""

    worker = environ.get("PYTEST_XDIST_WORKER")
    if not worker:
        return None
    match = _WORKER_ID.fullmatch(worker)
    if match is None:
        raise RuntimeError(f"unexpected PYTEST_XDIST_WORKER {worker!r}")
    return int(match.group(1))


def worker_scoped_name(name: str, environ: Mapping[str, str] = os.environ) -> str:
    """``name`` serially; ``name_gwN`` on xdist worker ``gwN``."""

    worker = environ.get("PYTEST_XDIST_WORKER")
    return f"{name}_{worker}" if worker else name


def worker_neutral_param_id(value: object) -> str | None:
    """Parametrize ``ids`` hook for values that embed the worker's database name.

    xdist needs identical node ids on every worker; serially (no base recorded)
    it returns None, so pytest's default id is used unchanged.
    """

    base = os.environ.get(BASE_CH_DATABASE_VARIABLE)
    database = os.environ.get("CH_DATABASE")
    if base and database and isinstance(value, str):
        return value.replace(database, base)
    return None


def _with_redis_db(url: str, db: int) -> str:
    return urlunsplit(urlsplit(url)._replace(path=f"/{db}"))


def isolate_xdist_worker(environ: MutableMapping[str, str] = os.environ) -> str | None:
    """Point this xdist worker at its own ClickHouse database and Redis db."""

    index = xdist_worker_index(environ)
    if index is None:
        return None
    worker = environ["PYTEST_XDIST_WORKER"]
    # Also marks the environment as done, so a child process does not suffix twice.
    if BASE_CH_DATABASE_VARIABLE in environ:
        return worker

    base = environ.get("CH25_DATABASE") or environ.get("CH_DATABASE") or "test_tfc"
    environ[BASE_CH_DATABASE_VARIABLE] = base
    for variable in ("CH_DATABASE", "CH25_DATABASE"):
        environ[variable] = worker_scoped_name(environ.get(variable) or base, environ)
    if index >= MAX_XDIST_WORKERS:
        # A replacement for a crashed worker gets a fresh id; it would share a
        # live worker's Redis db, so refuse instead.
        raise RuntimeError(
            f"xdist worker {worker}: only gw0..gw{MAX_XDIST_WORKERS - 1} get their "
            "own Redis db; rerun with --max-worker-restart=0 or fewer workers"
        )
    # Serial runs keep these on dbs 0 and 2; a worker shares one db for all.
    redis_db = _WORKER_REDIS_DBS[index]
    for variable in (
        "REDIS_URL",
        "REDIS_LOCK_URL",
        "REDIS_STATE_URL",
        "REDIS_CACHE_URL",
        "CHANNEL_REDIS_URL",
    ):
        if environ.get(variable):
            environ[variable] = _with_redis_db(environ[variable], redis_db)
    # Legacy Replicated tables use Keeper paths without the database name, so
    # two worker databases would claim the same replica path.
    environ["CH_USE_REPLICATED_ENGINES"] = "false"
    return worker


def xdist_test_lock_path(testrunuid: str) -> str:
    """The lock file the workers of one ``-n`` run share (``workerinput``)."""

    return os.path.join(tempfile.gettempdir(), f"fi-xdist-{testrunuid}.lock")


@contextmanager
def hold_test_lock(path: str, *, exclusive: bool) -> Iterator[None]:
    """Hold the run's test lock while one test runs on this xdist worker.

    Every test holds it shared; an ``exclusive`` test holds it alone, so it
    runs while no other worker runs a test. ``flock`` gives a waiting
    exclusive lock no priority over new shared ones, so each test first passes
    a gate: an exclusive test keeps the gate while it waits and runs, and the
    other workers finish their current test, then wait at the gate. Closing
    the files releases both locks, also when the process dies.
    """

    with open(f"{path}.gate", "a") as gate, open(path, "a") as tests:
        fcntl.flock(gate, fcntl.LOCK_EX)
        fcntl.flock(tests, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        if not exclusive:
            fcntl.flock(gate, fcntl.LOCK_UN)
        yield
