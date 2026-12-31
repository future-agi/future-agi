"""Install or upgrade everything the application keeps in its datastores.

``python manage.py bootstrap_install`` is the bootstrap Job of the Helm chart
(deploy/helm/futureagi: a pre-install/pre-upgrade hook, or post-install when
the chart bundles its own datastores). The Standalone install's
deploy/standalone/bin/bootstrap.py imports these steps and runs them in the
same order, so every install path prepares the datastores the same way:

  1. wait until Postgres, TrajectDB, Redis and Temporal accept connections
  2. createcachetable (a failure other than an authorization refusal is
     logged, not fatal, as in entrypoint.sh)
  3. migrate, then seed_system_evals, then seed_system_personas, then seed_ready_environments (the ready
     environments simulate/ready_environments.json pins, downloaded and
     registered once each; a failure is logged, not fatal)
  4. the TrajectDB schema (tracer/services/trajectdb/schema), which holds the
     Metrics tables and the observed-attribute index as well
  5. the eval-task search attributes on the Temporal namespace
  6. change data capture: the tables, dictionaries and views that
     ``trajectdb pg-mirror`` fills (tracer/services/trajectdb/cdc_bootstrap.py).
     The mirror is a process of its own and usually starts after this, so what
     it still waits for is logged, not fatal. The capture triggers and drain
     schedules of earlier releases are removed.
  7. register_temporal_schedules
  8. the first admin from FAGI_ADMIN_EMAIL, FAGI_ADMIN_NAME and
     FAGI_ADMIN_PASSWORD, when set (the chart's bootstrap.admin). The
     Standalone bootstrap leaves this one to ./bin/install's create_user.

Every step is idempotent, so the Job runs on every install and upgrade. A
failure exits non-zero with the reason, and Kubernetes retries the Job.

Database changes need the same explicit authorization as every other
bootstrap path: NO_STARTUP_DB_MUTATIONS=false, and with a hosted ENV_TYPE
(prod, production, staging) also SERVICE_TYPE=bootstrap and
STARTUP_DB_MUTATION_MODE=operator. The chart sets them on the Job only; the
API and worker pods keep NO_STARTUP_DB_MUTATIONS=true.

Unlike bootstrap.py there is no local state (no /data volume), so migrate and
the seeds run every time; with nothing to apply they finish in seconds.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from urllib.parse import urlsplit

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

# Drain schedules of the in-app capture that pg-mirror replaced. Registration
# only adds and updates, so an upgraded install keeps them until they are deleted.
RETIRED_SCHEDULES = ("outbox-cdc-drain", "outbox-cdc-reconcile")
HOSTED_ENV_TYPES = ("prod", "production", "staging")
ALLOW_UNKNOWN_MIGRATIONS = "FI_ALLOW_UNKNOWN_MIGRATIONS"
TRUE_ENV_VALUES = frozenset({"1", "true", "yes"})
# Historical migration renames whose old name may still exist in django_migrations.
KNOWN_RENAMES: dict[tuple[str, str], tuple[str, str]] = {
    ("model_hub", "0113_backfill_eval_version_is_default"): (
        "model_hub",
        "0114_backfill_eval_version_is_default",
    ),
}
# Historical migrations shipped in v1.67.0/v1.68.0 whose files are not yet on
# dev; allowlist them so upgrades from v1.67.0/v1.68.0 succeed cleanly.
KNOWN_HISTORICAL_MIGRATIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("accounts", "0039_launch_waitlist"),
        ("accounts", "0044_merge_0039_launch_waitlist_and_0043"),
    }
)


class BootstrapError(CommandError):
    """A failure whose message already says what to do; no traceback needed."""


def endpoint(value: str, default_port: int) -> tuple[str, int]:
    """``host:port``, ``[IPv6]:port`` or a bare host as a (host, port) pair.

    A port that is not a number fails at once rather than after the wait."""
    host, colon, port = value.rpartition(":")
    if not colon or (value.startswith("[") and value.endswith("]")):
        return value.strip("[]"), default_port
    if host and port.isdigit():
        return host.strip("[]"), int(port)
    raise BootstrapError(f"{value!r} is not host:port: the port must be a number")


def url_endpoint(url: str, default_port: int) -> tuple[str, int] | None:
    """(host, port) of a redis:// or http:// URL; None without a host."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if not parts.hostname:
        return None
    return parts.hostname, port or default_port


def trajectdb_endpoint() -> tuple[str, int]:
    url = settings.TRAJECTDB["TRAJECTDB_URL"]
    found = url_endpoint(url, 443 if url.startswith("https://") else 80)
    if found is None:
        raise BootstrapError("TRAJECTDB_URL must be an http:// or https:// URL")
    return found


def datastore_endpoints(env=None) -> list[tuple[str, str, int]]:
    """Every (name, host, port) the bootstrap needs, deduplicated.

    Postgres is checked where Django connects (PGBOUNCER_HOST/PORT) and at its
    own address (PG_HOST/PG_PORT), which the mirror uses; they are the same
    unless a pooler sits in front.
    """
    env = os.environ if env is None else env
    found: list[tuple[str, str, int]] = []

    def add(name: str, host: str | None, port: int) -> None:
        if host and not any(h == host and p == port for _, h, p in found):
            found.append((name, host, port))

    database = settings.DATABASES["default"]
    add("Postgres", str(database.get("HOST") or ""), int(database.get("PORT") or 5432))
    add("Postgres", env.get("PG_HOST"), int(env.get("PG_PORT") or 5432))
    add("TrajectDB", *trajectdb_endpoint())
    redis = url_endpoint(getattr(settings, "REDIS_URL", "") or "", 6379)
    if redis is None:
        redis = (env.get("REDIS_HOST", "redis"), int(env.get("REDIS_PORT") or 6379))
    add("Redis", *redis)
    add("Temporal", *endpoint(env.get("TEMPORAL_HOST", "localhost:7233"), 7233))
    return found


def wait_tcp(
    name: str,
    host: str,
    port: int,
    timeout: float,
    log: Callable[[str], None],
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    deadline = clock() + timeout
    announced = None
    while True:
        try:
            socket.create_connection((host, port), timeout=2).close()
            return
        except OSError:
            now = clock()
            if now >= deadline:
                raise BootstrapError(
                    f"{name} at {host}:{port} is not reachable after {timeout:.0f}s. "
                    "Check its host and port, and any network policy in between."
                ) from None
            if announced is None or now - announced >= 30:
                log(f"waiting for {name} at {host}:{port}")
                announced = now
            sleep(1)


def with_retries(
    what: str,
    action: Callable[[], None],
    log: Callable[[str], None],
    *,
    attempts: int = 12,
    delay: float = 5,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Temporal accepts connections a little before it serves requests.

    A BootstrapError is final: it already says what to do."""
    for attempt in range(1, attempts + 1):
        try:
            action()
            return
        except BootstrapError:
            raise
        except Exception as exc:
            if attempt == attempts:
                raise
            log(
                f"{what} failed ({type(exc).__name__}: {exc}); retrying in {delay:.0f}s"
            )
            sleep(delay)


def mutations_authorized(command: str = "migrate") -> bool:
    from model_hub.apps import explicit_management_mutation_authorized

    return explicit_management_mutation_authorized(["manage.py", command])


def authorization_hint() -> str:
    env_type = os.environ.get("ENV_TYPE", "")
    hint = "Set NO_STARTUP_DB_MUTATIONS=false for the bootstrap"
    if env_type.strip().lower() in HOSTED_ENV_TYPES:
        hint += (
            f"; with ENV_TYPE={env_type} also SERVICE_TYPE=bootstrap and "
            "STARTUP_DB_MUTATION_MODE=operator"
        )
    return hint + (
        ". The Helm chart sets these on its bootstrap job only; the Standalone "
        "bootstrap sets all but STARTUP_DB_MUTATION_MODE (set that on the app "
        "service)."
    )


def disk_migrations() -> set[tuple[str, str]]:
    """Return ``(app_label, migration_name)`` pairs present on disk."""
    from django.apps import apps

    return {
        (config.label, path.stem)
        for config in apps.get_app_configs()
        for path in Path(config.path, "migrations").glob("[0-9]*.py")
    }


def _allow_unknown_migrations(env: Mapping[str, str] | None = None) -> bool:
    resolved = os.environ if env is None else env
    return (
        resolved.get(ALLOW_UNKNOWN_MIGRATIONS) or ""
    ).strip().lower() in TRUE_ENV_VALUES


def _is_allowlisted_migration(
    app: str,
    name: str,
    on_disk: set[tuple[str, str]],
    renames: Mapping[tuple[str, str], tuple[str, str]],
    historical: frozenset[tuple[str, str]] = KNOWN_HISTORICAL_MIGRATIONS,
) -> bool:
    if (app, name) in on_disk or (app, name) in historical:
        return True
    renamed_to = renames.get((app, name))
    return renamed_to is not None and renamed_to in on_disk


def unknown_applied_migrations(
    *,
    on_disk: set[tuple[str, str]] | None = None,
    renames: Mapping[tuple[str, str], tuple[str, str]] | None = None,
) -> list[tuple[str, str]]:
    """Return sorted ``(app, name)`` rows in django_migrations unknown on disk."""
    from django.db import connection

    if "django_migrations" not in connection.introspection.table_names():
        return []
    with connection.cursor() as cursor:
        cursor.execute("SELECT app, name FROM django_migrations")
        applied = sorted({(str(app), str(name)) for app, name in cursor.fetchall()})
    disk = disk_migrations() if on_disk is None else on_disk
    active_renames = KNOWN_RENAMES if renames is None else renames
    return [
        (app, name)
        for app, name in applied
        if not _is_allowlisted_migration(app, name, disk, active_renames)
    ]


def ensure_known_migrations(
    log: Callable[[str], None],
    *,
    env: Mapping[str, str] | None = None,
    renames: Mapping[tuple[str, str], tuple[str, str]] | None = None,
) -> list[tuple[str, str]]:
    """Refuse migrate when django_migrations records migrations absent on disk."""
    unknown = unknown_applied_migrations(renames=renames)
    if not unknown:
        return []
    formatted = ", ".join(f"{app}/{name}" for app, name in unknown)
    if _allow_unknown_migrations(env):
        log(
            f"WARNING: {ALLOW_UNKNOWN_MIGRATIONS} is enabled; allowing unknown "
            f"applied migrations before migrate: {formatted}"
        )
        return unknown
    raise BootstrapError(
        "Refusing to run migrate because django_migrations contains applied "
        f"migration(s) unknown on disk: {formatted}. This usually means an "
        "older image is running against a newer database schema. Deploy an "
        "image that includes those migrations, or set "
        f"{ALLOW_UNKNOWN_MIGRATIONS}=true only after verifying compatibility."
    )


def call(command: str, log: Callable[[str], None], **options) -> None:
    """call_command under the same authorization as ``manage.py <command>``."""
    from django.apps import apps
    from django.core.management import call_command
    from django.db.models.signals import post_migrate

    from model_hub.apps import (
        OPERATOR_STARTUP_MUTATION_COMMANDS,
        _seed_prompt_labels_after_migrate,
    )

    if command in OPERATOR_STARTUP_MUTATION_COMMANDS and not mutations_authorized(
        command
    ):
        raise BootstrapError(
            f"{command} is not authorized here. {authorization_hint()}"
        )
    if command == "migrate":
        ensure_known_migrations(log)
        # ModelHubConfig.ready() connects this only when argv is `migrate`.
        post_migrate.connect(
            _seed_prompt_labels_after_migrate,
            sender=apps.get_app_config("model_hub"),
            dispatch_uid="model_hub_seed_default_prompt_labels",
        )
    started = time.monotonic()
    log(f"{command} ...")
    call_command(command, **options)
    log(f"{command} done in {time.monotonic() - started:.1f}s")


def migrate_and_seed(log: Callable[[str], None]) -> list[str]:
    """Migrate and seed. Returns the advisory steps that failed and promise a
    retry on the next run (logged and skipped here); a caller that skips this
    on later boots must run it again while that list is not empty, or those
    steps are never retried. createcachetable is not one: like entrypoint.sh,
    its failure is only logged."""
    # Migration tracer.0078 applies the whole TrajectDB schema on its own. Here
    # that is trajectdb_schema's and change_data_capture's work: the mirror's
    # tables have to exist before the views that share their names.
    os.environ.setdefault("FI_SKIP_TRAJECTDB_MIGRATION", "1")
    failed: list[str] = []
    try:
        call("createcachetable", log, database="default")
    except BootstrapError:
        raise
    except Exception as exc:  # non-fatal, as in entrypoint.sh
        log(f"createcachetable failed (continuing): {exc}")
    call("migrate", log, interactive=False, verbosity=1)
    call("seed_system_evals", log)
    call("seed_system_personas", log)
    if not ready_environments(log):
        failed.append("seed_ready_environments")
    return failed


def ready_environments(log: Callable[[str], None]) -> bool:
    """The ready environments simulate/ready_environments.json pins, each downloaded and
    registered once. Advisory: an environment that cannot be fetched or registered (no egress
    to GitHub, storage refused) is logged and left off the shelf; the next run tries again,
    and the rest of the install still starts. Returns False when it failed."""
    try:
        call("seed_ready_environments", log)
    except BootstrapError:
        raise
    except Exception as exc:  # noqa: BLE001 - advisory step, logged and retried next run
        log(f"seed_ready_environments failed (continuing): {exc}")
        return False
    return True


def _schema_client(timeout: float):
    """The schema applier's connection, with a key that may run DDL."""
    from tfc.utils.trajectdb_auth import credential_from
    from tracer.services.trajectdb.apply_schema import TrajectDBHTTP

    config = settings.TRAJECTDB
    credential = credential_from(
        config["TRAJECTDB_ADMIN_API_KEY"], config["TRAJECTDB_ADMIN_API_KEY_FILE"]
    ) or credential_from(config["TRAJECTDB_API_KEY"], config["TRAJECTDB_API_KEY_FILE"])
    return TrajectDBHTTP(
        config["TRAJECTDB_URL"],
        api_key=credential() if credential else "",
        timeout=timeout,
    )


def wait_trajectdb(
    timeout: float,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Wait until TrajectDB runs a query. Its port accepts connections earlier."""
    from tracer.services.trajectdb.client import get_trajectdb_client
    from tracer.services.trajectdb.errors import (
        TrajectDbError,
        TrajectDbPermissionError,
    )

    deadline = clock() + timeout
    while True:
        try:
            get_trajectdb_client("admin").select_one()
            return
        except TrajectDbPermissionError as exc:
            raise BootstrapError(
                f"{exc}. Check TRAJECTDB_ADMIN_API_KEY or TRAJECTDB_API_KEY."
            ) from None
        except TrajectDbError as exc:
            if clock() >= deadline:
                raise BootstrapError(
                    f"TrajectDB is not serving after {timeout:.0f}s ({exc})"
                ) from None
        sleep(1)


def trajectdb_schema(log: Callable[[str], None], timeout: int) -> None:
    """Every schema file except the mirror's, which change_data_capture applies.

    Each file has a receipt, so a rerun applies only what is missing. A file
    that changed after it was applied is refused."""
    from tracer.services.trajectdb.apply_schema import SchemaApplier, TrajectDBError
    from tracer.services.trajectdb.cdc_bootstrap import CDC_SCHEMA_FILE

    log("TrajectDB schema ...")
    started = time.monotonic()
    wait_trajectdb(timeout)
    applier = SchemaApplier(_schema_client(timeout))
    names = [f.path.name for f in applier.files() if f.path.name != CDC_SCHEMA_FILE]
    try:
        applied = applier.apply(selected=names)
    except TrajectDBError as exc:
        raise BootstrapError(f"TrajectDB schema install failed: {exc}") from None
    fresh = [str(item["file"]) for item in applied if item["status"] == "applied"]
    log(
        f"TrajectDB schema done in {time.monotonic() - started:.1f}s "
        f"(applied: {', '.join(fresh) or 'nothing new'})"
    )
    metrics_schema(log)


# deploy/standalone/bin/bootstrap.py calls the schema steps by these names. The
# one schema covers all three; they go when that script calls trajectdb_schema.
clickhouse_native_schema = trajectdb_schema


def metrics_schema(log: Callable[[str], None]) -> None:
    """The columns Metrics stores beside those of its schema file, while
    METRICS_ENABLED is on. With Metrics off this does nothing, and turning it on
    later adds them on the next bootstrap. trajectdb_schema ends with it, so every
    install path has it.

    Advisory: a failure leaves only Metrics unavailable (its API answers
    metric_schema_not_installed); the rest of the install still starts."""
    # A plain import: `from package import module` turns a missing module
    # into an ImportError ("cannot import name") without its name.
    import tracer.services.derived_metrics.schema_install as schema_install
    from tracer.services.derived_metrics.feature_flag import metrics_enabled

    if not metrics_enabled():
        return
    log("Metrics schema ...")
    started = time.monotonic()
    schema_install.main(["--apply", "--advisory"])
    log(f"Metrics schema done in {time.monotonic() - started:.1f}s")


def property_catalog(log: Callable[[str], None]) -> None:
    """Part of trajectdb_schema."""


def register_search_attributes(log: Callable[[str], None]) -> None:
    from tfc.temporal import TEMPORAL_NAMESPACE
    from tfc.temporal.common.client import get_client
    from tfc.temporal.eval_tasks.registration import (
        register_search_attributes as register,
    )

    async def run() -> bool:
        return await register(await get_client(), TEMPORAL_NAMESPACE)

    if asyncio.run(run()):
        log("registered the eval-task search attributes")
    else:
        log("eval-task search attributes already registered")


def change_data_capture(
    log: Callable[[str], None], *, attempts: int, delay: float
) -> None:
    """Prepare Postgres and TrajectDB for ``trajectdb pg-mirror``.

    What the mirror still waits for is logged: on a first install it starts
    after this. A setting it cannot get past fails the install where a mirror
    is configured, before the new release takes over."""
    from django.db import connection, transaction

    from tracer.services.trajectdb.apply_schema import TrajectDBError
    from tracer.services.trajectdb.cdc_bootstrap import (
        bootstrap_cdc,
        retire_outbox_capture,
    )
    from tracer.services.trajectdb.client import get_trajectdb_client
    from tracer.services.trajectdb.consistency import configured_status_url
    from tracer.services.trajectdb.errors import TrajectDbError
    from tracer.services.trajectdb.health import PgMirrorHealthClient

    def prepare() -> None:
        try:
            # The drain goes first: it fails once its tables are gone.
            if schedules := remove_retired_schedules():
                log(f"removed retired schedules: {', '.join(schedules)}")
            with connection.cursor() as cursor:
                if triggers := retire_outbox_capture(cursor, transaction.atomic):
                    log(f"removed retired capture triggers: {', '.join(triggers)}")
                result = bootstrap_cdc(
                    client=get_trajectdb_client("admin"),
                    schema=_schema_client(
                        settings.TRAJECTDB["TRAJECTDB_TIMEOUT_SECONDS"]
                    ),
                    cursor=cursor,
                    mirror=PgMirrorHealthClient(configured_status_url()),
                )
        except (TrajectDBError, TrajectDbError):
            raise  # these name the file or the status, never a credential
        except Exception as exc:
            # Driver messages can carry credentials or row data.
            raise RuntimeError(f"{type(exc).__name__} from the CDC bootstrap") from None
        log(f"change data capture: {json.dumps(result.as_dict())}")
        if result.blocked and configured_status_url():
            raise BootstrapError(
                f"trajectdb pg-mirror cannot run: {'; '.join(result.blocked)}"
            )

    log("change data capture ...")
    with_retries("change data capture", prepare, log, attempts=attempts, delay=delay)


def remove_retired_schedules() -> list[str]:
    """Delete RETIRED_SCHEDULES from Temporal and return those that were there."""
    from tfc.temporal.common.client import get_client
    from tfc.temporal.schedules.manager import a_delete_schedule, a_list_schedules

    async def run() -> list[str]:
        client = await get_client()
        present = set(await a_list_schedules(client)) & set(RETIRED_SCHEDULES)
        return [
            name for name in sorted(present) if await a_delete_schedule(client, name)
        ]

    return asyncio.run(run())


def first_admin(log: Callable[[str], None], env=None) -> None:
    """The first admin from FAGI_ADMIN_EMAIL, FAGI_ADMIN_NAME and
    FAGI_ADMIN_PASSWORD (the Helm chart's bootstrap.admin Secret; the same
    names ./bin/install reads). Created once; an existing account with that
    email is never changed, password included. Nothing to do without them."""
    env = os.environ if env is None else env
    email = (env.get("FAGI_ADMIN_EMAIL") or "").strip()
    if not email:
        return
    from django.contrib.auth import get_user_model

    if get_user_model().objects.filter(email__iexact=email).exists():
        log(f"first admin {email} already exists: left unchanged")
        return
    from django.core.exceptions import ValidationError

    from accounts.utils import create_owner_account

    try:
        create_owner_account(
            email,
            (env.get("FAGI_ADMIN_NAME") or "").strip(),
            env.get("FAGI_ADMIN_PASSWORD") or "",
            telemetry_source="helm",
        )
    except ValidationError as exc:
        raise BootstrapError(
            f"the first admin {email}: {' '.join(exc.messages)} Check "
            "FAGI_ADMIN_EMAIL, FAGI_ADMIN_NAME and FAGI_ADMIN_PASSWORD (Helm: "
            "bootstrap.admin.existingSecret)."
        ) from None
    log(f"first admin {email} created")


def summary(env=None) -> list[str]:
    """What this run is about to prepare. Never a secret's value."""
    env = os.environ if env is None else env
    database = settings.DATABASES["default"]
    trajectdb_host, trajectdb_port = trajectdb_endpoint()
    lines = [
        f"Future AGI {env.get('FUTURE_AGI_VERSION') or 'unknown version'} "
        f"(ENV_TYPE={env.get('ENV_TYPE', 'local')})",
        f"Postgres   {database.get('HOST')}:{database.get('PORT')}/{database.get('NAME')}"
        f" as {database.get('USER')}",
        f"TrajectDB  {trajectdb_host}:{trajectdb_port}"
        f"/{settings.TRAJECTDB['TRAJECTDB_DATABASE']}",
        f"Temporal   {env.get('TEMPORAL_HOST', 'localhost:7233')} namespace "
        f"{env.get('TEMPORAL_NAMESPACE', 'default')}",
    ]
    redis = url_endpoint(getattr(settings, "REDIS_URL", "") or "", 6379)
    if redis:
        lines.append(f"Redis      {redis[0]}:{redis[1]}")
    return lines


class Command(BaseCommand):
    help = (
        "Install or upgrade the database schema, seeds, TrajectDB schema, "
        "change data capture and Temporal schedules (idempotent)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--wait-timeout",
            type=int,
            default=int(os.environ.get("FI_BOOTSTRAP_WAIT_SECONDS") or 600),
            help="Seconds to wait for each datastore to accept connections (default 600).",
        )
        parser.add_argument(
            "--schema-timeout",
            type=int,
            default=600,
            help=(
                "Seconds TrajectDB may take to serve, and to run one schema "
                "statement (default 600)."
            ),
        )
        parser.add_argument(
            "--temporal-attempts",
            type=int,
            default=12,
            help="Attempts for each Temporal step, 5 s apart (default 12).",
        )

    def log(self, message: str) -> None:
        self.stdout.write(f"[bootstrap] {message}")
        self.stdout.flush()

    def handle(self, *args, **options):
        started = time.monotonic()
        if not mutations_authorized():
            raise BootstrapError(
                f"database changes are not authorized in this process. {authorization_hint()}"
            )
        for line in summary():
            self.log(line)

        for name, host, port in datastore_endpoints():
            wait_tcp(name, host, port, options["wait_timeout"], self.log)

        attempts = max(1, options["temporal_attempts"])
        migrate_and_seed(self.log)
        trajectdb_schema(self.log, options["schema_timeout"])
        with_retries(
            "Temporal search attributes",
            lambda: register_search_attributes(self.log),
            self.log,
            attempts=attempts,
        )
        change_data_capture(self.log, attempts=attempts, delay=5)
        with_retries(
            "Temporal schedules",
            lambda: call("register_temporal_schedules", self.log),
            self.log,
            attempts=attempts,
        )
        first_admin(self.log)
        self.log(f"ready in {time.monotonic() - started:.0f}s")
