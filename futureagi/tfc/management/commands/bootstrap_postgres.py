"""One-shot Postgres bootstrap for SERVICE_TYPE=bootstrap in entrypoint.sh.

Consolidates wait-for-Postgres, createcachetable, migrate, seed_system_evals,
seed_system_personas, seed_ready_environments, seed_rl_catalog, optional deployment
checks, and optional Temporal schedule registration into a single Django process so
distributed stacks do not pay 6-8 separate Python/Django cold starts.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Mapping

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import connections

from tfc.management.commands.bootstrap_install import (
    BootstrapError,
    authorization_hint,
    call,
    mutations_authorized,
    wait_tcp,
    with_retries,
)
from tfc.management.commands.migrate import preferred_migration_database


def postgres_endpoints(
    env: Mapping[str, str] | None = None,
) -> list[tuple[str, str, int]]:
    """Every Postgres (name, host, port) the bootstrap needs, deduplicated."""
    resolved_env: Mapping[str, str] = os.environ if env is None else env
    found: list[tuple[str, str, int]] = []

    def add(host: str | None, port: int) -> None:
        if host and not any(h == host and p == port for _, h, p in found):
            found.append(("Postgres", host, port))

    database = settings.DATABASES["default"]
    add(str(database.get("HOST") or ""), int(database.get("PORT") or 5432))
    add(resolved_env.get("PG_HOST"), int(resolved_env.get("PG_PORT") or 5432))
    direct_host = (resolved_env.get("PG_DIRECT_HOST") or "").strip()
    if direct_host:
        add(direct_host, int(resolved_env.get("PG_DIRECT_PORT") or 5432))
        direct_db = settings.DATABASES.get("default_direct")
        if direct_db:
            add(str(direct_db.get("HOST") or ""), int(direct_db.get("PORT") or 5432))
    return found


def wait_for_postgres(
    timeout: float,
    log: Callable[[str], None],
    *,
    env: Mapping[str, str] | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Wait for Postgres TCP reachability and a usable default Django connection."""
    deadline = clock() + timeout
    for name, host, port in postgres_endpoints(env):
        wait_tcp(
            name,
            host,
            port,
            max(0.0, deadline - clock()),
            log,
            clock=clock,
            sleep=sleep,
        )
    migration_alias = preferred_migration_database()
    required_aliases = ["default"]
    if migration_alias != "default" and migration_alias in connections:
        required_aliases.append(migration_alias)
    announced: float | None = None
    while True:
        try:
            for alias in required_aliases:
                connections[alias].ensure_connection()
            return
        except Exception as exc:  # noqa: BLE001 - retry until deadline, never leak DSN
            error_type = type(exc).__name__
            now = clock()
            if now >= deadline:
                raise BootstrapError(
                    f"Postgres default connection is not ready after {timeout:.0f}s "
                    f"({error_type}). Check PG_HOST, PG_PORT, PG_DB and credentials."
                ) from None
            if announced is None or now - announced >= 30:
                log(f"waiting for Postgres default connection ({error_type})")
                announced = now
            sleep(2)


def seed_ready_environments(log: Callable[[str], None]) -> None:
    """Register and verify-lock pinned ready environments (advisory, as in entrypoint.sh)."""
    try:
        call("seed_ready_environments", log, lock=True)
    except BootstrapError:
        raise
    except Exception as exc:  # noqa: BLE001 - advisory step, matches entrypoint.sh
        log(f"ready environments skipped ({type(exc).__name__}: {exc})")


def seed_rl_catalog(log: Callable[[str], None]) -> None:
    """Seed pinned RL catalog metadata and stage hosted bundles (advisory, matches ready envs)."""
    try:
        call("seed_rl_catalog", log, download_bundles=True)
    except BootstrapError:
        raise
    except Exception as exc:  # noqa: BLE001 - advisory step, matches seed_ready_environments
        log(f"rl catalog skipped: {type(exc).__name__}: {exc}")


def sync_billing_config_if_installed(log: Callable[[str], None]) -> None:
    """Sync billing.yaml plan entitlements on deploy when ee.usage is present."""
    from django.apps import apps

    if not apps.is_installed("ee.usage"):
        return
    call("sync_billing_config", log)


def migrate_and_seed_postgres(log: Callable[[str], None]) -> None:
    """Run cache table, migrations, billing sync, and built-in seeds in entrypoint.sh order."""
    try:
        call("createcachetable", log, database="default")
    except BootstrapError:
        raise
    except Exception as exc:  # noqa: BLE001 - non-fatal, as in entrypoint.sh
        log(f"createcachetable failed (continuing): {exc}")
    migrate_options: dict[str, object] = {"interactive": False, "verbosity": 1}
    migration_db = preferred_migration_database()
    if migration_db != "default":
        migrate_options["database"] = migration_db
    call("migrate", log, **migrate_options)
    sync_billing_config_if_installed(log)
    call("migrate_simulate_credit_caps", log)
    call("seed_system_evals", log)
    call("seed_system_personas", log)
    seed_ready_environments(log)
    seed_rl_catalog(log)


def validate_deploy(log: Callable[[str], None]) -> None:
    """Run Django's deployment checks, falling back to plain check on warning."""
    try:
        call("check", log, deploy=True)
    except Exception as exc:  # noqa: BLE001 - matches entrypoint.sh validate_django
        log(f"Django deployment checks failed (continuing): {type(exc).__name__}")
        call("check", log)


class Command(BaseCommand):
    help = (
        "Run Postgres readiness, cache table, migrations, Postgres seeds, and "
        "optional deployment/Temporal-schedule steps in one process."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--wait-timeout",
            type=int,
            default=int(os.environ.get("DB_WAIT_TIMEOUT") or 60),
            help="Seconds to wait for Postgres readiness (default 60).",
        )
        parser.add_argument(
            "--temporal-attempts",
            type=int,
            default=12,
            help="Attempts for Temporal schedule registration, 5 s apart (default 12).",
        )
        parser.add_argument(
            "--with-temporal-schedules",
            action="store_true",
            help="Also register Temporal schedules in the same process.",
        )
        parser.add_argument(
            "--validate-deploy",
            action="store_true",
            help="Also run Django deployment checks in the same process.",
        )

    def log(self, message: str) -> None:
        self.stdout.write(f"[bootstrap] {message}")
        self.stdout.flush()

    def handle(self, *args, **options):
        started = time.monotonic()
        os.environ.setdefault("FI_SKIP_TRAJECTDB_MIGRATION", "1")
        if not mutations_authorized("bootstrap_postgres"):
            raise BootstrapError(
                f"database changes are not authorized in this process. {authorization_hint()}"
            )
        wait_for_postgres(options["wait_timeout"], self.log)
        migrate_and_seed_postgres(self.log)
        if options["validate_deploy"]:
            validate_deploy(self.log)
        if options["with_temporal_schedules"]:
            attempts = max(1, options["temporal_attempts"])
            with_retries(
                "Temporal schedules",
                lambda: call("register_temporal_schedules", self.log),
                self.log,
                attempts=attempts,
            )
        self.log(f"ready in {time.monotonic() - started:.0f}s")
