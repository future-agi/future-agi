"""The derived-metrics engine against a real TrajectDB and a real PostgreSQL.

Starts a throwaway ``trajectdb serve`` with an API key file, so the application
credential does the work and only ``admin`` runs DDL and OPTIMIZE, and a
throwaway PostgreSQL that holds just the tables Metrics uses. The binaries are
``TRAJECTDB_TEST_BINARY``, ``trajectdb`` on ``PATH`` or ``bin/trajectdb`` beside
the repository, and ``initdb``/``pg_ctl``; without them the tests are skipped.

    .venv/bin/python -m pytest -c /dev/null --rootdir . --noconftest \
        -p no:cacheprovider \
        tracer/services/derived_metrics/tests/test_derived_metrics_trajectdb_live.py

Every expected number is computed here from the seeded spans, not read back.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import socket
import statistics
import subprocess
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

pytestmark = pytest.mark.integration

PACKAGE = Path(__file__).resolve().parents[1]
WORKSPACE_DIR = Path(__file__).resolve().parents[6]
FOLDER = Path("/tmp/tdb-ch08-test")  # noqa: S108
PORT = 14428
KEYS = {"app": "test-app-key-" + "a" * 32, "admin": "test-admin-key-" + "b" * 32}
QUARTER = timedelta(minutes=15)
# Organization id -> retention days, read by the policy provider below.
RETENTION: dict[str, int] = {}


def retention_days(organization_id) -> int:
    """``METRICS_RETENTION_DAYS_PROVIDER`` of these tests; 0 keeps everything."""
    return RETENTION.get(str(organization_id), 0)


# -- servers -----------------------------------------------------------------


def _trajectdb_binary() -> str | None:
    beside = WORKSPACE_DIR / "bin" / "trajectdb"
    return (
        os.environ.get("TRAJECTDB_TEST_BINARY")
        or shutil.which("trajectdb")
        or (str(beside) if beside.is_file() else None)
    )


def _postgres_bin() -> Path | None:
    for folder in (
        os.environ.get("PG_TEST_BINDIR"),
        os.path.dirname(shutil.which("initdb") or ""),
        "/opt/homebrew/bin",
        *sorted(map(str, Path("/usr/lib/postgresql").glob("*/bin")), reverse=True),
    ):
        if folder and (Path(folder) / "initdb").is_file():
            return Path(folder)
    return None


def _port(preferred: int = 0) -> int:
    for wanted in (preferred, 0):
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", wanted))
            except OSError:
                continue
            return probe.getsockname()[1]
    raise RuntimeError("no free port")


@pytest.fixture(scope="module")
def folder() -> Iterator[Path]:
    # One folder per process, so two runs side by side cannot remove each other's.
    own = FOLDER / f"run-{os.getpid()}"
    own.mkdir(parents=True)
    yield own
    shutil.rmtree(own, ignore_errors=True)
    with contextlib.suppress(OSError):
        FOLDER.rmdir()


@pytest.fixture(scope="module")
def trajectdb(folder: Path) -> Iterator[str]:
    binary = _trajectdb_binary()
    if binary is None:
        pytest.skip("no trajectdb binary: set TRAJECTDB_TEST_BINARY")
    keys = folder / "keys"
    keys.write_text("".join(f"{role}:{key}\n" for role, key in KEYS.items()))
    keys.chmod(0o600)
    port = _port(PORT)
    log = (folder / "server.log").open("wb")
    process = subprocess.Popen(
        [
            binary,
            "serve",
            "--data",
            str(folder / "data"),
            "--bind",
            f"127.0.0.1:{port}",
            "--health-bind",
            "127.0.0.1:0",
            "--api-keys-file",
            str(keys),
            # A sixteenth of the default: about 10,000 metric rows a statement,
            # so a test reaches the limit a large project reaches in production.
            "--max-query-memory-mb",
            "16",
        ],
        env={**os.environ, "TRAJECTDB_AUTO_COST_ESTIMATION": "false"},
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    try:
        expires = time.monotonic() + 30
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                if process.poll() is not None or time.monotonic() > expires:
                    text = (folder / "server.log").read_text()[-2000:]
                    pytest.fail(f"trajectdb did not start: {text}")
                time.sleep(0.05)
        yield f"http://127.0.0.1:{port}"
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        log.close()


@pytest.fixture(scope="module")
def postgres(folder: Path) -> Iterator[dict[str, str]]:
    binaries = _postgres_bin()
    if binaries is None:
        pytest.skip("no PostgreSQL server binaries: set PG_TEST_BINDIR")
    data, port = folder / "pg", _port()

    def run(tool, *args):
        subprocess.run(
            [str(binaries / tool), *args], check=True, capture_output=True, timeout=60
        )

    run("initdb", "-D", str(data), "-U", "metrics", "--auth=trust", "-E", "UTF8")
    run(
        "pg_ctl",
        "-D",
        str(data),
        "-w",
        "-l",
        str(folder / "pg.log"),
        "-o",
        f"-p {port} -c listen_addresses=127.0.0.1 -c fsync=off -k {folder}",
        "start",
    )
    try:
        run("createdb", "-h", "127.0.0.1", "-p", str(port), "-U", "metrics", "metrics")
        yield {
            "HOST": "127.0.0.1",
            "PORT": str(port),
            "NAME": "metrics",
            "USER": "metrics",
            "PASSWORD": "",
        }
    finally:
        run("pg_ctl", "-D", str(data), "-m", "immediate", "stop")


def _metric_models() -> list:
    """The models Metrics writes, and every model they reference."""
    from django.apps import apps

    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership
    from tracer.models.custom_eval_config import CustomEvalConfig
    from tracer.models.eval_task import EvalTask
    from tracer.models.observation_span import EvalLogger

    pending = [
        OrganizationMembership,
        WorkspaceMembership,
        CustomEvalConfig,
        EvalTask,
        EvalLogger,
        *(
            model
            for model in apps.get_models()
            if model.__module__
            in {"tracer.models.derived_metric", "tracer.models.sql_query"}
        ),
    ]
    found: list = []
    while pending:
        model = pending.pop()._meta.concrete_model
        if model in found or not model._meta.managed:
            continue
        found.append(model)
        pending.extend(model._meta.parents)
        pending.extend(
            field.remote_field.model
            for field in (*model._meta.local_fields, *model._meta.local_many_to_many)
            if field.remote_field and field.remote_field.model
        )
        pending.extend(
            field.remote_field.through
            for field in model._meta.local_many_to_many
            if not field.remote_field.through._meta.auto_created
        )
    return found


@pytest.fixture(scope="module")
def engine(trajectdb: str, postgres: dict[str, str], request) -> Iterator[SimpleNamespace]:
    """Django on the two throwaway servers, with the Metrics schema installed."""
    import django
    from django.apps import apps

    if not apps.ready:
        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.test")
        django.setup()
    from django.conf import settings
    from django.db import connection
    from django.test import override_settings

    from tracer.services.derived_metrics import schema_install
    from tracer.services.trajectdb.client import (
        close_trajectdb_clients,
        get_trajectdb_client,
    )

    blocker = (
        request.getfixturevalue("django_db_blocker")
        if request.config.pluginmanager.hasplugin("django")
        else None
    )
    if blocker is not None:
        blocker.unblock()
    connection.close()
    before = dict(connection.settings_dict)
    connection.settings_dict.update(postgres, TEST={}, CONN_MAX_AGE=0)
    config = {
        **settings.TRAJECTDB,
        "TRAJECTDB_URL": trajectdb,
        "TRAJECTDB_API_KEY": KEYS["app"],
        "TRAJECTDB_READER_API_KEY": "",
        "TRAJECTDB_ADMIN_API_KEY": KEYS["admin"],
    }
    overrides = override_settings(
        TRAJECTDB=config,
        METRICS_ENABLED=1,
        METRICS_MAX_CONCURRENT_PROJECTS=1,
        METRICS_RETENTION_DAYS_PROVIDER=f"{__name__}.retention_days",
        CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    )
    overrides.enable()
    close_trajectdb_clients()
    try:
        with connection.schema_editor() as editor:
            for model in _metric_models():
                editor.create_model(model)
        assert schema_install.main(["--apply"]) == 0
        yield SimpleNamespace(
            app=get_trajectdb_client(), admin=get_trajectdb_client("admin")
        )
    finally:
        close_trajectdb_clients()
        overrides.disable()
        connection.close()
        connection.settings_dict.clear()
        connection.settings_dict.update(before)
        if blocker is not None:
            blocker.restore()


# -- one project under test --------------------------------------------------


class Lab:
    """A new organization and project, its spans and its scheduled passes."""

    def __init__(self, engine):
        from accounts.models import Organization, User
        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.workspace import Workspace
        from tfc.constants.levels import Level
        from tfc.constants.roles import OrganizationRoles
        from tfc.middleware.workspace_context import set_workspace_context
        from tracer.models.project import Project
        from tracer.services.derived_metrics.publication import MetricStore

        def stored(row):
            # Not save(): other apps' signal handlers want tables of their own.
            return type(row)._base_manager.bulk_create([row])[0]

        name = uuid.uuid4().hex[:8]
        self.organization = stored(Organization(name=f"metrics-{name}"))
        set_workspace_context(organization=self.organization)
        self.user = stored(
            User(
                email=f"metrics-{name}@example.com",
                name="Metrics",
                organization=self.organization,
                organization_role=OrganizationRoles.OWNER,
                is_active=True,
            )
        )
        stored(
            OrganizationMembership(
                user=self.user,
                organization=self.organization,
                role=OrganizationRoles.OWNER,
                level=Level.OWNER,
                is_active=True,
            )
        )
        self.workspace = stored(
            Workspace(
                name="Metrics",
                organization=self.organization,
                is_default=True,
                is_active=True,
                created_by=self.user,
            )
        )
        set_workspace_context(
            workspace=self.workspace, organization=self.organization, user=self.user
        )
        self.project = stored(
            Project(
                name=f"metrics-{name}",
                organization=self.organization,
                workspace=self.workspace,
                model_type="GenerativeLLM",
                trace_type="observe",
            )
        )
        self.engine = engine
        self.store = MetricStore()
        # What a pass takes for the current time.
        self.clock = lambda: datetime.now(UTC)

    # .. telemetry

    def span(
        self,
        session: str,
        start: datetime,
        *,
        latency_ms: float = 1000,
        user: str = "",
        arrived: datetime | None = None,
        span_id: str | None = None,
        trace_id: str | None = None,
        attributes: dict | None = None,
        ended: bool = True,
        **values,
    ) -> dict:
        """Store one span; the same ids again replace the earlier state."""
        from tracer.services.trajectdb.writers.adapter import span_row

        end = start + timedelta(milliseconds=latency_ms)
        arrived = arrived or end
        row = span_row(
            {
                "id": span_id or uuid.uuid4().hex[:16],
                "trace_id": trace_id or str(uuid.uuid4()),
                "project_id": str(self.project.id),
                "org_id": str(self.organization.id),
                "name": "turn",
                "observation_type": "llm",
                "model": "gpt",
                "provider": "openai",
                "status": "OK" if ended else "UNSET",
                "start_time": start,
                "end_time": end if ended else None,
                "latency_ms": latency_ms if ended else 0,
                "trace_session_id": session,
                "end_user_id": user,
                "span_attributes": attributes or {},
                "created_at": arrived,
                "updated_at": arrived,
                **values,
            },
            ingested_at_ns=int(arrived.timestamp() * 1_000_000) * 1000,
        )
        self.engine.app.insert_rows("spans", [row])
        return row

    # .. definitions

    def metric(self, kind: str, source: dict, *, level="conversation", **recipe):
        from tracer.services.derived_metrics.service import save_definition

        source = {
            "alias": "value",
            "source": "span",
            "value_type": "number",
            "reducer": "sum",
            "ordering": "sentence",
            **source,
        }
        spec = {"inputs": [source], "value_alias": "value", **recipe.pop("spec", {})}
        return save_definition(
            {
                "name": f"{kind} {uuid.uuid4().hex[:6]}",
                "description": "",
                "kind": kind,
                "level": level,
                "selection_unit": "span" if level == "span" else "session",
                "weighting": "none",
                "inputs": [source],
                "field_spec": spec,
                "filters": [],
                **recipe,
            },
            self.project,
            self.workspace,
            self.user,
        )

    def evaluator(self) -> str:
        """An evaluator of the project; returns its config id."""
        from model_hub.models.evals_metric import EvalTemplate
        from tracer.models.custom_eval_config import CustomEvalConfig

        template = EvalTemplate(name=f"t-{uuid.uuid4().hex[:8]}")
        EvalTemplate._base_manager.bulk_create([template])
        config = CustomEvalConfig(
            name="judge", project=self.project, eval_template=template
        )
        CustomEvalConfig._base_manager.bulk_create([config])
        return str(config.id)

    def score(self, config: str, span: dict, value: float, **values) -> None:
        from tracer.models.observation_span import EvalLogger

        row = EvalLogger(
            custom_eval_config_id=config,
            trace_id=span["trace_id"],
            observation_span_id=span["span_id"],
            target_type="span",
            output_float=value,
            status="completed",
            config_hash="v1",
            **values,
        )
        EvalLogger._base_manager.bulk_create([row])

    # .. passes

    def run_pass(self, now: datetime | None = None) -> str:
        """Reserve this project as the dispatcher does and run its pass."""
        from tracer.models.derived_metric import MetricProjectRefresh
        from tracer.services.derived_metrics import admission

        clock = (lambda: now) if now else self.clock
        MetricProjectRefresh.objects.filter(project=self.project).update(
            refresh_requested_at=clock() - timedelta(seconds=1)
        )
        eligible = admission.eligible_projects
        # Projects of other tests must not take the one writer slot.
        with mock.patch.object(
            admission,
            "eligible_projects",
            lambda now: eligible(now).filter(project=self.project),
        ):
            (reservation,) = admission.reserve_projects(clock=clock)
        assert admission.execute_reservation(reservation.payload(), clock=clock)
        return reservation.purpose

    def settle(self, *, passes: int = 12) -> None:
        """Run passes until only ordinary incremental work is left.

        A new project first sweeps its history, then has one full repair due.
        The lanes take turns, so two incremental passes in a row prove that
        nothing else is due.
        """
        purposes = []
        for _ in range(passes):
            purposes.append(self.run_pass())
            if purposes[-2:] == ["incremental", "incremental"]:
                return
        pytest.fail("the project still has pending work")

    @property
    def state(self):
        from tracer.models.derived_metric import MetricProjectRefresh

        return MetricProjectRefresh.for_project(self.project.id)

    @property
    def head(self):
        return self.state.head_manifest

    # .. stored rows

    def committed(self, table, **options) -> list[dict]:
        from tracer.services.derived_metrics.bounded_reads import read_committed

        return read_committed(
            self.store,
            table,
            self.head,
            org_id=self.organization.id,
            project_id=self.project.id,
            **options,
        )

    def stored(self, table, where: str = "1", **params) -> int:
        """Physical rows of this project, every revision included."""
        return self.store.execute(
            f"SELECT count() FROM {table.name} "
            f"WHERE project_id = %(lab_project)s AND ({where})",
            {"lab_project": str(self.project.id), **params},
        )[0][0]


@pytest.fixture
def lab(engine) -> Lab:
    return Lab(engine)


def yesterday(hour: int = 9) -> datetime:
    day = datetime.now(UTC) - timedelta(days=1)
    return day.replace(hour=hour, minute=0, second=0, microsecond=0)


LATENCY = {"field": "latency_ms"}


def conversations(lab: Lab, start: datetime, latencies: list[list[float]]) -> list[str]:
    """One conversation per inner list, 20 minutes apart, one span per latency."""
    ids = []
    for index, turns in enumerate(latencies):
        session = str(uuid.uuid4())
        ids.append(session)
        for turn, latency in enumerate(turns):
            lab.span(
                session,
                start + index * timedelta(minutes=20) + turn * timedelta(minutes=1),
                latency_ms=latency,
            )
    return ids


def window(start: datetime, hours: float = 3) -> dict[str, datetime]:
    return {"window_start": start, "window_end": start + timedelta(hours=hours)}


def kpi(metric, start: datetime, hours: float = 3) -> dict:
    from tracer.services.derived_metrics.reads import read_kpi

    metric.refresh_from_db()
    return read_kpi(metric, window(start, hours))["current"]


# -- the store ---------------------------------------------------------------


def test_schema_holds_every_column_the_engine_stores(engine):
    from tracer.services.derived_metrics import schema_install
    from tracer.services.derived_metrics.publication import MetricStore
    from tracer.services.derived_metrics.storage import ALL_TABLES

    store = MetricStore()
    for table in ALL_TABLES.values():
        assert set(table.physical_columns) <= store.stored_columns(table), table.name
    assert store.stored_columns("metric_no_such_table") is None
    assert schema_install.missing() == []
    # Safe to run on every start of the product.
    assert schema_install.main(["--apply"]) == 0
    assert schema_install.main(["--check"]) == 0


def test_a_tombstone_is_stored_as_row_deleted_and_stays_readable(engine):
    """``is_deleted = 1`` would hide the row from the reader that needs it."""
    from tracer.services.derived_metrics.publication import MetricStore
    from tracer.services.derived_metrics.storage import ALL_TABLES, UNIT_STATE

    project = str(uuid.uuid4())
    engine.app.insert_rows(
        UNIT_STATE.name,
        [
            {
                "org_id": "o",
                "project_id": project,
                "level": "conversation",
                "unit_id": unit,
                "attempt_id": "a",
                "generation": 1,
                "first_seen": "2026-01-01 00:00:00.000000",
                "due_at": "2026-01-01 00:00:00.000000",
                "row_deleted": deleted,
                "_version": 1,
            }
            for unit, deleted in (("live", 0), ("gone", 1))
        ],
    )
    store = MetricStore()
    sql = (
        f"SELECT unit_id, row_deleted FROM {UNIT_STATE.name} FINAL "
        "WHERE project_id = %(p)s ORDER BY unit_id"
    )
    assert store.execute(sql, {"p": project}) == [("gone", 1), ("live", 0)]
    assert all("is_deleted" not in table.columns for table in ALL_TABLES.values())
    # OPTIMIZE ... FINAL works, and the row outlives it.
    store.optimize(UNIT_STATE)
    assert store.execute(sql, {"p": project}) == [("gone", 1), ("live", 0)]
    # Why retention deletes rows itself instead of asking for CLEANUP.
    with pytest.raises(Exception) as refused:
        engine.admin.command(f"OPTIMIZE TABLE {UNIT_STATE.name} FINAL CLEANUP")
    assert "CLEANUP is supported only for" in refused.value.detail
    assert store.delete(UNIT_STATE, "project_id = %(p)s", {"p": project}) == 2
    assert not store.exists(UNIT_STATE, "project_id = %(p)s", {"p": project})


def test_more_rows_than_the_query_memory_holds_are_read_in_slices(engine):
    from tracer.services.derived_metrics.bounded_reads import committed_pages
    from tracer.services.derived_metrics.publication import MetricStore
    from tracer.services.derived_metrics.storage import SOURCE_DEPENDENCIES
    from tracer.services.trajectdb.errors import TrajectDbRateLimitError

    organization, project, attempt = (str(uuid.uuid4()) for _ in range(3))
    total = 40_000
    keys = [(str(uuid.uuid4()), f"{index:016x}") for index in range(total)]
    engine.app.insert_rows(
        SOURCE_DEPENDENCIES.name,
        [
            SOURCE_DEPENDENCIES.encode(
                {
                    "org_id": organization,
                    "project_id": project,
                    "trace_id": trace,
                    "span_id": span,
                    "raw_session_id": "",
                    "canonical_session_id": "",
                    "raw_user_id": "",
                    "canonical_user_id": "",
                    "unit_start": datetime(2026, 1, 1, tzinfo=UTC),
                    "row_deleted": int(index == 7),
                    "generation": 1,
                    "attempt_id": attempt,
                    "_version": index + 1,
                }
            )
            for index, (trace, span) in enumerate(keys)
        ],
    )
    store = MetricStore()
    mine, params = "project_id = %(p)s", {"p": project}
    # The premise: even asking for one row counts all of them.
    with pytest.raises(TrajectDbRateLimitError):
        store.execute(
            f"SELECT 1 FROM {SOURCE_DEPENDENCIES.name} WHERE {mine} LIMIT 1", params
        )
    manifest = SimpleNamespace(
        project_id=project,
        checkpoint_attempt_id=None,
        allowed_attempts=lambda: [(1, uuid.UUID(attempt))],
    )

    def read(**options):
        return [
            row
            for page in committed_pages(
                store,
                SOURCE_DEPENDENCIES,
                manifest,
                org_id=organization,
                project_id=project,
                columns=("trace_id", "span_id"),
                **options,
            )
            for row in page
        ]

    assert [(row["trace_id"], row["span_id"]) for row in read()] == sorted(keys)
    assert [row["span_id"] for row in read(where="row_deleted = 1")] == [keys[7][1]]
    middle = sorted(keys)[total // 2]
    rest = read(key_after=dict(zip(("trace_id", "span_id"), middle, strict=True)))
    assert len(rest) == total - total // 2 - 1
    assert store.exists(SOURCE_DEPENDENCIES, mine, params)
    assert store.exists(SOURCE_DEPENDENCIES, f"{mine} AND row_deleted = 1", params)
    assert not store.exists(
        SOURCE_DEPENDENCIES, f"{mine} AND unit_start < '2025-01-01 00:00:00.000000'", params
    )
    assert store.delete(SOURCE_DEPENDENCIES, mine, params) == total


# -- calculation -------------------------------------------------------------


def test_backfill_answers_every_kind_of_metric(lab):
    from tracer.services.derived_metrics.storage import BUCKET_TOTALS, FIELD_VALUES

    turns = [[100, 200], [300], [50, 50, 50], [1000], [700, 1]]
    start = yesterday()
    conversations(lab, start, turns)
    totals = [sum(turn) for turn in turns]
    average = lab.metric("average", LATENCY)
    total = lab.metric("total", LATENCY)
    share = lab.metric(
        "share",
        LATENCY,
        spec={"conditions": [{"alias": "value", "operator": "gt", "value": 250}]},
        value_format="percent",
    )
    count = lab.metric(
        "count",
        LATENCY,
        spec={"conditions": [{"alias": "value", "operator": "gt", "value": 250}]},
    )
    median = lab.metric("percentile", LATENCY, spec={"percentile": 0.5})
    ratio = lab.metric("custom", LATENCY, formula="mean(value > 250)")
    spans = lab.metric("average", LATENCY, level="span")
    lab.settle()

    assert kpi(average, start)["value"] == pytest.approx(statistics.mean(totals))
    assert kpi(average, start)["evaluated_count"] == len(turns)
    assert kpi(total, start)["value"] == pytest.approx(sum(totals))
    above = sum(value > 250 for value in totals)
    assert kpi(share, start)["value"] == pytest.approx(above / len(turns))
    assert kpi(share, start)["uncertainty"]["status"] == "ok"
    assert kpi(count, start)["value"] == above
    assert kpi(ratio, start)["value"] == pytest.approx(above / len(turns))
    assert kpi(median, start)["value"] == pytest.approx(statistics.median(totals))
    flat = [value for turn in turns for value in turn]
    assert kpi(spans, start)["value"] == pytest.approx(statistics.mean(flat))
    assert kpi(spans, start)["evaluated_count"] == len(flat)

    fields = lab.committed(FIELD_VALUES, key_in={"field_id": (average.id,)})
    assert sorted(row["value_number"] for row in fields) == sorted(totals)
    buckets = lab.committed(BUCKET_TOTALS, key_in={"metric_id": (average.id,)})
    # A conversation counts in the quarter its first span starts in.
    assert {row["bucket_start"]: row["unit_count"] for row in buckets} == {
        (start + index * timedelta(minutes=20)).replace(
            minute=(start.minute + index * 20) % 60 // 15 * 15
        ): 1
        for index in range(len(turns))
    }


def test_text_and_missing_inputs(lab):
    start = yesterday()
    for index, plan in enumerate(["pro", "free", "pro", None, "team"]):
        lab.span(
            str(uuid.uuid4()),
            start + index * timedelta(minutes=20),
            attributes={} if plan is None else {"plan": plan, "score": index / 4},
        )
    plans = lab.metric(
        "unique_count",
        {
            "field": "attribute_text",
            "attribute_key": "plan",
            "value_type": "text",
            "reducer": "latest",
        },
    )
    score = lab.metric(
        "average",
        {"field": "attribute_number", "attribute_key": "score", "reducer": "mean"},
        group_dims=["attribute:plan"],
    )
    lab.settle()
    assert kpi(plans, start)["value"] == 3
    assert kpi(plans, start)["missing_count"] == 1
    # An absent attribute is missing, not zero.
    assert kpi(score, start)["value"] == pytest.approx(statistics.mean([0, 0.25, 0.5, 1]))
    assert kpi(score, start)["missing_count"] == 1

    from tracer.services.derived_metrics.reads import read_trend

    trend = read_trend(
        score, {**window(start, 2), "points": 2, "group_by": "attribute:plan"}
    )["results"]
    assert {
        (row["group_key"], row["window_start"].hour): row["value"]
        for row in trend
        if row["value"] is not None
    } == {
        ('["value","pro"]', start.hour): pytest.approx(0.25),
        ('["value","free"]', start.hour): pytest.approx(0.25),
        ('["value","team"]', start.hour + 1): pytest.approx(1),
    }


def test_an_attribute_counts_only_with_its_own_type(lab):
    start = yesterday()
    for index, value in enumerate([5, "5", 7.5, True, "text", None]):
        lab.span(
            str(uuid.uuid4()),
            start + index * timedelta(minutes=20),
            attributes={} if value is None else {"mixed": value},
        )
    source = {"attribute_key": "mixed", "reducer": "latest"}
    number = lab.metric("average", {**source, "field": "attribute_number"})
    text = lab.metric(
        "unique_count", {**source, "field": "attribute_text", "value_type": "text"}
    )
    lab.settle()
    answer = kpi(number, start)
    assert (answer["value"], answer["missing_count"]) == (pytest.approx(6.25), 4)
    answer = kpi(text, start)
    assert (answer["value"], answer["missing_count"]) == (2, 4)


def test_trend_units_and_drivers(lab):
    from tracer.services.derived_metrics.reads import read_trend, read_units

    turns = [[100, 200], [300], [50, 50, 50], [1000]]
    start = yesterday()
    ids = conversations(lab, start, turns)
    metric = lab.metric("average", LATENCY)
    lab.settle()
    metric.refresh_from_db()
    trend = read_trend(metric, {**window(start, 2), "points": 2})["results"]
    assert [row["value"] for row in trend] == [
        pytest.approx(statistics.mean([300, 300, 150])),
        pytest.approx(1000),
    ]
    units = read_units(
        metric,
        {**window(start), "context": "sessions", "unit_ids": [ids[1], str(uuid.uuid4())]},
    )["results"]
    assert units[0]["value_number"] == 300 and units[0]["status"] == "value"
    assert units[1]["value_number"] is None

    first = read_units(metric, {**window(start), "limit": 2}, drivers=True)
    rest = read_units(
        metric,
        {**window(start), "limit": 2, "after": first["next_cursor"]},
        drivers=True,
    )
    totals = {unit: sum(turn) for unit, turn in zip(ids, turns, strict=True)}
    mean = statistics.mean(totals.values())
    influence = {
        unit: mean - statistics.mean(v for u, v in totals.items() if u != unit)
        for unit in ids
    }
    # Drivers are the units that pull an average down, strongest first.
    ranked = sorted(
        (unit for unit in ids if influence[unit] < 0),
        key=lambda unit: (influence[unit], unit),
    )
    assert len(ranked) == 3
    found = first["results"] + rest["results"]
    assert [row["unit_id"] for row in found] == ranked
    assert [row["influence"] for row in found] == [
        pytest.approx(influence[unit]) for unit in ranked
    ]


# -- change ------------------------------------------------------------------


def test_an_incremental_pass_replaces_what_changed(lab):
    from tracer.services.derived_metrics.storage import BUCKET_TOTALS, FIELD_VALUES

    start = yesterday()
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    kept = lab.span(first, start, latency_ms=100)
    lab.span(second, start + timedelta(hours=1), latency_ms=500)
    metric = lab.metric("average", LATENCY)
    lab.settle()
    assert kpi(metric, start)["value"] == pytest.approx(300)
    before, stored = lab.head, lab.stored(FIELD_VALUES)

    # A late correction of a stored span, and a new conversation.
    arrived = datetime.now(UTC)
    lab.span(
        first,
        start,
        latency_ms=900,
        span_id=kept["span_id"],
        trace_id=kept["trace_id"],
        arrived=arrived,
    )
    lab.span(str(uuid.uuid4()), start + timedelta(hours=2), arrived=arrived)
    # Not yet settled: both conversations are open, out of every total.
    assert lab.run_pass() == "incremental"
    assert kpi(metric, start)["value"] == pytest.approx(500)
    settled = arrived + timedelta(hours=1)
    assert lab.run_pass(now=settled) == "incremental"
    assert lab.head.generation > before.generation
    assert kpi(metric, start)["value"] == pytest.approx(statistics.mean([900, 500, 1000]))
    # Two revisions each, open and settled; the unchanged unit has none.
    assert lab.stored(FIELD_VALUES) == stored + 4
    assert not lab.stored(
        FIELD_VALUES,
        "unit_id = %(unit)s AND generation > %(before)s",
        unit=second,
        before=before.generation,
    )
    winners = lab.committed(BUCKET_TOTALS, key_in={"metric_id": (metric.id,)})
    assert sum(row["unit_count"] for row in winners if not row["row_deleted"]) == 3
    # The pass that finds nothing new changes no answer and writes no value.
    lab.run_pass(now=settled + timedelta(minutes=1))
    assert kpi(metric, start)["evaluated_count"] == 3
    assert lab.stored(FIELD_VALUES) == stored + 4


def test_an_open_conversation_is_not_final(lab):
    now = datetime.now(UTC)
    start = (now - timedelta(hours=3)).replace(minute=0, second=0, microsecond=0)
    lab.span(str(uuid.uuid4()), start, latency_ms=100)
    still_open = str(uuid.uuid4())
    lab.span(still_open, start + timedelta(hours=1), latency_ms=700)
    lab.span(still_open, now - timedelta(minutes=5), latency_ms=700)
    metric = lab.metric("average", LATENCY)
    lab.settle()
    from tracer.services.derived_metrics.reads import read_kpi

    metric.refresh_from_db()
    asked = {"window_start": start, "window_end": start + timedelta(minutes=90)}
    answer = read_kpi(metric, asked)
    assert answer["current"]["value"] == pytest.approx(100)
    # Its last arrival plus the settle time has passed for this clock.
    lab.run_pass(now=now + timedelta(hours=1))
    assert read_kpi(metric, asked)["current"]["value"] == pytest.approx(750)


def test_a_moved_conversation_leaves_a_visible_tombstone(lab):
    """A session merged into another keeps a row that says it is gone."""
    from tracer.services.derived_metrics.sources import SESSION_REMAP
    from tracer.services.derived_metrics.storage import FIELD_VALUES

    start = yesterday()
    ids = sorted([str(uuid.uuid4()), str(uuid.uuid4())])
    lab.span(ids[0], start, latency_ms=100)
    lab.span(ids[1], start + timedelta(hours=1), latency_ms=300)
    metric = lab.metric("average", LATENCY)
    lab.settle()
    assert kpi(metric, start)["value"] == pytest.approx(200)
    new = str(uuid.uuid4())
    lab.engine.app.insert_rows(
        SESSION_REMAP,
        [{"old_id": old, "new_id": new, "version": time.time_ns()} for old in ids],
    )
    lab.run_pass()
    rows = {
        row["unit_id"]: row
        for row in lab.committed(FIELD_VALUES, key_in={"field_id": (metric.id,)})
    }
    assert rows[ids[1]]["row_deleted"] == 1
    assert rows[ids[0]]["row_deleted"] == 0
    assert rows[ids[0]]["value_number"] == 400
    assert lab.stored(FIELD_VALUES, "row_deleted = 1") >= 1
    answer = kpi(metric, start)
    assert (answer["value"], answer["evaluated_count"]) == (pytest.approx(400), 1)


def test_scores_come_from_postgres_with_their_sampling_design(lab):
    start = yesterday()
    config = lab.evaluator()
    lineage = {
        "cohort_id": "cohort",
        "policy_version": "1",
        "sampling_unit": "session",
        "membership_mode": "live",
        "window": {"start": (start - timedelta(days=400)).isoformat(), "end": None},
    }
    plan = [(0.2, 0.5), (0.8, 0.25), (0.6, 1.0), (None, None)]
    for index, (value, probability) in enumerate(plan):
        session = str(uuid.uuid4())
        span = lab.span(session, start + index * timedelta(minutes=20))
        if value is not None:
            sampling = {
                **lineage,
                "sampling_unit_id": f"session:{session}",
                "inclusion_probability": probability,
            }
            lab.score(
                config,
                span,
                value,
                output_metadata={"_task_selection": {"sampling": sampling}},
            )
    source = {
        "source": "eval",
        "config_id": config,
        "config_hash": "v1",
        "reducer": "mean",
    }
    source.pop("field", None)
    plain = lab.metric("average", source)
    weighted = lab.metric("average", source, weighting="inverse_probability")
    lab.settle()
    # A score written now is an arrival: its conversation settles again.
    lab.run_pass(now=datetime.now(UTC) + timedelta(hours=1))
    scored =[(value, p) for value, p in plan if value is not None]
    answer = kpi(plain, start)
    assert answer["value"] == pytest.approx(statistics.mean(v for v, _ in scored))
    assert answer["missing_count"] == 1
    answer = kpi(weighted, start)
    assert answer["value"] == pytest.approx(
        sum(v / p for v, p in scored) / sum(1 / p for _, p in scored)
    )


def test_a_pass_that_dies_before_it_publishes_is_repeated_whole(lab, monkeypatch):
    from tracer.models.derived_metric import MetricReadManifest
    from tracer.services.derived_metrics.storage import FIELD_VALUES

    start = yesterday()
    conversations(lab, start, [[100], [300]])
    metric = lab.metric("average", LATENCY)
    lab.settle()
    arrived = datetime.now(UTC)
    settled = arrived + timedelta(hours=1)
    lab.span(str(uuid.uuid4()), start + timedelta(hours=1), latency_ms=800, arrived=arrived)
    head = lab.head

    def dies(*args, **kwargs):
        raise ConnectionError("the worker died here")

    monkeypatch.setattr(MetricReadManifest, "publish", dies)
    with pytest.raises(ConnectionError):
        lab.run_pass(now=settled)
    # Its rows are stored, and no reader sees them.
    assert lab.stored(FIELD_VALUES, "generation > %(g)s", g=head.generation)
    assert lab.head.id == head.id
    assert kpi(metric, start)["value"] == pytest.approx(200)
    monkeypatch.undo()
    lab.run_pass(now=settled + timedelta(minutes=20))
    answer = kpi(metric, start)
    assert (answer["value"], answer["evaluated_count"]) == (pytest.approx(400), 3)


def test_only_too_much_data_turns_a_pass_into_a_repair(lab, monkeypatch):
    from tracer.services.derived_metrics import changes
    from tracer.services.trajectdb.errors import TrajectDbRateLimitError

    start = yesterday()
    conversations(lab, start, [[100], [300]])
    metric = lab.metric("average", LATENCY)
    lab.settle()
    time = [datetime.now(UTC)]
    lab.clock = lambda: time[0]
    lab.span(str(uuid.uuid4()), start + timedelta(hours=1), latency_ms=800, arrived=time[0])
    before = lab.state

    def refused(**answer):
        def discover_changes(*args, **kwargs):
            raise changes.MetricChangeReadError(
                "metric source read failed"
            ) from TrajectDbRateLimitError(**answer)

        monkeypatch.setattr(changes, "discover_changes", discover_changes)

    # Too many requests say nothing about the data: the pass fails and is retried.
    refused(status=429)
    time[0] += timedelta(hours=1)
    with pytest.raises(changes.MetricChangeReadError):
        lab.run_pass()
    assert not lab.state.pending_repair
    # Too much memory does: the changes are found page by page instead.
    refused(status=400, code=241, error_class="resource_exhausted")
    time[0] += timedelta(hours=1)
    lab.run_pass()
    assert lab.state.pending_repair
    assert lab.state.watermark_ns == before.watermark_ns
    monkeypatch.undo()
    time[0] += timedelta(hours=1)
    lab.settle()
    answer = kpi(metric, start)
    assert (answer["value"], answer["evaluated_count"]) == (pytest.approx(400), 3)


def test_compaction_keeps_every_answer(lab):
    from tracer.services.derived_metrics.lease import project_lease
    from tracer.services.derived_metrics.publication import MetricStore
    from tracer.services.derived_metrics.refresh import RefreshWriter
    from tracer.services.derived_metrics.storage import (
        BUCKET_CHECKPOINT,
        BUCKET_TOTALS,
        FIELD_CHECKPOINT,
        FIELD_VALUES,
    )

    start = yesterday()
    conversations(lab, start, [[100, 200], [300], [1000]])
    average = lab.metric("average", LATENCY)
    median = lab.metric("percentile", LATENCY, spec={"percentile": 0.5})
    lab.settle()
    before = kpi(average, start), kpi(median, start)
    fields = lab.committed(FIELD_VALUES)
    with project_lease(lab.project.id, holder="test-compaction") as lease:
        writer = RefreshWriter(
            lease,
            MetricStore(lease=lease),
            org_id=lab.organization.id,
            workspace_id=lab.workspace.id,
            retention_days=lambda: 0,
        )
        writer.compact()
    head = lab.head
    assert head.checkpoint_attempt_id and not head.delta_attempt_ids
    assert (kpi(average, start), kpi(median, start)) == before

    def comparable(rows):
        stamp = {"generation", "attempt_id", "_version"}
        return sorted(
            ({k: str(v) for k, v in row.items() if k not in stamp} for row in rows),
            key=lambda row: (row["field_id"], row["unit_id"]),
        )

    assert comparable(lab.committed(FIELD_VALUES)) == comparable(fields)
    assert lab.stored(FIELD_CHECKPOINT) == len(fields)
    # The superseded deltas are reaped once their grace period is over.
    lab.run_pass(now=datetime.now(UTC) + timedelta(days=2))
    assert lab.stored(FIELD_VALUES, "generation < %(g)s", g=head.generation) == 0
    assert lab.stored(BUCKET_TOTALS, "generation < %(g)s", g=head.generation) == 0
    assert lab.stored(BUCKET_CHECKPOINT)
    assert (kpi(average, start), kpi(median, start)) == before


def test_retention_removes_expired_rows_from_disk(lab):
    from tracer.services.derived_metrics.history_gc import merge_segments
    from tracer.services.derived_metrics.reads import read_kpi
    from tracer.services.derived_metrics.service import MetricUnavailableError
    from tracer.services.derived_metrics.storage import TABLES

    old, recent = yesterday() - timedelta(days=9), yesterday()
    conversations(lab, old, [[100], [200]])
    kept = conversations(lab, recent, [[300], [500]])
    metric = lab.metric("average", LATENCY)
    lab.settle()
    assert kpi(metric, old)["value"] == pytest.approx(150)
    everything = {name: lab.stored(table) for name, table in TABLES.items()}
    assert everything["metric_field_values"] >= 4

    RETENTION[str(lab.organization.id)] = 5
    lab.run_pass()
    # Refused at once, whatever is still on disk.
    metric.refresh_from_db()
    with pytest.raises(MetricUnavailableError) as refused:
        read_kpi(metric, window(old))
    assert refused.value.code == "retention_expired"
    assert kpi(metric, recent)["value"] == pytest.approx(400)

    # The checkpoint that dropped them replaces the old attempts after the grace.
    lab.run_pass(now=datetime.now(UTC) + timedelta(days=1))
    cutoff = datetime.now(UTC) - timedelta(days=5)
    for table in TABLES.values():
        for column in ("unit_start", "bucket_start"):
            if column in table.columns:
                assert not lab.stored(table, f"{column} < %(cutoff)s", cutoff=cutoff), (
                    table.name
                )
    assert lab.stored(TABLES["metric_unit_state"], "unit_id NOT IN %(k)s", k=tuple(kept)) == 0
    assert kpi(metric, recent)["value"] == pytest.approx(400)
    assert kpi(metric, recent)["evaluated_count"] == 2
    # The scheduled cleanup merges what the deletes left, and loses nothing.
    counts = {name: lab.stored(table) for name, table in TABLES.items()}
    assert merge_segments(lab.store, limit=0) == []
    for table in TABLES.values():
        lab.store.optimize(table)
    assert {name: lab.stored(table) for name, table in TABLES.items()} == counts


@pytest.mark.parametrize("shortened", ["before the policy is recorded", "after it"])
def test_a_retention_policy_shortened_during_a_pass_is_obeyed(lab, monkeypatch, shortened):
    from tracer.services.derived_metrics.refresh import (
        MetricRetentionChanged,
        RefreshWriter,
    )
    from tracer.services.derived_metrics.storage import FIELD_VALUES

    organization = str(lab.organization.id)
    RETENTION[organization] = 30
    old, recent = yesterday() - timedelta(days=9), yesterday()
    (expiring,) = conversations(lab, old, [[100]])
    conversations(lab, recent, [[300]])
    metric = lab.metric("average", LATENCY)
    lab.settle()
    head = lab.head
    # New spans of both conversations' days make the next pass compute both.
    arrived = datetime.now(UTC)
    lab.span(expiring, old + timedelta(minutes=5), latency_ms=50, arrived=arrived)
    lab.span(str(uuid.uuid4()), recent + timedelta(hours=1), latency_ms=500, arrived=arrived)

    early = shortened.startswith("before")
    name = "begin" if early else "seal"
    original = getattr(RefreshWriter, name)

    def shorter(self, *args, **kwargs):
        RETENTION[organization] = 5
        return original(self, *args, **kwargs)

    monkeypatch.setattr(RefreshWriter, name, shorter)
    settled = arrived + timedelta(hours=1)
    if early:
        lab.run_pass(now=settled)
        assert lab.head.id != head.id
    else:
        with pytest.raises(MetricRetentionChanged):
            lab.run_pass(now=settled)
        assert lab.head.id == head.id and lab.state.pending_expiry
    monkeypatch.undo()
    # The pass published no value that only the longer policy allows; an expired
    # conversation may at most get a tombstone.
    cutoff = settled - timedelta(days=5)
    published = lab.committed(FIELD_VALUES, where="generation > %(g)s", params={"g": head.generation})
    expired = [row for row in published if row["unit_start"] < cutoff]
    assert all(row["row_deleted"] and row["value_number"] is None for row in expired)
    assert bool(published) is early
    for later in (1, 2):
        lab.run_pass(now=settled + timedelta(days=later))
    assert lab.stored(FIELD_VALUES, "unit_start < %(cutoff)s", cutoff=cutoff) == 0
    assert kpi(metric, recent)["value"] == pytest.approx(400)


def test_a_conversation_that_expires_while_a_pass_runs_is_never_shown(lab, monkeypatch):
    from django.utils import timezone

    from tracer.services.derived_metrics.reads import read_kpi
    from tracer.services.derived_metrics.refresh import RefreshWriter
    from tracer.services.derived_metrics.service import MetricUnavailableError
    from tracer.services.derived_metrics.storage import FIELD_VALUES

    kept = timedelta(days=5)
    RETENTION[str(lab.organization.id)] = kept.days
    quarter = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    expires = quarter + timedelta(hours=1)
    edge = expires - kept
    time = [expires - timedelta(hours=2)]
    lab.clock = lambda: time[0]
    monkeypatch.setattr(timezone, "now", lab.clock)
    conversations(lab, edge + timedelta(days=1), [[300]])
    metric = lab.metric("average", LATENCY)
    lab.settle()
    lab.span(str(uuid.uuid4()), edge, latency_ms=100, arrived=time[0] + timedelta(minutes=1))

    seal = RefreshWriter.seal

    def slowly(self, *args, **kwargs):
        # The rows are chosen; the conversation expires before they are published.
        time[0] = max(time[0], expires + timedelta(minutes=2))
        return seal(self, *args, **kwargs)

    monkeypatch.setattr(RefreshWriter, "seal", slowly)
    time[0] = expires - timedelta(minutes=2)
    assert lab.run_pass() == "incremental"
    monkeypatch.setattr(RefreshWriter, "seal", seal)
    (row,) = [r for r in lab.committed(FIELD_VALUES) if r["unit_start"] == edge]
    assert not row["row_deleted"]
    metric.refresh_from_db()
    with pytest.raises(MetricUnavailableError) as refused:
        read_kpi(metric, window(edge))
    assert refused.value.code == "retention_expired"
    # The next expiry removes it like any other row that has become too old.
    for _ in range(2):
        time[0] += timedelta(days=1, hours=1)
        lab.run_pass()
    assert lab.stored(FIELD_VALUES, "unit_start <= %(edge)s", edge=edge) == 0


# -- frozen results ----------------------------------------------------------


def snapshot(lab: Lab, metric, start: datetime, hours: float = 3):
    """Request a snapshot as the API does and run its capture."""
    from tracer.models.derived_metric import DerivedMetricRun
    from tracer.services.derived_metrics import snapshots

    metric.refresh_from_db()
    with mock.patch.object(snapshots, "enqueue_capture"):
        saved = snapshots.request_snapshot(
            metric,
            {**window(start, hours), "idempotency_key": uuid.uuid4().hex},
            lab.user,
        )
    snapshots.execute_snapshot(saved["id"])
    run = DerivedMetricRun.objects.get(pk=saved["id"])
    assert (run.status, run.error) == ("complete", "")
    return run


def results(run, rollup: str = "overall", **options) -> dict[str, dict]:
    from tracer.services.derived_metrics.service import read_results

    rows, after = {}, ""
    while True:
        page = read_results(run, rollup=rollup, after=after, **options)
        rows.update({row["group_key"]: row for row in page["results"]})
        after = page["next_cursor"]
        if not after:
            return rows


def test_a_snapshot_keeps_its_answer_and_forgets_an_erased_user(lab):
    from tracer.models.derived_metric import MetricErasureRequest
    from tracer.services.derived_metrics import erasure
    from tracer.services.derived_metrics.contributors import read_contributors
    from tracer.services.derived_metrics.storage import (
        FIELD_VALUES,
        SNAPSHOT_BUCKETS,
        SNAPSHOT_INPUTS,
    )

    start = yesterday()
    users = [str(uuid.uuid4()), str(uuid.uuid4())]
    values = [100, 200, 600]
    sessions = [str(uuid.uuid4()) for _ in values]
    for index, (session, value) in enumerate(zip(sessions, values, strict=True)):
        lab.span(
            session,
            start + index * timedelta(minutes=20),
            latency_ms=value,
            user=users[index // 2],
        )
    average = lab.metric("average", LATENCY)
    median = lab.metric("percentile", LATENCY, spec={"percentile": 0.5})
    lab.settle()
    run, sketch = snapshot(lab, average, start), snapshot(lab, median, start)

    assert results(run)[""]["value"] == pytest.approx(statistics.mean(values))
    assert results(sketch)[""]["value"] == pytest.approx(kpi(median, start)["value"])
    assert {
        key: row["value"] for key, row in results(run, "session", limit=2).items()
    } == {
        session: pytest.approx(value)
        for session, value in zip(sessions, values, strict=True)
    }
    assert {key: row["value"] for key, row in results(run, "user").items()} == {
        users[0]: pytest.approx(150),
        users[1]: pytest.approx(600),
    }
    assert list(results(run, "day")) == [start.date().isoformat()]

    moved = read_contributors(run, limit=2)
    assert moved["truncated"] and moved["diagnostics"]["valid_count"] == 3
    assert [unit["unit_id"] for unit in moved["results"]] == [sessions[2], sessions[0]]
    assert moved["results"][0]["influence"] == pytest.approx(300 - 150)

    # Erase the second user: from the live values and from both snapshots.
    request = erasure.erase_metric_data(
        organization_id=lab.organization.id,
        project_id=lab.project.id,
        scope_kind="users",
        subject_ids=[users[1]],
    )
    for _ in range(4):
        if erasure.process_erasure(request.id):
            break
    request.refresh_from_db()
    assert (request.status, request.error_code) == ("done", "")
    for table in (FIELD_VALUES, SNAPSHOT_INPUTS):
        assert not lab.stored(table, "user_id = %(u)s", u=users[1])
    assert not lab.stored(SNAPSHOT_INPUTS, "unit_id = %(u)s", u=sessions[2])
    assert lab.stored(SNAPSHOT_BUCKETS)
    for frozen in (run, sketch):
        frozen.refresh_from_db()
        assert frozen.status == "complete"
    assert results(run)[""]["value"] == pytest.approx(150)
    assert set(results(run, "user")) == {users[0]}
    assert results(sketch)[""]["unit_count"] == 2
    assert kpi(average, start)["value"] == pytest.approx(150)

    # Deleting a snapshot removes its rows, not only its Postgres record.
    from tracer.services.derived_metrics.snapshots import delete_snapshot

    delete_snapshot(average, run.id, lab.user)
    job = MetricErasureRequest.objects.get(deletion_key=f"run:{run.id}")
    assert erasure.process_erasure(job.id)
    assert not lab.stored(SNAPSHOT_INPUTS, "snapshot_id = %(s)s", s=str(run.snapshot_id))


def test_a_raw_run_and_a_preview_read_the_spans_themselves(lab):
    from tracer.models.derived_metric import DerivedMetricRun
    from tracer.services.derived_metrics import integrations, service
    from tracer.services.derived_metrics.contributors import read_contributors
    from tracer.services.derived_metrics.queries import Scope

    start = yesterday()
    turns = [[100, 200], [300], [1000]]
    ids = conversations(lab, start, turns)
    metric = service.save_definition(
        {
            "name": "Mean turn",
            "description": "",
            "formula": "mean(latency)",
            "inputs": [
                {
                    "alias": "latency",
                    "source": "span",
                    "field": "latency_ms",
                    "reducer": "mean",
                }
            ],
            "selection_unit": "session",
            "weighting": "none",
            "filters": [],
        },
        lab.project,
        lab.workspace,
        lab.user,
    )
    run, created = service.create_run(
        metric,
        {**window(start), "filters": [], "idempotency_key": uuid.uuid4().hex},
        lab.user,
    )
    assert created
    service.execute_run(run.id)
    run = DerivedMetricRun.objects.get(pk=run.pk)
    means = [statistics.mean(turn) for turn in turns]
    assert results(run)[""]["value"] == pytest.approx(statistics.mean(means))
    assert {key: row["value"] for key, row in results(run, "session").items()} == {
        session: pytest.approx(value) for session, value in zip(ids, means, strict=True)
    }
    assert results(run, include_uncertainty=True)[""]["uncertainty"]["status"] == "ok"
    assert read_contributors(run)["diagnostics"]["unit_count"] == 3
    # A recompute replays the frozen inputs, not the spans of today.
    lab.span(
        ids[0],
        start + timedelta(minutes=2),
        latency_ms=90_000,
        arrived=datetime.now(UTC),
    )
    service.queue_recompute(run, lab.user)
    service.execute_run(run.id)
    run.refresh_from_db()
    assert results(run)[""]["value"] == pytest.approx(statistics.mean(means))

    builder = integrations.DerivedMonitorQueryBuilder(
        SimpleNamespace(
            metric=str(metric.id),
            project_id=lab.project.id,
            organization_id=lab.organization.id,
            workspace_id=lab.workspace.id,
            threshold_type="static",
            filters=None,
        )
    )
    sql, params = builder.build_metric_value_query("", start, datetime.now(UTC))
    assert lab.engine.app.query(sql, params).scalar() == pytest.approx(
        statistics.mean(means)
    )
    builder.validate_result()

    typed = lab.metric("average", LATENCY)
    definition = typed.versions.get(version=1)
    answer = service.preview(
        definition,
        Scope(lab.organization.id, lab.workspace.id, lab.project.id),
        start,
        start + timedelta(hours=3),
        [],
        "",
        actor_id=str(lab.user.id),
        include_samples=True,
    )
    # The changed conversation arrived just now, so it is not settled.
    assert answer["results"][0]["value"] == pytest.approx(statistics.mean([300, 1000]))
    assert [unit["unit_id"] for unit in answer["sample_units"]] == [ids[2], ids[1]]
    assert answer["sample_units"][0]["value_number"] == 1000


def test_small_pages_give_the_same_answers(lab, monkeypatch):
    """Every paged read and every split write, at two rows a page."""
    from tracer.services.derived_metrics import (
        bounded_reads,
        publication,
        reads,
        snapshot_sketches,
        sources,
        unit_reads,
    )

    for function in (
        bounded_reads.committed_pages,
        snapshot_sketches.frozen_pages,
        sources.read_spans,
    ):
        monkeypatch.setitem(function.__kwdefaults__, "page_rows", 2)
    monkeypatch.setattr(snapshot_sketches, "FROZEN_WRITE_ROWS", 2)
    monkeypatch.setattr(reads, "BUCKET_PAGE_ROWS", 2)
    monkeypatch.setattr(unit_reads, "CAPTURE_SPANS", 3)
    monkeypatch.setitem(publication.batches.__kwdefaults__, "row_limit", 2)
    monkeypatch.setattr(sources, "_TIES", 1)

    start = yesterday()
    turns = [[100, 200], [300], [50, 50, 50, 50], [1000], [700, 1], [300, 5]]
    user = str(uuid.uuid4())
    for index, turn in enumerate(turns):
        session = str(uuid.uuid4())
        for step, latency in enumerate(turn):
            lab.span(
                session,
                start + index * timedelta(minutes=5) + step * timedelta(minutes=1),
                latency_ms=latency,
                user=user if index % 2 else "",
            )
    # A trace whose spans all start at one instant, more than a page of them.
    session, trace = str(uuid.uuid4()), str(uuid.uuid4())
    for _ in range(7):
        lab.span(
            session, start + timedelta(hours=1), latency_ms=10, user=user, trace_id=trace
        )
    turns.append([10] * 7)
    totals = [sum(turn) for turn in turns]
    average = lab.metric("average", LATENCY)
    median = lab.metric("percentile", LATENCY, spec={"percentile": 0.5})
    lab.settle()
    assert kpi(average, start)["value"] == pytest.approx(statistics.mean(totals))
    assert kpi(average, start)["evaluated_count"] == len(turns)
    exact = kpi(median, start)["value"]
    assert min(totals) < exact < max(totals)
    run, sketch = snapshot(lab, average, start), snapshot(lab, median, start)
    assert results(run)[""]["value"] == pytest.approx(statistics.mean(totals))
    assert results(sketch)[""]["value"] == pytest.approx(exact)
    assert len(results(run, "session", limit=2)) == len(turns)
    assert results(run, "user")[user]["value"] == pytest.approx(
        statistics.mean([*totals[1::2], totals[-1]])
    )
    assert results(sketch, "user")[user]["unit_count"] == 4


def test_a_write_without_an_answer_blocks_cleanup_until_it_must_be_over(lab, monkeypatch):
    from tracer.models.derived_metric import DerivedMetricRun, MetricStateConflict
    from tracer.services.derived_metrics import snapshots
    from tracer.services.derived_metrics.publication import MetricStore
    from tracer.services.derived_metrics.storage import SNAPSHOT_INPUTS
    from tracer.services.trajectdb.errors import TrajectDbTimeoutError

    start = yesterday()
    conversations(lab, start, [[100], [300]])
    metric = lab.metric("average", LATENCY)
    lab.settle()
    metric.refresh_from_db()
    insert = MetricStore.insert_logical

    def unanswered(store, table, rows):
        insert(store, table, rows)
        raise TrajectDbTimeoutError("the answer was lost")

    monkeypatch.setattr(MetricStore, "insert_logical", unanswered)
    with mock.patch.object(snapshots, "enqueue_capture"):
        saved = snapshots.request_snapshot(
            metric, {**window(start), "idempotency_key": uuid.uuid4().hex}, lab.user
        )
    snapshots.execute_snapshot(saved["id"])
    monkeypatch.undo()
    run = DerivedMetricRun.objects.get(pk=saved["id"])
    assert (run.status, run.error) == ("failed", "capture_failed")
    # The rows did land, though the worker never heard so.
    assert lab.stored(SNAPSHOT_INPUTS) == 2

    def purge():
        snapshots.purge_run(
            lab.store,
            organization_id=lab.organization.id,
            project_id=lab.project.id,
            run_id=run.id,
            snapshot_id=run.snapshot_id,
            result_id=run.attempt_id,
        )

    with pytest.raises(MetricStateConflict, match="drainage"):
        purge()
    assert lab.stored(SNAPSHOT_INPUTS) == 2
    later = snapshots._server_ns(lab.store) + 16 * 60 * 10**9
    monkeypatch.setattr(snapshots, "_server_ns", lambda store: later)
    purge()
    assert lab.stored(SNAPSHOT_INPUTS) == 0


def test_a_snapshot_write_records_whether_it_can_still_land(lab, monkeypatch):
    from tracer.models.derived_metric import (
        DerivedMetricRun,
        MetricErasureRequest,
        MetricStateConflict,
    )
    from tracer.services.derived_metrics import snapshots
    from tracer.services.derived_metrics.deletion_protocol import _intent
    from tracer.services.trajectdb.errors import (
        TrajectDbConnectionError,
        TrajectDbQueryError,
    )

    start = yesterday()
    conversations(lab, start, [[100]])
    metric = lab.metric("average", LATENCY)
    lab.settle()
    metric.refresh_from_db()
    with mock.patch.object(snapshots, "enqueue_capture"):
        saved = snapshots.request_snapshot(
            metric, {**window(start), "idempotency_key": uuid.uuid4().hex}, lab.user
        )
    DerivedMetricRun.objects.filter(pk=saved["id"]).update(
        status="running", attempt_id=uuid.uuid4()
    )
    run = DerivedMetricRun.objects.get(pk=saved["id"])
    submissions = MetricErasureRequest.objects.filter(
        organization_key=lab.organization.id,
        store_payload__protocol=snapshots.SUBMISSION_PROTOCOL,
    )

    def drain(*_):
        snapshots.drain_submissions(lab.store, organization_id=lab.organization.id)

    def write(send, error, **options):
        """The receipts of one write that must end in ``error``."""
        known = list(submissions.values_list("id", flat=True))
        with pytest.raises(error, **options):
            snapshots._write(lab.store, run, send)
        return submissions.exclude(id__in=known).get()

    # The server refused the statement: over, and nothing is stored.
    job = write(lambda: lab.store.execute("SELECT nothing FROM nowhere"), TrajectDbQueryError)
    assert job.receipts == {"server_exception": {"drained": 1}}
    drain()
    # Never sent, because the server's clock could not be read.
    send = mock.Mock()
    clock = snapshots._server_ns
    monkeypatch.setattr(snapshots, "_server_ns", mock.Mock(side_effect=ConnectionError))
    job = write(send, ConnectionError)
    assert (job.status, job.receipts) == ("done", {"not_submitted": {"drained": 1}})
    # Never sent, because a cleanup retired it while the clock was read.
    monkeypatch.setattr(snapshots, "_server_ns", lambda store: drain() or clock(store))
    job = write(send, MetricStateConflict, match="fenced")
    assert (job.status, job.receipts) == ("done", {"not_submitted": {"drained": 1}})
    send.assert_not_called()
    monkeypatch.setattr(snapshots, "_server_ns", clock)
    # Sent without an answer: it may still land, so cleanup has to wait.
    job = write(mock.Mock(side_effect=TrajectDbConnectionError), TrajectDbConnectionError)
    assert (job.store_payload["phase"], job.receipts) == ("dispatching", {})
    with pytest.raises(MetricStateConflict, match="drainage"):
        drain()
    later = clock(lab.store) + 16 * 60 * 10**9
    monkeypatch.setattr(snapshots, "_server_ns", lambda store: later)
    drain()
    job.refresh_from_db()
    assert (job.status, job.receipts) == ("done", {"quiet_period": {"drained": 1}})
    # One sent to the store before TrajectDB cannot land here. It must not block
    # every later deletion, and its receipt must not claim that it was erased.
    job = _intent(
        organization_id=lab.organization.id,
        project_id=lab.project.id,
        scope="history",
        store_payload={"protocol": snapshots.SUBMISSION_PROTOCOL, "phase": "dispatching"},
    )
    drain()
    job.refresh_from_db()
    assert job.status == "done"
    assert job.receipts == {"retired_store": {"erasure_performed": False}}


def test_a_replaced_store_starts_the_project_over(lab, monkeypatch):
    from tracer.services.derived_metrics.publication import MetricStore
    from tracer.services.derived_metrics.reads import read_kpi
    from tracer.services.derived_metrics.storage import TABLES

    start = yesterday()
    conversations(lab, start, [[100], [300]])
    metric = lab.metric("average", LATENCY)
    lab.settle()
    assert kpi(metric, start)["value"] == pytest.approx(200)
    # The same Postgres, and a TrajectDB that was created anew and is empty.
    for table in TABLES.values():
        lab.store.delete(table, "project_id = %(p)s", {"p": str(lab.project.id)})
    monkeypatch.setattr(
        MetricStore, "identity", lambda store: ["trajectdb", "default", "a new store"]
    )
    with pytest.raises(Exception, match="not proven"):
        read_kpi(metric, window(start))
    lab.settle()
    assert kpi(metric, start)["value"] == pytest.approx(200)


def test_erasing_a_project_leaves_no_row_of_it(lab):
    from tracer.services.derived_metrics import erasure
    from tracer.services.derived_metrics.storage import ALL_TABLES

    start = yesterday()
    conversations(lab, start, [[100], [300]])
    metric = lab.metric("average", LATENCY)
    lab.settle()
    snapshot(lab, metric, start)
    assert sum(lab.stored(table) for table in ALL_TABLES.values()) > 10
    request = erasure.erase_metric_data(
        organization_id=lab.organization.id,
        project_id=lab.project.id,
        scope_kind="project",
    )
    for _ in range(4):
        if erasure.process_erasure(request.id):
            break
    request.refresh_from_db()
    assert (request.status, request.error_code) == ("done", "")
    left = {
        name: lab.stored(table)
        for name, table in ALL_TABLES.items()
        if name not in {"derived_metric_results", "derived_metric_commits"}
    }
    assert not any(left.values()), left


# -- lists -------------------------------------------------------------------


def test_list_filters_and_cells_read_the_committed_values(lab):
    from tracer.services.derived_metrics.deletion_protocol import capture_pin
    from tracer.services.derived_metrics.list_values import (
        MetricPageUnit,
        hydrate_metric_list_values,
    )
    from tracer.services.derived_metrics.predicates import (
        MetricFieldMetadata,
        MetricFilterCandidates,
        MetricReadScope,
        build_metric_membership,
        metric_field_id,
    )
    from tracer.services.derived_metrics.queries import Scope

    start = yesterday()
    ids = conversations(lab, start, [[100], [300], [1000]])
    missing = str(uuid.uuid4())
    metric = lab.metric("average", LATENCY)
    lab.settle()
    metric.refresh_from_db()
    pin = capture_pin(
        lab.project.id,
        metric_id=metric.id,
        consumer_kind="request",
        ttl=timedelta(minutes=5),
    )

    def matching(op, value=None):
        params = {"candidates": (*ids, missing)}

        def bind(bound):
            name = f"b{len(params)}"
            params[name] = bound
            return f"%({name})s"

        sql = build_metric_membership(
            {
                "column_id": metric_field_id(metric.id),
                "filter_config": {
                    "col_type": "METRIC_FIELD",
                    "filter_type": "number",
                    "filter_op": op,
                    "filter_value": value,
                },
            },
            scope=MetricReadScope(MetricFieldMetadata.from_metric(metric), pin, None),
            candidates=MetricFilterCandidates(ids_param="candidates"),
            context="sessions",
            bind=bind,
        )
        return {row[0] for row in lab.store.execute(sql, params)}

    assert matching("greater_than", 200) == set(ids[1:])
    assert matching("between", [50, 300]) == set(ids[:2])
    assert matching("not_equals", 300) == {ids[0], ids[2]}
    assert matching("is_not_null") == set(ids)
    assert matching("is_null") == set()

    scope = Scope(lab.organization.id, lab.workspace.id, lab.project.id)
    cells = hydrate_metric_list_values(
        lab.store,
        scope,
        metric.id,
        [MetricPageUnit(unit) for unit in (*ids, missing)],
        retention_days=lambda: 0,
    )
    assert [cells[unit]["value"] for unit in ids] == [100, 300, 1000]
    assert cells[missing]["state"] != "value"
    # A shorter policy hides the values at once.
    cells = hydrate_metric_list_values(
        lab.store,
        scope,
        metric.id,
        [MetricPageUnit(ids[0])],
        retention_days=lambda: 1,
        now=datetime.now(UTC) + timedelta(days=2),
    )
    assert cells[ids[0]]["reason"] == "retention_expired"


def test_user_rules_and_the_bounded_reader(lab):
    from tracer.services.derived_metrics import user_rules
    from tracer.services.derived_metrics.base_list_current_reader import (
        PinnedStoreCount,
    )
    from tracer.services.derived_metrics.publication import pinned_read
    from tracer.services.derived_metrics.queries import Scope
    from tracer.services.derived_metrics.reader_lifetime import (
        ReadBudget,
        ReadNotSubmitted,
        ReadReceipt,
    )
    from tracer.services.derived_metrics.reader_transport import MetricsReadTransport
    from tracer.services.derived_metrics.storage import FIELD_VALUES

    start = yesterday()
    users = [str(uuid.uuid4()), str(uuid.uuid4())]
    plan = [(users[0], 100), (users[0], 300), (users[1], 1000), ("", 50)]
    for index, (user, latency) in enumerate(plan):
        lab.span(
            str(uuid.uuid4()),
            start + index * timedelta(minutes=20),
            latency_ms=latency,
            user=user,
        )
    metric = lab.metric("average", LATENCY)
    lab.settle()
    metric.refresh_from_db()
    with pinned_read(lab.store, lab.project.id, metric_id=metric.id) as (manifest, _):
        source = user_rules.source_for_manifest(
            lab.store,
            manifest,
            scope=Scope(lab.organization.id, lab.workspace.id, lab.project.id),
            field_id=metric.id,
            field_version=1,
            guard=lambda: None,
            limits=user_rules.Limits(rows=2),
        )
        (point,) = user_rules.reduce_users(
            source,
            "average",
            [user_rules.Window(start, start + timedelta(hours=3))],
            retained_from=start - timedelta(days=30),
        )
        # Each user counts once, however many conversations they had.
        assert point.value == pytest.approx(statistics.mean([200, 1000]))
        assert (point.eligible_users, point.conversations_without_user) == (2, 1)

        sql, params = PinnedStoreCount(
            str(lab.organization.id),
            str(lab.project.id),
            FIELD_VALUES.name,
            tuple(lab.store.identity()),
        )(manifest, None)
    from django.conf import settings

    reader = MetricsReadTransport(
        url=settings.TRAJECTDB["TRAJECTDB_URL"],
        database="default",
        store=tuple(lab.store.identity()),
        local_tables=(FIELD_VALUES.name,),
        api_key=KEYS["app"],
        admin_api_key=KEYS["admin"],
    )
    budget = ReadBudget(5, 5, 5, 5, 5, 1 << 30, 1 << 20, 1)
    receipt = ReadReceipt(str(uuid.uuid4()))
    assert reader.execute(sql, params, receipt, budget) == [(len(plan),)]
    assert reader.drain(receipt, budget)
    with pytest.raises(ReadNotSubmitted):
        reader.execute("SELECT count() FROM spans", {}, receipt, budget)


# -- the package -------------------------------------------------------------


def test_nothing_of_the_clickhouse_transport_is_left():
    # One letter of each word is in brackets, so a plain grep does not find this list.
    forbidden = re.compile(
        r"clickhouse_[d]river|clickhouse_[c]onnect|Row[B]inary"
        r"|CREATE [T]EMPORARY TABLE|APPLY [D]ELETED MASK"
        r"|INSER[T]\s+INTO[^\"';]*\bSELECT\b|SELECT \* [R]EPLACE"
        r"|map[U]pdate|throw[I]f|uniq[C]ombined64|services\.[c]lickhouse|city[H]ash64"
    )
    files = [*PACKAGE.glob("*.py"), PACKAGE.parents[1] / "models/derived_metric.py"]
    assert len(files) > 40
    found = [
        f"{path.name}:{number}: {line.strip()}"
        for path in files
        for number, line in enumerate(path.read_text().splitlines(), 1)
        if forbidden.search(line)
    ]
    assert found == []


