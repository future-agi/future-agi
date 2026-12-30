"""Startup ordering contracts; only render Compose, never start services.

Successful rendering proves neither database compatibility nor CDC readiness.
The installer tests own bounded waits and read-only checks inside the jobs.
"""

from __future__ import annotations

import re
import shlex
import shutil
import subprocess
import unittest
from graphlib import CycleError, TopologicalSorter

if __package__:
    from .test_observed_catalog_compose import ROOT, compose
else:
    from test_observed_catalog_compose import ROOT, compose


OVERLAYS = {
    "root": (),
    "dev": ("docker-compose.distributed.dev.yml",),
    "e2e": ("e2e/stack/docker-compose.e2e.yml",),
    "production": ("deploy/docker-compose.production.yml",),
}
# Synthetic values for the existing production overlay's required inputs.
PRODUCTION_ENV = {
    "FI_COLLECTOR_VERSION": "startup-contract-collector",
    "FUTURE_AGI_VERSION": "startup-contract-backend",
    "FRONTEND_VERSION": "startup-contract-frontend",
    "AGENTCC_GATEWAY_VERSION": "startup-contract-gateway",
    "SERVING_VERSION": "startup-contract-serving",
    "CODE_EXECUTOR_VERSION": "startup-contract-executor",
    "SIMULATION_RUNNER_VERSION": "startup-contract-simulation",
    "SECRET_KEY": "startup-contract-secret",
    "AGENTCC_INTERNAL_API_KEY": "startup-contract-internal-key",
    "AGENTCC_ADMIN_TOKEN": "startup-contract-admin-token",
    "PG_PASSWORD": "startup-contract-pg-password",
    "MINIO_ROOT_PASSWORD": "startup-contract-minio-password",
    "PROPERTY_CATALOG_API_PASSWORD": "startup-contract-catalog-reader",
    "PROPERTY_CATALOG_CONSUMER_PASSWORD": "startup-contract-catalog-writer",
    "BASE_URL": "https://api.example.com",
    "FRONTEND_URL": "https://app.example.com",
    "VITE_HOST_API": "https://api.example.com",
}
PG_BOOTSTRAP = "postgres-schema-bootstrap"
INDEX_BOOTSTRAP = "property-catalog-clickhouse-bootstrap"
INSTALLER = "tracer.services.clickhouse.oss_cdc_install"
PEERDB_SETUP = "tracer.services.clickhouse.oss_cdc_setup"
TEMPORAL_SETUP = "tracer.services.clickhouse.oss_peerdb_temporal"
METRICS_BOOTSTRAP = "metrics-schema-bootstrap"
METRICS_SCHEMA = "tracer.services.derived_metrics.schema_install"
POST_ROLLOUT = "post-rollout-reconcile"
# What post-rollout-reconcile waits for: every always-on process that reads
# OrgApiKey secrets, then the per-queue workers when their profile is active.
POST_ROLLOUT_WRITERS = (
    "backend",
    "worker",
    "worker-exact-aggregation",
    "worker-sql-workbench",
    "fi-collector",
)
QUEUE_WORKERS = (
    "worker-default",
    "worker-tasks-s",
    "worker-tasks-l",
    "worker-tasks-xl",
    "worker-trace-ingestion",
    "worker-agent-compass",
    "worker-simulation-runner",
)
RUNTIMES = (
    "backend",
    "worker",
    "worker-default",
    "worker-tasks-s",
    "worker-tasks-l",
    "worker-tasks-xl",
    "worker-exact-aggregation",
    "worker-trace-ingestion",
    "worker-agent-compass",
    "worker-simulation-runner",
)
PEERDB_CORE = (
    "peerdb-catalog",
    "peerdb-temporal",
    "peerdb-minio",
    "peerdb-flow-api",
    "peerdb-flow-worker",
    "peerdb-flow-snapshot-worker",
    "peerdb-server",
    "peerdb-temporal-init",
    "peerdb-init",
)
OPERATOR_OVERRIDES = {
    "FAST_STARTUP": "true",
    "NO_STARTUP_DB_MUTATIONS": "false",
    "FI_SKIP_CH25_MIGRATION": "0",
    "SERVICE_TYPE": "backend",
    "REGISTER_TEMPORAL_SCHEDULES": "false",
    "CH_DATABASE": "analytics_custom",
    "CH25_DATABASE": "separate_native_spans",
    "FI_CH_DATABASE": "separate_collector_spans",
    "CH25_DROP_LEGACY_CDC_CHAIN": "false",
    "ENV_TYPE": "local",
}


# The dev overlay carries an unrelated agent-harness sandbox whose credentials
# are declared required. Rendering the overlay at all needs them, so supply
# synthetic values: these contracts are about the catalog's startup graph, not
# that service, and compose() otherwise inherits no environment at all.
DEV_OVERLAY_ENV = {
    "ALK_HOST_WORKSPACE_ROOT": "/startup-contract/workspace",
    "FI_API_KEY": "startup-contract-api-key",
    "FI_SECRET_KEY": "startup-contract-secret-key",
}


def render(variant, *, full=False, overrides=None):
    env = dict(PRODUCTION_ENV) if variant == "production" else {}
    if variant == "dev":
        env.update(DEV_OVERLAY_ENV)
    env.update(overrides or {})
    if full:
        env["COMPOSE_PROFILES"] = "full"
    return compose(*OVERLAYS[variant], **env)["services"]


def argv(service):
    def tokens(value):
        return shlex.split(value) if isinstance(value, str) else list(value or [])

    return tokens(service.get("entrypoint")) + tokens(service.get("command"))


class StartupComposeContractTests(unittest.TestCase):
    def phase_job(self, services, phase):
        # Select by the promised CLI contract, without imposing new job names.
        matches = []
        for name, service in services.items():
            command = argv(service)
            if INSTALLER in command and any(
                command[index : index + 2] == ["--phase", phase]
                for index in range(len(command))
            ):
                matches.append(name)
        self.assertEqual(len(matches), 1, f"expected one {phase} installer: {matches}")
        return matches[0]

    def assert_gate(self, services, service, dependency, condition):
        self.assertIn(service, services.keys())
        self.assertIn(dependency, services.keys())
        gate = services[service].get("depends_on", {}).get(dependency, {})
        self.assertEqual(gate.get("condition"), condition, f"{service} -> {dependency}")
        self.assertTrue(
            gate.get("required", True), f"optional gate: {service} -> {dependency}"
        )

    def assert_python_job(self, service, prefix):
        self.assertIn(
            "entrypoint", service.keys(), "must bypass the image's Django startup"
        )
        self.assertIsNotNone(service["entrypoint"])
        self.assertEqual(argv(service)[: len(prefix)], prefix)

    def test_default_peerdb_graph_is_complete_and_all_profiles_are_acyclic(self):
        for variant in OVERLAYS:
            for full in (False, True):
                with self.subTest(variant=variant, full=full):
                    services = render(variant, full=full)
                    self.assertTrue(
                        set(PEERDB_CORE) <= services.keys(), "core PeerDB missing"
                    )
                    for name in PEERDB_CORE:
                        self.assertFalse(services[name].get("profiles"), name)
                    graph = {}
                    for name, service in services.items():
                        dependencies = service.get("depends_on", {})
                        # Only an optional (required: false) gate may name a
                        # service an inactive profile leaves out; Compose
                        # versions differ in whether `config` keeps that edge.
                        for dependency, gate in dependencies.items():
                            if dependency not in services:
                                self.assertFalse(
                                    gate.get("required", True), f"{name} -> {dependency}"
                                )
                        graph[name] = {d for d in dependencies if d in services}
                    try:
                        tuple(TopologicalSorter(graph).static_order())
                    except CycleError as error:
                        self.fail(f"startup dependency cycle: {error}")
                    if variant == "dev":
                        self.assertIn("peerdb-ui", services.keys())
                    elif full:
                        self.assertTrue(services["peerdb-ui"].get("profiles"))
                    else:
                        self.assertNotIn("peerdb-ui", services.keys())

    def test_backend_target_requires_migrated_peerdb_catalog(self):
        for variant in OVERLAYS:
            with self.subTest(variant=variant):
                services = render(variant)
                cdc = self.phase_job(services, "cdc")
                success = "service_completed_successfully"
                self.assert_gate(services, "backend", cdc, success)
                self.assert_gate(services, cdc, "peerdb-init", success)
                self.assert_gate(
                    services, "peerdb-init", "peerdb-server", "service_started"
                )
                self.assert_gate(
                    services, "peerdb-init", "peerdb-flow-api", "service_healthy"
                )
                self.assertIn(
                    "http://127.0.0.1:8113/v1/peers/list",
                    services["peerdb-flow-api"]["healthcheck"]["test"],
                )

    def test_root_and_e2e_postgres_job_owns_startup_mutations(self):
        for variant in ("root", "e2e"):
            for overrides in (
                {},
                {**OPERATOR_OVERRIDES, "NO_STARTUP_DB_MUTATIONS": "true"},
            ):
                with self.subTest(variant=variant, overrides=bool(overrides)):
                    services = render(variant, overrides=overrides)
                    self.assertIn(PG_BOOTSTRAP, services.keys())
                    bootstrap = services[PG_BOOTSTRAP]
                    self.assertEqual(bootstrap["image"], services["backend"]["image"])
                    for key, value in {
                        "SERVICE_TYPE": "bootstrap",
                        "FAST_STARTUP": "false",
                        "NO_STARTUP_DB_MUTATIONS": "false",
                        "FI_SKIP_CH25_MIGRATION": "1",
                        "REGISTER_TEMPORAL_SCHEDULES": "true",
                        # Credential encryption waits for post-rollout-reconcile.
                        "FI_UPGRADE_RECONCILE_PHASE": "expand",
                    }.items():
                        self.assertEqual(bootstrap["environment"].get(key), value, key)
                    self.assert_gate(
                        services, PG_BOOTSTRAP, "postgres", "service_healthy"
                    )
                    self.assert_gate(
                        services, PG_BOOTSTRAP, "temporal", "service_healthy"
                    )

    def test_root_and_e2e_post_rollout_job_runs_after_the_release_writers(self):
        for variant in ("root", "e2e"):
            for full in (False, True):
                for overrides in ({}, OPERATOR_OVERRIDES):
                    with self.subTest(
                        variant=variant, full=full, overrides=bool(overrides)
                    ):
                        services = render(variant, full=full, overrides=overrides)
                        self.assertIn(POST_ROLLOUT, services.keys())
                        job = services[POST_ROLLOUT]
                        self.assert_python_job(
                            job, ["python", "manage.py", "reconcile_oss_upgrade_data"]
                        )
                        self.assertEqual(
                            argv(job),
                            [
                                "python",
                                "manage.py",
                                "reconcile_oss_upgrade_data",
                                "--phase",
                                "post-rollout",
                            ],
                        )
                        self.assertEqual(job["image"], services["backend"]["image"])
                        self.assertEqual(job.get("restart"), "no")
                        self.assertFalse(job.get("profiles"))
                        # The operator pair the startup guard requires for this
                        # command; literal values, so no shell or .env value
                        # changes them.
                        for key, value in {
                            "SERVICE_TYPE": "bootstrap",
                            "STARTUP_DB_MUTATION_MODE": "operator",
                            "NO_STARTUP_DB_MUTATIONS": "false",
                            "FI_UPGRADE_RECONCILE_PHASE": "post-rollout",
                        }.items():
                            self.assertEqual(job["environment"].get(key), value, key)
                        for dependency in POST_ROLLOUT_WRITERS:
                            self.assert_gate(
                                services, POST_ROLLOUT, dependency, "service_started"
                            )
                        for worker in QUEUE_WORKERS:
                            gate = job.get("depends_on", {}).get(worker)
                            if full:
                                self.assertIn(worker, services.keys())
                                self.assertIsNotNone(gate, worker)
                            if gate is not None:
                                self.assertEqual(
                                    gate.get("condition"), "service_started", worker
                                )
                                self.assertFalse(gate.get("required", True), worker)
                        # `up --wait` waits for the job only through a
                        # completed-successfully dependant; the UI is that one.
                        gate = services["frontend"]["depends_on"].get(POST_ROLLOUT, {})
                        self.assertEqual(
                            gate.get("condition"), "service_completed_successfully"
                        )
                        self.assertFalse(gate.get("required", True))
                        self.assert_gate(
                            services, "frontend", "backend", "service_started"
                        )

    def test_cli_jobs_bypass_django_and_apply_only_in_root_and_e2e(self):
        for variant in OVERLAYS:
            with self.subTest(variant=variant):
                services = render(variant)
                jobs = [
                    ("peerdb-init", PEERDB_SETUP),
                    ("peerdb-temporal-init", TEMPORAL_SETUP),
                ]
                jobs.extend(
                    (self.phase_job(services, phase), INSTALLER)
                    for phase in ("native", "cdc")
                )
                for name, module in jobs:
                    job = services[name]
                    self.assert_python_job(job, ["python", "-m", module])
                    self.assertEqual(job["image"], services["backend"]["image"])
                    self.assertEqual("--apply" in argv(job), variant in ("root", "e2e"))
                native_args = ["--phase", "native"]
                if variant in ("root", "e2e"):
                    native_args.append("--apply")
                native_job = services[self.phase_job(services, "native")]
                self.assertEqual(argv(native_job)[3:], native_args)
                cdc_command = argv(services[self.phase_job(services, "cdc")])
                self.assertIn("--wait-for-mirrors", cdc_command)
                self.assertIn("--timeout", cdc_command)
                timeout_index = cdc_command.index("--timeout") + 1
                self.assertLess(timeout_index, len(cdc_command))
                self.assertGreater(int(cdc_command[timeout_index]), 0)

    def test_metrics_schema_job_applies_after_cdc_only_in_root_and_e2e(self):
        for variant in OVERLAYS:
            with self.subTest(variant=variant):
                services = render(variant)
                job = services[METRICS_BOOTSTRAP]
                self.assert_python_job(job, ["python", "-m", METRICS_SCHEMA])
                self.assertEqual(job["image"], services["backend"]["image"])
                self.assertEqual(
                    argv(job)[3:],
                    ["--apply" if variant in ("root", "e2e") else "--check", "--advisory"],
                )
                self.assert_gate(
                    services,
                    METRICS_BOOTSTRAP,
                    self.phase_job(services, "cdc"),
                    "service_completed_successfully",
                )
                # METRICS_ENABLED reaches it from .env like the backend; the E2E
                # stack sets it on the job instead.
                if variant == "e2e":
                    self.assertEqual(job["environment"].get("METRICS_ENABLED"), "1")
                self.assertEqual(job.get("restart"), "no")

    def test_native_peerdb_and_cdc_dependency_conditions(self):
        for variant in OVERLAYS:
            with self.subTest(variant=variant):
                services = render(variant)
                native = self.phase_job(services, "native")
                cdc = self.phase_job(services, "cdc")
                success = "service_completed_successfully"
                edges = [
                    (native, PG_BOOTSTRAP, success),
                    (native, "clickhouse", "service_healthy"),
                    ("peerdb-init", PG_BOOTSTRAP, success),
                    ("peerdb-init", native, success),
                    (cdc, "peerdb-init", success),
                    (cdc, native, success),
                    ("peerdb-init", "peerdb-temporal-init", success),
                    ("peerdb-temporal-init", "peerdb-temporal", "service_healthy"),
                ]
                for worker in ("peerdb-flow-worker", "peerdb-flow-snapshot-worker"):
                    edges.extend(
                        (job, worker, "service_started") for job in ("peerdb-init", cdc)
                    )
                edges.extend(
                    (flow, "peerdb-minio", "service_healthy")
                    for flow in (
                        "peerdb-flow-api",
                        "peerdb-flow-worker",
                        "peerdb-flow-snapshot-worker",
                    )
                )
                for service, dependency, condition in edges:
                    self.assert_gate(services, service, dependency, condition)

    def test_schema_and_mirror_jobs_receive_the_actual_collector_target(self):
        cases = (
            ({}, "default"),
            ({"CH_DATABASE": "analytics_custom"}, "analytics_custom"),
            (
                {"CH_DATABASE": "analytics_custom", "CH25_DATABASE": "native_custom"},
                "native_custom",
            ),
            (
                {
                    "CH_DATABASE": "analytics_custom",
                    "FI_CH_DATABASE": "separate_collector_spans",
                    "FI_CH_URL": "http://ignored-operator-target:8123",
                },
                "separate_collector_spans",
            ),
        )
        for variant in OVERLAYS:
            for overrides, database in cases:
                with self.subTest(variant=variant, overrides=overrides):
                    services = render(variant, overrides=overrides)
                    collector = services["fi-collector"]["environment"]
                    self.assertEqual(collector["FI_CH_DATABASE"], database)
                    jobs = ["peerdb-init"]
                    jobs.extend(
                        self.phase_job(services, phase) for phase in ("native", "cdc")
                    )
                    # Forward the rendered writer target even when it is split;
                    # the shared CLI validator owns rejecting it before writes.
                    for job in jobs:
                        for key in ("FI_CH_DATABASE", "FI_CH_URL"):
                            self.assertEqual(
                                services[job]["environment"].get(key),
                                collector[key],
                                f"{job}: {key}",
                            )

    def test_peerdb_initializer_requires_server_without_sql_endpoint(self):
        for variant in OVERLAYS:
            with self.subTest(variant=variant):
                services = render(
                    variant,
                    overrides={"PEERDB_HOST": "unused-sql-host", "PEERDB_PORT": "9999"},
                )
                job = services["peerdb-init"]
                for key in ("PEERDB_HOST", "PEERDB_PORT"):
                    self.assertTrue(key not in job["environment"], f"obsolete {key}")
                self.assert_gate(
                    services, "peerdb-init", "peerdb-server", "service_started"
                )
                self.assert_gate(
                    services, "peerdb-init", "peerdb-flow-api", "service_healthy"
                )
                for worker in ("peerdb-flow-worker", "peerdb-flow-snapshot-worker"):
                    self.assert_gate(services, "peerdb-init", worker, "service_started")

    def test_flow_api_health_uses_bounded_existing_image_http_probe(self):
        for variant in OVERLAYS:
            with self.subTest(variant=variant):
                health = render(variant)["peerdb-flow-api"].get("healthcheck", {})
                self.assertEqual(
                    health.get("test"),
                    [
                        "CMD",
                        "wget",
                        "-q",
                        "-T",
                        "3",
                        "-Y",
                        "off",
                        "-O",
                        "/dev/null",
                        "http://127.0.0.1:8113/v1/peers/list",
                    ],
                )
                self.assertFalse(health.get("disable", False))
                self.assertEqual(health.get("interval"), "5s")
                self.assertEqual(health.get("timeout"), "5s")
                self.assertEqual(health.get("retries"), 30)
                self.assertEqual(health.get("start_period"), "10s")

    def test_bootstrap_credentials_follow_nondefault_application_users(self):
        for variant in OVERLAYS:
            with self.subTest(variant=variant):
                services = render(
                    variant,
                    overrides={
                        "PG_USER": "custom_source_user",
                        "CH_USERNAME": "custom_ch_user",
                        "CH_PASSWORD": "custom-ch-password",
                    },
                )
                backend = services["backend"]["environment"]
                jobs = [
                    PG_BOOTSTRAP,
                    "peerdb-init",
                    "peerdb-temporal-init",
                    METRICS_BOOTSTRAP,
                ]
                jobs.extend(
                    self.phase_job(services, phase) for phase in ("native", "cdc")
                )
                for job in jobs:
                    env = services[job]["environment"]
                    for primary, fallback in (
                        ("SRC_PG_USER", "PG_USER"),
                        ("SRC_PG_PASSWORD", "PG_PASSWORD"),
                        ("DST_CH_USER", "CH_USERNAME"),
                        ("DST_CH_PASSWORD", "CH_PASSWORD"),
                    ):
                        self.assertTrue(
                            env.get(primary, env.get(fallback)) == backend[fallback],
                            f"{job}: {primary}/{fallback} credential mismatch",
                        )

    def test_every_runtime_gates_cdc_and_index_bootstrap(self):
        for variant in OVERLAYS:
            with self.subTest(variant=variant):
                services = render(variant, full=True)
                cdc = self.phase_job(services, "cdc")
                for runtime in RUNTIMES:
                    for dependency in (cdc, INDEX_BOOTSTRAP, METRICS_BOOTSTRAP):
                        self.assert_gate(
                            services,
                            runtime,
                            dependency,
                            "service_completed_successfully",
                        )

    def test_collector_gates_native_and_postgres_but_consumer_only_index_and_kafka(
        self,
    ):
        for variant in OVERLAYS:
            with self.subTest(variant=variant):
                services = render(variant)
                native = self.phase_job(services, "native")
                for dependency in (native, PG_BOOTSTRAP):
                    self.assert_gate(
                        services,
                        "fi-collector",
                        dependency,
                        "service_completed_successfully",
                    )
                consumer = "fi-property-catalog-consumer"
                self.assertEqual(
                    set(services[consumer]["depends_on"]),
                    {INDEX_BOOTSTRAP, "property-catalog-topic-init"},
                )
                for dependency in services[consumer]["depends_on"]:
                    self.assert_gate(
                        services, consumer, dependency, "service_completed_successfully"
                    )

    def test_runtime_literal_guards_survive_operator_and_split_database_overrides(self):
        for variant in OVERLAYS:
            for overrides in ({}, OPERATOR_OVERRIDES):
                with self.subTest(variant=variant, overrides=bool(overrides)):
                    services = render(variant, full=True, overrides=overrides)
                    for runtime in (*RUNTIMES, "peerdb-temporal-init"):
                        env = services[runtime]["environment"]
                        self.assertEqual(
                            env.get("NO_STARTUP_DB_MUTATIONS"), "true", runtime
                        )
                        self.assertEqual(
                            env.get("FI_SKIP_CH25_MIGRATION"), "1", runtime
                        )

    def test_dev_and_production_new_jobs_are_check_only(self):
        for variant in ("dev", "production"):
            with self.subTest(variant=variant):
                services = render(variant, overrides=OPERATOR_OVERRIDES)
                self.assertIn(PG_BOOTSTRAP, services.keys())
                postgres = services[PG_BOOTSTRAP]
                self.assert_python_job(postgres, ["python", "manage.py"])
                self.assertEqual(
                    argv(postgres),
                    ["python", "manage.py", "migrate", "--check", "--noinput"],
                )
                jobs = [
                    PG_BOOTSTRAP,
                    "peerdb-init",
                    "peerdb-temporal-init",
                    METRICS_BOOTSTRAP,
                    POST_ROLLOUT,
                ]
                jobs.extend(
                    self.phase_job(services, phase) for phase in ("native", "cdc")
                )
                # Production overlay keeps OrgApiKey seal status report-only;
                # sealing runs in the operator post-rollout step (deploy/README.md).
                # Dev distributed overlay fails closed with --status --check.
                post_rollout = services[POST_ROLLOUT]
                self.assert_python_job(
                    post_rollout, ["python", "manage.py", "seal_org_api_keys"]
                )
                expected_post_rollout_argv = (
                    ["python", "manage.py", "seal_org_api_keys", "--status", "--check"]
                    if variant == "dev"
                    else ["python", "manage.py", "seal_org_api_keys", "--status"]
                )
                self.assertEqual(
                    argv(post_rollout),
                    expected_post_rollout_argv,
                )
                self.assertEqual(
                    post_rollout["environment"].get("NO_STARTUP_DB_MUTATIONS"), "true"
                )
                self.assertEqual(
                    post_rollout["environment"].get("STARTUP_DB_MUTATION_MODE"),
                    "disabled",
                )
                peerdb = services["peerdb-init"]
                self.assert_python_job(peerdb, ["python", "-m", PEERDB_SETUP])
                self.assertEqual(
                    argv(peerdb),
                    [
                        "python",
                        "-m",
                        PEERDB_SETUP,
                        "--wait-for-mirrors",
                        "--timeout",
                        "900",
                    ],
                    "retained snapshots must be allowed to finish without CREATE",
                )
                for name in jobs:
                    job = services[name]
                    self.assertNotIn("--apply", argv(job), name)
                    self.assertEqual(job["image"], services["backend"]["image"], name)
                    if variant == "dev":
                        self.assertEqual(job["image"], "futureagi/future-agi:dev")
                        mounts = {
                            mount["target"]: mount for mount in job.get("volumes", [])
                        }
                        self.assertIn("/app/backend", mounts.keys(), name)
                        self.assertEqual(mounts["/app/backend"]["type"], "bind", name)
                        self.assertEqual(
                            mounts["/app/backend"]["source"],
                            str(ROOT / "futureagi"),
                            name,
                        )

    def test_production_upgrade_steps_apply_both_check_only_schema_jobs(self):
        # The overlay only inspects the native and CDC jobs, and this release
        # brings upgrades for both, so the documented upgrade must apply each
        # once (native first) and then re-run the overlay's own check.
        services = render("production", overrides=OPERATOR_OVERRIDES)
        readme = (ROOT / "deploy" / "README.md").read_text(encoding="utf-8")
        heading = "### Upgrading an existing install: ClickHouse CDC upgrades\n"
        section = readme.split(heading, 1)[1].split("\n### ", 1)[0]
        block = section.split("```bash\n", 1)[1].split("```", 1)[0]
        commands = [
            shlex.split(line, comments=True)
            for line in block.replace("\\\n", " ").splitlines()
        ]
        # Without --no-deps each command first repeats the PostgreSQL schema job.
        run = ["$COMPOSE", "run", "--rm", "--no-deps"]
        runs = [command[4:] for command in commands if command[:4] == run]
        applied = []
        for phase in ("native", "cdc"):
            with self.subTest(phase=phase):
                name = self.phase_job(services, phase)
                check = argv({"command": services[name]["command"]})
                self.assertNotIn("--apply", check)
                applies = [
                    index
                    for index, (service, *args) in enumerate(runs)
                    if service == name and "--apply" in args
                ]
                self.assertEqual(len(applies), 1, f"{name} apply step: {runs}")
                (apply,) = applies
                self.assertEqual(
                    [arg for arg in runs[apply][1:] if arg != "--apply"], check
                )
                self.assertIn([name, *check], runs[apply + 1 :], name)
                applied.append(apply)
        self.assertEqual(applied, sorted(applied), "native must apply before CDC")

    def test_production_jobs_and_all_workers_inherit_required_auth_values(self):
        required = (
            "SECRET_KEY",
            "AGENTCC_INTERNAL_API_KEY",
            "AGENTCC_ADMIN_TOKEN",
            "PG_PASSWORD",
            "MINIO_ROOT_PASSWORD",
        )
        services = render("production", full=True, overrides=OPERATOR_OVERRIDES)
        jobs = [
            PG_BOOTSTRAP,
            "peerdb-init",
            "peerdb-temporal-init",
            METRICS_BOOTSTRAP,
            POST_ROLLOUT,
        ]
        jobs.extend(self.phase_job(services, phase) for phase in ("native", "cdc"))
        for name in (*RUNTIMES, *jobs):
            with self.subTest(service=name):
                env = services[name]["environment"]
                self.assertEqual(env.get("ENV_TYPE"), "production")
                for key in required:
                    self.assertEqual(env.get(key), PRODUCTION_ENV[key], key)
        for key in required:
            with self.subTest(missing=key), self.assertRaisesRegex(AssertionError, key):
                render("production", full=True, overrides={key: ""})


# The installers bring up one of two stacks, each with exactly one compose call:
# the distributed stack (docker-compose.distributed.yml) gets a bounded `up --build --wait`;
# the standalone install gets a plain `up -d` whose progress the readiness loop
# reports (the app's first boot runs the migrations). Neither ever retries.
# The distributed `up` runs in bin/lib/startup.sh / startup.ps1 (the runs below
# stand in for it; deploy/tests/test_install_startup_wait.py runs the real
# one): Compose's own wait is the schema migrations' limit
# (INSTALL_MIGRATION_TIMEOUT_SECONDS, 14400 s unless .env sets it) plus the
# 1200 s the rest of the stack has after them.
FULL_UP = "up -d --build --wait --wait-timeout 15600"
# A pinned fi-collector (bin/update's release image, pulled before the start) is
# never rebuilt: every other service with `build:` is built by name first, and
# the stack starts with --no-build.
PINNED_UP = "up -d --no-build --wait --wait-timeout 15600"
DEFAULT_UP = "up -d"
INSTALL_MODES = {
    # mode: (the one compose call, phrases every failure message carries)
    "full": (FULL_UP, ("partial state retained", "no automatic retry")),
    "default": (DEFAULT_UP, ("partial state retained",)),
}


def installer_code(block: str) -> str:
    """The block without comment lines or quoted strings.

    Messages may name a command for the operator to run later (the retired
    RabbitMQ notice suggests `up -d --remove-orphans`); only what the
    installer itself executes is held to the no-replay/no-cleanup contract.
    """
    code = "\n".join(
        line for line in block.splitlines() if not line.lstrip().startswith("#")
    )
    return re.sub(r'"(?:[^"\\]|\\.)*"|\'[^\']*\'', '""', code)


class InstallerStartupContractTests(unittest.TestCase):
    # Execute only the bounded bring-up block with an in-process Compose double.
    # Never run installer preflight, .env writes, builds, daemon calls or cleanup.
    def startup_block(self, name):
        source = (ROOT / "bin" / name).read_text()
        markers = (
            (
                "# ---------------- bring up ----------------",
                "# ---------------- readiness wait ----------------",
            )
            if name == "install"
            else ("# ---- bring up ----", "# ---- readiness wait ----")
        )
        return source.split(markers[0], 1)[1].split(markers[1], 1)[0]

    def test_both_installers_have_one_bounded_up_and_no_replay_or_cleanup(self):
        compose_up = {"install": r"\$DC up\b", "install.ps1": r"Invoke-Compose up\b"}
        # The distributed start, its build flag chosen at runtime (--build, or
        # --no-build for a pinned fi-collector; the runs below pin both). Its
        # one `up` is in bin/lib/startup.sh / startup.ps1, which
        # test_install_startup_wait.py holds to one call. installer_code
        # blanks bash's quoted "$build_flag" and "$migration_timeout".
        bounded_up = {
            "install": r'start_distributed_stack "" "" 1200;',
            "install.ps1": (
                r"Start-DistributedStack -BuildFlag \$buildFlag"
                r" -MigrationTimeout \$migrationTimeout -ReadyTimeout 1200\n"
            ),
        }
        for name in ("install", "install.ps1"):
            with self.subTest(installer=name):
                block = self.startup_block(name)
                code = installer_code(block)
                # One `up` per mode; the runs below prove the branches exclude
                # each other and that each mode makes exactly one call.
                self.assertEqual(len(re.findall(bounded_up[name], code)), 1, code)
                self.assertEqual(len(re.findall(compose_up[name], code)), 1)
                self.assertNotRegex(
                    code, r"\b(?:until|while|for|foreach|sleep|Start-Sleep)\b"
                )
                for forbidden in (
                    "--force-recreate",
                    "--remove-orphans",
                    "--renew-anon-volumes",
                    " down",
                    " restart",
                    " rm",
                ):
                    self.assertNotIn(forbidden, code)
                self.assertIn("partial state retained", block)
                self.assertIn("no automatic retry", block)
        self.assertRegex(
            self.startup_block("install"), r"if ! \$DC up [^\n]+; then\s+die "
        )
        self.assertRegex(
            self.startup_block("install.ps1"),
            r"if \(\$LASTEXITCODE -ne 0\) \{\s+Die ",
        )

    def assert_attempt(self, result, status, mode):
        command, failure_phrases = INSTALL_MODES[mode]
        calls = [
            line for line in result.stdout.splitlines() if line.startswith("COMPOSE:")
        ]
        self.assertEqual(calls, [f"COMPOSE:{command}"], result.stdout + result.stderr)
        self.assertEqual(result.returncode == 0, status == 0, result.stderr)
        self.assertEqual("CONTINUED" in result.stdout, status == 0)
        if status:
            for phrase in failure_phrases:
                self.assertIn(phrase, result.stdout)
            self.assertNotIn("OK:", result.stdout)

    def assert_rabbitmq_notice(self, result, mode):
        # A full-stack upgrade names the retired RabbitMQ container and how to
        # remove it, but removes nothing itself (asserted by assert_attempt:
        # still exactly one compose call). The standalone stack never had one.
        notice = [
            line for line in result.stdout.splitlines() if line.startswith("WARN:")
        ]
        if mode == "full":
            self.assertTrue(any("RabbitMQ" in line for line in notice), result.stdout)
            self.assertTrue(
                any("--remove-orphans" in line for line in notice), result.stdout
            )
        else:
            self.assertEqual(notice, [], result.stdout)

    def run_shell(
        self, mode, status, services="", pinned=False, build=(), with_omega=False
    ):
        preamble = """
set -euo pipefail
compose_status=$1
DISTRIBUTED=$2
PROJECT_SERVICES=$3
collector_pinned=$4
build_services=()
if [[ -n "$5" ]]; then read -r -a build_services <<< "$5"; fi
WITH_OMEGA=$6
project_name=startup-test
DC=mock_compose
mock_compose() { printf 'COMPOSE:%s\\n' "$*"; return "$compose_status"; }
log_only() { :; }
project_has_service() {
  case " $PROJECT_SERVICES " in *" $1 "*) return 0 ;; esac
  return 1
}
step() { :; }
ok() { printf 'OK:%s\\n' "$*"; }
warn() { printf 'WARN:%s\\n' "$*"; }
sleep() { :; }
die() { printf 'FAIL:%s\\n' "$*"; exit 1; }
# bin/install's bounded_env_int with no .env, and bin/lib/startup.sh's
# start_distributed_stack as its one `up`: Compose's wait is both bounds.
bounded_env_int() { BOUNDED_ENV_INT="$2"; }
start_distributed_stack() {
  mock_compose up -d "$1" --wait --wait-timeout "$(( $2 + $3 ))"
}
# bin/lib/omega.sh, for a run that adds Omega and builds its gateway here. After
# omega_keep the run no longer puts .env back.
omega_is_selected() { (( WITH_OMEGA == 1 )); }
omega_builds_gateway() { omega_is_selected; }
omega_keep() { if (( WITH_OMEGA == 1 )); then echo OMEGA_KEPT; fi; }
install_retry_command() { echo ./bin/install --with-omega; }
"""
        return subprocess.run(
            [
                "/bin/bash",
                "--noprofile",
                "--norc",
                "-c",
                preamble + self.startup_block("install") + "\nprintf 'CONTINUED\\n'",
                "startup-test",
                str(status),
                "1" if mode == "full" else "0",
                services,
                "1" if pinned else "0",
                " ".join(build),
                "1" if with_omega else "0",
            ],
            env={"PATH": "/nonexistent"},
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )

    def test_shell_success_failure_and_timeout_never_replay_startup(self):
        for mode in INSTALL_MODES:
            for status in (0, 1, 124):
                with self.subTest(mode=mode, status=status):
                    self.assert_attempt(self.run_shell(mode, status), status, mode)

    def test_shell_retired_rabbitmq_is_named_not_removed(self):
        for mode in INSTALL_MODES:
            with self.subTest(mode=mode):
                result = self.run_shell(mode, 0, services="app rabbitmq")
                self.assert_attempt(result, 0, mode)
                self.assert_rabbitmq_notice(result, mode)

    def test_shell_adding_omega_builds_before_the_settings_stay(self):
        # A build that fails can still put .env back, so nothing is kept before
        # it is done, and `up` is still called once.
        for mode, build in (("full", "build"), ("default", "build omega-gateway")):
            for status in (0, 1):
                with self.subTest(mode=mode, status=status):
                    result = self.run_shell(mode, status, with_omega=True)
                    steps = [
                        line
                        for line in result.stdout.splitlines()
                        if line.startswith(("COMPOSE:", "OMEGA_KEPT"))
                    ]
                    expected = [f"COMPOSE:{build}"]
                    if status == 0:
                        expected += ["OMEGA_KEPT", f"COMPOSE:{INSTALL_MODES[mode][0]}"]
                    self.assertEqual(steps, expected, result.stdout + result.stderr)
                    self.assertEqual(result.returncode == 0, status == 0, result.stderr)
                    self.assertEqual("CONTINUED" in result.stdout, status == 0)
                    if status:
                        self.assertIn(f"{build} failed", result.stdout)

    def run_powershell(self, mode, status, services=(), pinned=False, build=()):
        is_full = "$true" if mode == "full" else "$false"
        service_list = ", ".join(f"'{name}'" for name in services)
        build_list = ", ".join(f"'{name}'" for name in build)
        preamble = f"""
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 3.0
$script:ComposeStatus = {status}
$IsDistributed = {is_full}
$projectServices = @({service_list})
$collectorPinned = {"$true" if pinned else "$false"}
$buildServices = @({build_list})
$projectName = 'startup-test'
$DcText = 'docker compose'
"""
        preamble += """
function Invoke-Compose {
  Write-Output ('COMPOSE:' + ($args -join ' '))
  $global:LASTEXITCODE = $script:ComposeStatus
}
function Step { }
function Append-Log { }
function Ok { Write-Output ('OK:' + ($args -join ' ')) }
function Warn { Write-Output ('WARN:' + ($args -join ' ')) }
function Start-Sleep { }
function Die { Write-Output ('FAIL:' + ($args -join ' ')); exit 1 }
# install.ps1's Get-BoundedEnvInt with no .env, and lib/startup.ps1's
# Start-DistributedStack as its one `up`: Compose's wait is both bounds. It
# returns only the [bool] the installer checks, so it prints with Write-Host.
function Get-BoundedEnvInt { param([string]$Var, [int]$Default, [int]$Min, [int]$Max) $Default }
function Start-DistributedStack {
  param([string]$BuildFlag, [int]$MigrationTimeout, [int]$ReadyTimeout)
  $wait = $MigrationTimeout + $ReadyTimeout
  Write-Host ('COMPOSE:up -d ' + $BuildFlag + ' --wait --wait-timeout ' + $wait)
  return ($script:ComposeStatus -eq 0)
}
"""
        return subprocess.run(
            [
                shutil.which("pwsh"),
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                preamble
                + self.startup_block("install.ps1")
                + "\nWrite-Output 'CONTINUED'",
            ],
            capture_output=True,
            text=True,
            # pwsh can take tens of seconds to start on a loaded CI runner;
            # the script itself finishes at once.
            timeout=60,
            check=False,
        )

    @unittest.skipUnless(
        shutil.which("pwsh"), "pwsh unavailable; static contract still runs"
    )
    def test_powershell_success_failure_and_timeout_never_replay_startup(self):
        for mode in INSTALL_MODES:
            for status in (0, 1, 124):
                with self.subTest(mode=mode, status=status):
                    self.assert_attempt(self.run_powershell(mode, status), status, mode)

    @unittest.skipUnless(
        shutil.which("pwsh"), "pwsh unavailable; static contract still runs"
    )
    def test_powershell_retired_rabbitmq_is_named_not_removed(self):
        for mode in INSTALL_MODES:
            with self.subTest(mode=mode):
                result = self.run_powershell(mode, 0, services=("app", "rabbitmq"))
                self.assert_attempt(result, 0, mode)
                self.assert_rabbitmq_notice(result, mode)

    def assert_pinned_attempts(self, run):
        # A pinned fi-collector: the distributed stack starts once with
        # --no-build; services with `build:` are built by name first, and a
        # failed build stops before anything starts. Standalone is unchanged.
        for status in (0, 1, 124):
            with self.subTest(pinned="no other build", status=status):
                result = run("full", status, pinned=True)
                calls = [
                    line
                    for line in result.stdout.splitlines()
                    if line.startswith("COMPOSE:")
                ]
                self.assertEqual(calls, [f"COMPOSE:{PINNED_UP}"], result.stdout)
                self.assertEqual("CONTINUED" in result.stdout, status == 0)
                if status:
                    self.assertIn("partial state retained", result.stdout)
                    self.assertIn("no automatic retry", result.stdout)
            with self.subTest(pinned="override builds", status=status):
                result = run("full", status, pinned=True, build=("worker", "tool"))
                calls = [
                    line
                    for line in result.stdout.splitlines()
                    if line.startswith("COMPOSE:")
                ]
                expected = ["COMPOSE:build worker tool"]
                if status == 0:
                    expected.append(f"COMPOSE:{PINNED_UP}")
                self.assertEqual(calls, expected, result.stdout + result.stderr)
                self.assertEqual("CONTINUED" in result.stdout, status == 0)
                if status:
                    self.assertIn("build worker tool failed", result.stdout)
            with self.subTest(pinned="standalone", status=status):
                self.assert_attempt(
                    run("default", status, pinned=True), status, "default"
                )

    def test_shell_pinned_collector_is_never_rebuilt(self):
        self.assert_pinned_attempts(self.run_shell)

    @unittest.skipUnless(
        shutil.which("pwsh"), "pwsh unavailable; static contract still runs"
    )
    def test_powershell_pinned_collector_is_never_rebuilt(self):
        self.assert_pinned_attempts(self.run_powershell)


if __name__ == "__main__":
    unittest.main()
