"""The databases of a benchmark run: a Postgres database and a ClickHouse database of
its own, never those of a deployment.

``prepare`` makes them like the test suite does (migrations, the ClickHouse schema) and
keeps them for the next run. ``Worlds`` puts the worlds of a run in and takes back
what a case has changed.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ee.agent_bench.chat import changes, store
from ee.agent_bench.chat.world import World, build_world

FEATURES = frozenset({"falcon_ai", "agentic_eval", "error_feed", "optimization"})


def prepare() -> None:
    """Only with ``tfc.settings.test``: its databases are throw-away ones."""
    from django.conf import settings
    from django.db import connection, connections

    if not getattr(settings, "TESTING", False):
        raise RuntimeError(
            "The chat benchmark runs with DJANGO_SETTINGS_MODULE=tfc.settings.test."
        )
    wanted = settings.DATABASES["default"]["TEST"]["NAME"]
    if not wanted.startswith("test_"):
        raise RuntimeError(f"{wanted} is not the name of a test database.")
    if connection.settings_dict["NAME"] != wanted:
        if not _use_if_complete(wanted):
            connection.creation.create_test_db(
                verbosity=0, autoclobber=True, serialize=False, keepdb=True
            )
        for other in connections.all():
            if other.alias != connection.alias:
                other.creation.set_as_test_mirror(connection.settings_dict)
    _hold_alone()
    prepare_clickhouse()
    changes.install()


_LOCK = 4_120_260_101
_held: list[Any] = []


def _hold_alone() -> None:
    """Two runs on one database would take each other's world away in the middle of a
    case. The lock lasts as long as this process."""
    if _held:
        return
    from django.db import connection

    own = connection.copy()
    with own.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [_LOCK])
        if not cursor.fetchone()[0]:
            name = own.settings_dict["NAME"]
            own.close()
            raise RuntimeError(f"Another chat benchmark is running on {name}.")
    _held.append(own)


def release() -> None:
    while _held:
        _held.pop().close()


def _use_if_complete(name: str) -> bool:
    """Take the database as it is when no migration is missing. Django needs minutes to
    find that out on a busy machine, because it loads all of them."""
    from django.apps import apps
    from django.conf import settings
    from django.db import OperationalError, connection

    on_disk = {
        (app.label, file.stem)
        for app in apps.get_app_configs()
        for file in (Path(app.path) / "migrations").glob("[0-9]*.py")
    }
    before = connection.settings_dict["NAME"]
    connection.close()
    connection.settings_dict["NAME"] = settings.DATABASES["default"]["NAME"] = name
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT to_regclass('django_migrations')")
            if cursor.fetchone()[0]:
                cursor.execute("SELECT app, name FROM django_migrations")
                if on_disk <= set(cursor.fetchall()):
                    return True
    except OperationalError:
        pass  # there is none yet
    connection.close()
    connection.settings_dict["NAME"] = settings.DATABASES["default"]["NAME"] = before
    return False


def prepare_clickhouse() -> None:
    """The v2 schema, and the mirror tables that change capture fills in production."""
    from tracer.services.clickhouse.schema import (
        _to_single_node_engine,
        get_all_schema_ddl,
    )
    from tracer.services.clickhouse.v2 import apply_schema, get_v2_config

    config = get_v2_config()
    if not str(config["database"]).startswith("test_"):
        raise RuntimeError(f"{config['database']} is not the name of a test database.")
    root = Path(apply_schema.__file__).parent
    os.environ.setdefault("CH_PASSWORD", config["password"] or "")
    code = apply_schema.main(
        [
            "--schema-dir",
            str(root / "schema"),
            "--ch-host",
            str(config["host"]),
            "--ch-http-port",
            str(config["http_port"]),
            "--ch-user",
            str(config["user"]),
            "--ch-database",
            str(config["database"]),
        ]
    )
    if code not in (0, 2):
        raise RuntimeError(f"The ClickHouse schema could not be applied ({code}).")
    client = store.clickhouse()
    try:
        for _, statement in get_all_schema_ddl():
            client.command(_to_single_node_engine(statement))
        for view in ("spans_mv", "span_metrics_hourly_mv"):
            # They feed `spans` from a chain that production has dropped.
            client.command(f"DROP VIEW IF EXISTS {view}")
    finally:
        client.close()


@contextlib.contextmanager
def licensed() -> Iterator[None]:
    """A self-hosted install with a valid Enterprise license, so that the tools of the
    Error Feed are there. The product's own checks run against it."""
    from tfc.capabilities import service
    from tfc.licensing.types import (
        DeploymentFlavor,
        DeploymentLocation,
        LicenseSnapshot,
        LicenseState,
    )

    names = (
        "_configured",
        "_deployment_flavor",
        "_deployment_location",
        "_license_resolver",
    )
    before = {name: getattr(service, name) for name in names}
    snapshot = LicenseSnapshot(state=LicenseState.ACTIVE, features=FEATURES)
    service.configure(
        flavor=DeploymentFlavor.SELF_HOSTED_EE,
        location=DeploymentLocation.SELF_HOSTED,
        license_resolver=SimpleNamespace(get_snapshot=lambda: snapshot),
    )
    try:
        yield
    finally:
        for name, value in before.items():
            setattr(service, name, value)


class Worlds:
    """The worlds of one run. One case at a time: what changed is what it changed."""

    def __init__(self) -> None:
        self._worlds: dict[tuple[int, date], World] = {}
        self._traffic: dict[str, Any] | None = None  # ClickHouse as it has to be
        if changes.now():
            # A run was stopped in the middle of a case.
            changes.undo(0)
        changes.forget()

    def get(self, seed: int, anchor: date) -> World:
        key = (seed, anchor)
        if key not in self._worlds:
            world = build_world(seed, anchor)
            store.erase(seed)
            store.write(world)
            changes.forget()
            self._worlds[key] = world
            self._traffic = None
        return self._worlds[key]

    def clear(self) -> None:
        """Take all worlds out again."""
        changes.undo(0)
        while self._worlds:
            store.erase(self._worlds.popitem()[1].seed)
        changes.forget()

    def put_back(self) -> list[changes.Change]:
        from django.core.cache import cache

        taken_back = changes.undo(0)
        cache.clear()
        return taken_back

    def watch(self) -> None:
        """Before a case: ClickHouse as it is now is right."""
        if self._traffic is None:
            self._traffic = store.fingerprint()

    def touched(self) -> list[str]:
        """After a case: the tables of ClickHouse that it changed. They are written
        again, so that the next case finds its world."""
        now = store.fingerprint()
        before = self._traffic or now
        tables = sorted(
            name for name in {*now, *before} if now.get(name) != before.get(name)
        )
        if tables:
            store.rewrite(list(self._worlds.values()))
            self._traffic = store.fingerprint()
        return tables
