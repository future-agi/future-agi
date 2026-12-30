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
    "TRAJECTDB_API_KEY": "startup-contract-trajectdb-key",
    "TRAJECTDB_OIDC_HS256_SECRET": "startup-contract-oidc-secret",
    "TRAJECTDB_TLS_DIR": "/startup-contract/trajectdb-tls",
    "BASE_URL": "https://api.example.com",
    "FRONTEND_URL": "https://app.example.com",
    "VITE_HOST_API": "https://api.example.com",
}
PG_BOOTSTRAP = "postgres-schema-bootstrap"
STORE = "trajectdb"
STORE_BOOTSTRAP = "trajectdb-bootstrap"
MIRROR = "trajectdb-pg-mirror"
SUCCESS = "service_completed_successfully"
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
OPERATOR_OVERRIDES = {
    "FAST_STARTUP": "true",
    "NO_STARTUP_DB_MUTATIONS": "false",
    "FI_SKIP_TRAJECTDB_MIGRATION": "0",
    "SERVICE_TYPE": "backend",
    "REGISTER_TEMPORAL_SCHEDULES": "false",
    "TRAJECTDB_DATABASE": "analytics_custom",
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

    def test_default_graph_is_complete_and_all_profiles_are_acyclic(self):
        for variant in OVERLAYS:
            for full in (False, True):
                with self.subTest(variant=variant, full=full):
                    services = render(variant, full=full)
                    for name in (STORE, STORE_BOOTSTRAP, MIRROR):
                        self.assertIn(name, services.keys())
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

    def test_the_schema_job_applies_only_in_root_and_e2e(self):
        for variant in OVERLAYS:
            for overrides in ({}, OPERATOR_OVERRIDES):
                with self.subTest(variant=variant, overrides=bool(overrides)):
                    services = render(variant, overrides=overrides)
                    job = services[STORE_BOOTSTRAP]
                    self.assertEqual(job["image"], services["backend"]["image"])
                    self.assertEqual(job.get("restart"), "no")
                    applies = variant in ("root", "e2e")
                    if applies:
                        self.assertEqual(
                            argv(job), ["python", "manage.py", "bootstrap_install"]
                        )
                    else:
                        self.assert_python_job(job, ["python", "-c"])
                        self.assertNotIn("bootstrap_install", " ".join(argv(job)))
                    self.assertEqual(
                        job["environment"].get("NO_STARTUP_DB_MUTATIONS"),
                        "false" if applies else "true",
                    )
                    self.assertEqual(
                        job["environment"].get("FI_SKIP_TRAJECTDB_MIGRATION"), "1"
                    )

    def test_store_schema_and_mirror_start_in_order(self):
        for variant in OVERLAYS:
            with self.subTest(variant=variant):
                services = render(variant)
                for service, dependency, condition in (
                    (STORE_BOOTSTRAP, PG_BOOTSTRAP, SUCCESS),
                    (STORE_BOOTSTRAP, STORE, "service_healthy"),
                    # Its tables exist, and belong to the bootstrap's key, before
                    # the mirror writes to them.
                    (MIRROR, STORE_BOOTSTRAP, SUCCESS),
                    (MIRROR, STORE, "service_healthy"),
                    (MIRROR, "postgres", "service_healthy"),
                    (METRICS_BOOTSTRAP, STORE_BOOTSTRAP, SUCCESS),
                ):
                    self.assert_gate(services, service, dependency, condition)

    def test_nothing_waits_for_the_mirror(self):
        # Its first copy takes as long as the tables are large.
        for variant in OVERLAYS:
            with self.subTest(variant=variant):
                for name, service in render(variant, full=True).items():
                    self.assertNotIn(MIRROR, service.get("depends_on", {}), name)

    def test_metrics_schema_job_applies_only_in_root_and_e2e(self):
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
                # METRICS_ENABLED reaches it from .env like the backend; the E2E
                # stack sets it on the job instead.
                if variant == "e2e":
                    self.assertEqual(job["environment"].get("METRICS_ENABLED"), "1")
                self.assertEqual(job.get("restart"), "no")

    def test_every_store_client_uses_the_same_server_and_database(self):
        for variant in OVERLAYS:
            for overrides, database in (
                ({}, "default"),
                ({"TRAJECTDB_DATABASE": "analytics_custom"}, "analytics_custom"),
            ):
                with self.subTest(variant=variant, database=database):
                    services = render(variant, full=True, overrides=overrides)
                    for name in (*RUNTIMES, STORE_BOOTSTRAP, METRICS_BOOTSTRAP):
                        env = services[name]["environment"]
                        self.assertEqual(env["TRAJECTDB_DATABASE"], database, name)
                    for name in ("fi-collector", "fi-property-catalog-consumer"):
                        env = services[name]["environment"]
                        self.assertEqual(env["FI_TRAJECTDB_DATABASE"], database, name)
                    mirror = services[MIRROR]["environment"]
                    self.assertEqual(mirror["TRAJECTDB_PG_TARGET_DB"], database)
                    urls = {
                        value
                        for service in services.values()
                        for key, value in (service.get("environment") or {}).items()
                        if key
                        in ("TRAJECTDB_URL", "FI_TRAJECTDB_URL", "TRAJECTDB_PG_TARGET_URL")
                    }
                    self.assertEqual(len(urls), 1, urls)

    def test_the_mirror_reads_the_database_the_backend_writes(self):
        for variant in OVERLAYS:
            with self.subTest(variant=variant):
                services = render(
                    variant,
                    overrides={"PG_USER": "custom_user", "PG_PASSWORD": "custom-password"},
                )
                backend = services["backend"]["environment"]
                mirror = services[MIRROR]["environment"]
                self.assertEqual(mirror["TRAJECTDB_PG_USER"], "custom_user")
                for key in ("USER", "PASSWORD", "DB"):
                    self.assertTrue(
                        mirror[f"TRAJECTDB_PG_{key}"] == backend[f"PG_{key}"], key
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
                        "FI_SKIP_TRAJECTDB_MIGRATION": "1",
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

    def test_every_runtime_waits_for_the_schema_jobs(self):
        for variant in OVERLAYS:
            with self.subTest(variant=variant):
                services = render(variant, full=True)
                for runtime in RUNTIMES:
                    for dependency in (STORE_BOOTSTRAP, METRICS_BOOTSTRAP):
                        self.assert_gate(
                            services,
                            runtime,
                            dependency,
                            "service_completed_successfully",
                        )

    def test_collector_and_consumer_wait_for_the_schema_and_the_topics(self):
        for variant in OVERLAYS:
            with self.subTest(variant=variant):
                services = render(variant)
                # The schema job itself waits for the Postgres one.
                self.assert_gate(services, "fi-collector", STORE_BOOTSTRAP, SUCCESS)
                consumer = "fi-property-catalog-consumer"
                self.assertEqual(
                    set(services[consumer]["depends_on"]),
                    {STORE_BOOTSTRAP, "property-catalog-topic-init"},
                )
                for dependency in services[consumer]["depends_on"]:
                    self.assert_gate(
                        services, consumer, dependency, "service_completed_successfully"
                    )

    def test_runtime_literal_guards_survive_operator_overrides(self):
        for variant in OVERLAYS:
            for overrides in ({}, OPERATOR_OVERRIDES):
                with self.subTest(variant=variant, overrides=bool(overrides)):
                    services = render(variant, full=True, overrides=overrides)
                    for runtime in RUNTIMES:
                        env = services[runtime]["environment"]
                        self.assertEqual(
                            env.get("NO_STARTUP_DB_MUTATIONS"), "true", runtime
                        )
                        self.assertEqual(
                            env.get("FI_SKIP_TRAJECTDB_MIGRATION"), "1", runtime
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
                jobs = [PG_BOOTSTRAP, STORE_BOOTSTRAP, METRICS_BOOTSTRAP, POST_ROLLOUT]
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

    def test_production_first_install_applies_each_check_only_job(self):
        # The overlay only compares, so the documented first install must run
        # every schema job once with the operator's authorization, in order, and
        # then the overlay's own check of the store.
        services = render("production", overrides=OPERATOR_OVERRIDES)
        readme = (ROOT / "deploy" / "README.md").read_text(encoding="utf-8")
        section = readme.split(
            "### Performing that initialization (first install)\n", 1
        )[1].split("\n### ", 1)[0]
        block = section.split("```bash\n", 1)[1].split("```", 1)[0]
        runs = [
            command[3:]
            for line in block.replace("\\\n", " ").splitlines()
            if (command := shlex.split(line, comments=True))[:3]
            == ["$COMPOSE", "run", "--rm"]
        ]
        operator = [
            "-e", "SERVICE_TYPE=bootstrap",
            "-e", "STARTUP_DB_MUTATION_MODE=operator",
            "-e", "NO_STARTUP_DB_MUTATIONS=false",
        ]
        self.assertEqual(
            runs,
            [
                [*operator, "--entrypoint", "bash", PG_BOOTSTRAP, "./entrypoint.sh"],
                [
                    *operator,
                    "--entrypoint", "python", STORE_BOOTSTRAP,
                    "manage.py", "bootstrap_install",
                ],
                [STORE_BOOTSTRAP],
                [METRICS_BOOTSTRAP, "--apply"],
            ],
        )
        for name in (PG_BOOTSTRAP, STORE_BOOTSTRAP, METRICS_BOOTSTRAP):
            self.assertIn(name, services)
        # What that second command runs is the root stack's job.
        self.assertEqual(
            argv(render("root")[STORE_BOOTSTRAP]),
            ["python", "manage.py", "bootstrap_install"],
        )

    def test_production_jobs_and_all_workers_inherit_required_auth_values(self):
        required = (
            "SECRET_KEY",
            "AGENTCC_INTERNAL_API_KEY",
            "AGENTCC_ADMIN_TOKEN",
            "PG_PASSWORD",
            "MINIO_ROOT_PASSWORD",
            "TRAJECTDB_API_KEY",
            "TRAJECTDB_OIDC_HS256_SECRET",
        )
        services = render("production", full=True, overrides=OPERATOR_OVERRIDES)
        jobs = [PG_BOOTSTRAP, STORE_BOOTSTRAP, METRICS_BOOTSTRAP, POST_ROLLOUT]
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

    def assert_old_store_notice(self, result, containers):
        # An upgrade from a release before TrajectDB names the volume with the
        # old traces and the guide that moves them, and removes neither.
        notice = "\n".join(
            line for line in result.stdout.splitlines() if line.startswith("WARN:")
        )
        self.assertIn("startup-test_clickhouse-data", notice)
        self.assertIn("docs/MIGRATION_TRAJECTDB.md", notice)
        self.assertTrue((ROOT / "docs/MIGRATION_TRAJECTDB.md").is_file())
        self.assertEqual("--remove-orphans" in notice, containers, notice)

    def run_shell(
        self, mode, status, services="", pinned=False, build=(), old_store=False, wipe=False
    ):
        preamble = f"""
OLD_STORE={int(old_store)}
WIPE_VOLS={int(wipe)}
"""
        preamble += """
docker() {
  if [[ "$*" != "volume inspect startup-test_clickhouse-data" ]]; then
    printf 'DOCKER:%s\\n' "$*"
  fi
  [[ "$OLD_STORE" == 1 ]]
}
set -euo pipefail
compose_status=$1
DISTRIBUTED=$2
PROJECT_SERVICES=$3
collector_pinned=$4
build_services=()
if [[ -n "$5" ]]; then read -r -a build_services <<< "$5"; fi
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

    def test_shell_names_the_old_store_and_leaves_it(self):
        for mode in INSTALL_MODES:
            for services in ("", "clickhouse peerdb-server"):
                with self.subTest(mode=mode, services=services):
                    result = self.run_shell(mode, 0, services=services, old_store=True)
                    self.assert_attempt(result, 0, mode)
                    self.assert_old_store_notice(result, containers=bool(services))
                    self.assertNotIn("DOCKER:", result.stdout)
            with self.subTest(mode=mode, volume="wiped"):
                result = self.run_shell(mode, 0, old_store=True, wipe=True)
                self.assert_attempt(result, 0, mode)
                self.assertNotIn("WARN:", result.stdout)

    def run_powershell(
        self, mode, status, services=(), pinned=False, build=(), old_store=False, wipe=False
    ):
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
$wipe = {"$true" if wipe else "$false"}
$script:OldStoreStatus = {0 if old_store else 1}
"""
        preamble += """
# Only `docker volume inspect` of the old store's volume may be probed here.
function Invoke-Probe {
  param([scriptblock]$Command)
  if ("$Command" -notlike '*docker volume inspect*_clickhouse-data*') {
    Write-Output "DOCKER:$Command"
  }
  $global:LASTEXITCODE = $script:OldStoreStatus
}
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

    @unittest.skipUnless(
        shutil.which("pwsh"), "pwsh unavailable; static contract still runs"
    )
    def test_powershell_names_the_old_store_and_leaves_it(self):
        for mode in INSTALL_MODES:
            for services in ((), ("clickhouse", "peerdb-server")):
                with self.subTest(mode=mode, services=services):
                    result = self.run_powershell(
                        mode, 0, services=services, old_store=True
                    )
                    self.assert_attempt(result, 0, mode)
                    self.assert_old_store_notice(result, containers=bool(services))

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
