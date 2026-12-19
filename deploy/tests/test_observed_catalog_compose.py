"""Deployment contracts. Compose rendering and a fake CH client; no services.

Besides the observed-attribute catalog, this module holds the Distributed
code-executor network contract (CodeExecutorNetworkContractTests), since CI's
Compose contract job runs these files on every Compose change."""

from __future__ import annotations

import json
import os
import re
import shlex
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BOOTSTRAP = ROOT / "futureagi/scripts/property_catalog_oss/bootstrap_clickhouse.sh"
SCHEMA = ROOT / "futureagi/tracer/services/clickhouse/v2/observed_catalog/schema.sql"
PRODUCTION_PINS = {key: "contract-test" for key in (
    "FUTURE_AGI_VERSION", "FRONTEND_VERSION", "FI_COLLECTOR_VERSION",
    "AGENTCC_GATEWAY_VERSION", "SERVING_VERSION", "CODE_EXECUTOR_VERSION",
    "SIMULATION_RUNNER_VERSION",
)}


# The dev overlay carries an unrelated agent-harness sandbox whose credentials
# are declared required, so the overlay cannot be rendered at all without them.
# These contracts are about the catalog's deployment shape, not that service.
DEV_OVERLAY_ENV = {
    "ALK_HOST_WORKSPACE_ROOT": "/compose-contract/workspace",
    "FI_API_KEY": "compose-contract-api-key",
    "FI_SECRET_KEY": "compose-contract-secret-key",
}


def compose(
    *overlays: str,
    base_file: str = "docker-compose.distributed.yml",
    env_file: str = os.devnull,
    **overrides: str,
) -> dict:
    # Do not inherit credentials, .env contents or another running project's
    # transport configuration. 'config' does not contact the Docker daemon.
    env = {key: value for key, value in os.environ.items() if key in ("PATH", "HOME")}
    if "docker-compose.distributed.dev.yml" in overlays:
        env.update(DEV_OVERLAY_ENV)
    env.update(overrides)
    try:
        from .compose_test_tools import compose_command
    except ImportError:
        from compose_test_tools import compose_command
    with tempfile.TemporaryDirectory() as directory:
        command = compose_command()
        if "deploy/docker-compose.production.yml" in overlays:
            selected = Path(directory) / "production.env"
            selected.write_bytes(Path(env_file).read_bytes())
            # The helper takes only an env file its owner alone can open.
            selected.chmod(0o600)
            with selected.open("a") as stream:
                current = env.pop("AGENTCC_ADMIN_TOKEN", "")
                stream.write(f"\nAGENTCC_ADMIN_TOKEN={current}\n")
            env_file = str(selected)
            command = [
                sys.executable, "-I", "deploy/update/production_compose.py", *command
            ]
        args = [*command, "--env-file", env_file, "-f", base_file]
        for overlay in overlays:
            args.extend(["-f", overlay])
        result = subprocess.run(
            [*args, "config", "--format", "json"],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
        )
    if result.returncode:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout)


class ComposeContractTests(unittest.TestCase):
    def test_observed_and_error_feed_topics_remain_separate(self):
        services = compose(ERROR_FEED_KAFKA_TOPIC="error-feed.custom.v1")["services"]
        init = services["property-catalog-topic-init"]
        collector = services["fi-collector"]["environment"]
        self.assertEqual(
            collector["FI_ERROR_FEED_KAFKA_TOPIC"],
            init["environment"]["ERROR_FEED_KAFKA_TOPIC"],
        )
        self.assertEqual(
            collector["FI_OBSERVED_CATALOG_KAFKA_BROKERS"],
            collector["FI_ERROR_FEED_KAFKA_BROKERS"],
        )
        # Execute only shell validation; replace the Kafka CLI with an argv recorder.
        script = (
            init["command"][0]
            .replace("$$", "$")
            .replace("/opt/kafka/bin/kafka-topics.sh", "printf '%s\\n'")
        )
        for override, valid in (
            ({}, True),
            ({"ERROR_FEED_KAFKA_TOPIC": "futureagi.observed-attributes.v1"}, False),
            ({"ERROR_FEED_KAFKA_TOPIC": "bad/topic"}, False),
            ({"ERROR_FEED_KAFKA_TOPIC": ""}, False),
            ({"PROPERTY_CATALOG_KAFKA_PARTITIONS": "0"}, False),
            (
                {
                    "OBSERVED_CATALOG_KAFKA_TOPIC": "futureagi.oss.property-catalog.ordered.v1"
                },
                False,
            ),
        ):
            with self.subTest(override=override):
                result = subprocess.run(
                    ["/bin/sh", "-ec", script],
                    env={**init["environment"], **override},
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(result.returncode, 0 if valid else 64, result.stderr)
                if valid:
                    self.assertEqual(result.stdout.splitlines().count("--create"), 2)
                    self.assertIn("futureagi.observed-attributes.v1\n", result.stdout)
                    self.assertIn("error-feed.custom.v1\n", result.stdout)
                else:
                    self.assertEqual(result.stdout, "")

    def test_collector_receives_explicit_tls_configuration(self):
        tls = {
            "PGSSLMODE": "verify-full",
            "PGSSLROOTCERT": "/run/certs/ca.pem",
            "PGSSLCERT": "/run/certs/client.pem",
            "PGSSLKEY": "/run/certs/client.key",
        }
        for overlays in ((), ("docker-compose.distributed.dev.yml",),
                         ("e2e/stack/docker-compose.e2e.yml",)):
            with self.subTest(overlays=overlays):
                env = compose(*overlays, **tls)["services"]["fi-collector"]["environment"]
                self.assertEqual({key: env[key] for key in tls}, tls)
        default = compose()["services"]["fi-collector"]["environment"]
        self.assertEqual(default["PGSSLMODE"], "prefer")
        self.assertTrue(all(default[key] == "" for key in tls if key != "PGSSLMODE"))

    def test_collector_read_only_root_preserves_writable_spool_in_all_overlays(self):
        production_env = {
            key: "packaging-contract-only"
            for key in (
                "SECRET_KEY",
                "AGENTCC_INTERNAL_API_KEY",
                "AGENTCC_ADMIN_TOKEN",
                "PG_PASSWORD",
                "MINIO_ROOT_PASSWORD",
                "PROPERTY_CATALOG_API_PASSWORD",
                "PROPERTY_CATALOG_CONSUMER_PASSWORD",
            )
        }
        production_env.update(
            **PRODUCTION_PINS,
            BASE_URL="https://api.example.com",
            FRONTEND_URL="http://localhost:3100", VITE_HOST_API="http://localhost:8100",
        )
        for overlays in (
            (),
            ("docker-compose.distributed.dev.yml",),
            ("deploy/docker-compose.production.yml",),
            ("e2e/stack/docker-compose.e2e.yml",),
        ):
            with self.subTest(overlays=overlays):
                services = compose(*overlays, **production_env)["services"]
                self.assertEqual(
                    {name for name, svc in services.items() if svc.get("read_only")},
                    {"fi-collector", "fi-property-catalog-consumer", "code-executor"},
                )
                collector = services["fi-collector"]
                self.assertEqual(
                    collector["environment"]["FI_OBSERVED_CATALOG_MODE"], "kafka"
                )
                for name in ("fi-collector", "fi-property-catalog-consumer"):
                    self.assertNotIn(
                        "user", services[name]
                    )  # Inherit image's nonroot UID.
                mount = next(
                    mount
                    for mount in collector["volumes"]
                    if mount["target"] == "/var/lib/fi-collector"
                )
                self.assertEqual(mount["type"], "volume")
                self.assertEqual(mount["source"], "fi-collector-data")
                self.assertFalse(mount.get("read_only", False))
                self.assertEqual(
                    collector["environment"]["FI_OBSERVED_CATALOG_SPOOL_DIR"],
                    "/var/lib/fi-collector/observed-catalog",
                )
                init = services["property-catalog-runtime-volume-init"]
                self.assertEqual(init["user"], "0:0")
                self.assertIn("chown 65532:65532", " ".join(init["command"]))
                self.assertEqual(
                    collector["depends_on"]["property-catalog-runtime-volume-init"][
                        "condition"
                    ],
                    "service_completed_successfully",
                )
        dockerfile = (ROOT / "fi-collector/Dockerfile").read_text()
        self.assertIn("USER nonroot:nonroot", dockerfile)
        self.assertIn("--chown=65532:65532 /out/data /var/lib/fi-collector", dockerfile)

    def test_cdc_destination_matches_the_native_analytics_database(self):
        for overlays in (
            (),
            ("docker-compose.distributed.dev.yml",),
            ("e2e/stack/docker-compose.e2e.yml",),
        ):
            for database in ("default", "analytics_custom"):
                with self.subTest(overlays=overlays, database=database):
                    services = compose(
                        *overlays,
                        COMPOSE_PROFILES="peerdb",
                        CH_DATABASE=database,
                        CH25_DATABASE="separate_native_spans",
                    )["services"]
                    self.assertEqual(
                        services["peerdb-init"]["environment"]["DST_CH_DB"],
                        services["backend"]["environment"]["CH_DATABASE"],
                    )
                    self.assertEqual(
                        services["clickhouse"]["environment"]["CLICKHOUSE_DB"],
                        database,
                    )

    def test_cdc_setup_uses_fixed_api_initializer_not_legacy_shell(self):
        for overlays in (
            (),
            ("docker-compose.distributed.dev.yml",),
            ("e2e/stack/docker-compose.e2e.yml",),
        ):
            for overrides in (
                {},
                {"CH25_DROP_LEGACY_CDC_CHAIN": "false"},
                {"CH25_DROP_LEGACY_CDC_CHAIN": "true"},
            ):
                with self.subTest(overlays=overlays, overrides=overrides):
                    services = compose(
                        *overlays, COMPOSE_PROFILES="peerdb", **overrides
                    )["services"]
                    self.assertEqual(
                        services["peerdb-init"]["entrypoint"],
                        ["python", "-m", "tracer.services.clickhouse.oss_cdc_setup"],
                    )
                    if "docker-compose.distributed.dev.yml" in overlays:
                        self.assertEqual(
                            services["backend"]["environment"][
                                "NO_STARTUP_DB_MUTATIONS"
                            ],
                            "true",
                        )
                        self.assertEqual(
                            services["backend"]["environment"][
                                "CH25_DROP_LEGACY_CDC_CHAIN"
                            ],
                            "false",
                        )

    def test_new_cdc_mirrors_preserve_nulls_without_an_operator_setting(self):
        for overlays in (
            (),
            ("docker-compose.distributed.dev.yml",),
            ("e2e/stack/docker-compose.e2e.yml",),
        ):
            with self.subTest(overlays=overlays):
                config = compose(
                    *overlays, COMPOSE_PROFILES="peerdb", PEERDB_NULLABLE="false"
                )
                for name in (
                    "peerdb-flow-api",
                    "peerdb-flow-worker",
                    "peerdb-flow-snapshot-worker",
                ):
                    self.assertEqual(
                        config["services"][name]["environment"]["PEERDB_NULLABLE"],
                        "true",
                    )

    def test_default_and_dev_dependencies_are_complete(self):
        for overlays in ((), ("docker-compose.distributed.dev.yml",)):
            with self.subTest(overlays=overlays):
                config = compose(*overlays)
                services = config["services"]
                for retired in (
                    "fi-property-catalog-sequencer",
                    "property-catalog-supervisor",
                    "property-catalog-postgres-bootstrap",
                ):
                    self.assertNotIn(retired, services)
                for service in services.values():
                    for dependency, gate in service.get("depends_on", {}).items():
                        # Only an optional gate (post-rollout-reconcile on the
                        # per-queue workers) may name a service an inactive
                        # profile leaves out.
                        if not gate.get("required", True):
                            continue
                        self.assertIn(dependency, services)
                consumer = services["fi-property-catalog-consumer"]
                self.assertEqual(
                    consumer["entrypoint"],
                    ["/usr/local/bin/fi-property-catalog-consumer"],
                )
                self.assertEqual(consumer["command"], [])
                self.assertIn(
                    "property-catalog-clickhouse-bootstrap", consumer["depends_on"]
                )
                self.assertIn("property-catalog-topic-init", consumer["depends_on"])
                self.assertIn("fi-collector-data", config["volumes"])
                self.assertIn("property-catalog-kafka-data", config["volumes"])
                self.assertNotIn("property-catalog-sequencer-data", config["volumes"])

    def test_property_catalog_kafka_uses_standard_broker_image_and_metadata_healthcheck(
        self,
    ):
        def duration_seconds(value):
            if isinstance(value, (int, float)):
                return value / 1_000_000_000
            total = 0.0
            for amount, unit in re.findall(r"(\d+(?:\.\d+)?)(ns|us|µs|ms|s|m|h)", str(value)):
                scale = {
                    "ns": 1e-9,
                    "us": 1e-6,
                    "µs": 1e-6,
                    "ms": 1e-3,
                    "s": 1.0,
                    "m": 60.0,
                    "h": 3600.0,
                }[unit]
                total += float(amount) * scale
            return total

        services = compose()["services"]
        topic_init_image = services["property-catalog-topic-init"]["image"]
        self.assertNotIn("kafka-native", topic_init_image)
        for name in ("property-catalog-kafka-volume-init", "property-catalog-kafka"):
            with self.subTest(service=name):
                self.assertEqual(services[name]["image"], topic_init_image)
        hc = services["property-catalog-kafka"]["healthcheck"]
        probe = " ".join(hc["test"])
        # The probe runs inside the broker's own CPU limit, so it must not
        # start a JVM: a kafka-topics.sh probe timed out on a ready broker
        # below about 0.22 CPU. A bare port check is not readiness either.
        self.assertEqual(hc["test"][:3], ["CMD", "bash", "-c"])
        self.assertNotIn("/opt/kafka/bin/", probe)
        self.assertNotIn("java", probe)
        self.assertNotIn("nc -z", probe)
        self.assertIn("/dev/tcp/127.0.0.1/9092", probe)
        self.assertGreaterEqual(duration_seconds(hc["timeout"]), 10.0)
        self.assertGreaterEqual(duration_seconds(hc["start_period"]), 30.0)
        self.assertGreaterEqual(hc["retries"], 30)

    def test_property_catalog_kafka_healthcheck_needs_a_metadata_reply(self):
        """Run the rendered probe against a fake broker on a free port."""
        hc = compose()["services"]["property-catalog-kafka"]["healthcheck"]
        # 'config' keeps Compose's $$ escape; the container receives a single $.
        script = hc["test"][3].replace("$$", "$")
        self.assertIn("timeout 10 ", script)
        # A short client timeout keeps the silent-listener case fast.
        script = script.replace("timeout 10 ", "timeout 2 ")

        def metadata_reply(correlation_id: int, brokers: int) -> bytes:
            body = struct.pack(">ii", correlation_id, 0) + struct.pack(">i", brokers)
            for node in range(brokers):
                host = b"property-catalog-kafka"
                body += struct.pack(">ih", node + 1, len(host)) + host
                body += struct.pack(">ih", 9092, -1)
            body += struct.pack(">h", -1) + struct.pack(">ii", 1, 0)
            return struct.pack(">i", len(body)) + body

        def run_probe(reply=None, *, silent=False, listen=True):
            requests = []
            server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server.bind(("127.0.0.1", 0))
            port = server.getsockname()[1]
            stop = threading.Event()

            def serve():
                server.settimeout(5)
                try:
                    conn, _ = server.accept()
                except OSError:
                    return
                with conn:
                    conn.settimeout(5)
                    data = b""
                    while len(data) < 4 or len(data) < 4 + struct.unpack(">i", data[:4])[0]:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        data += chunk
                    requests.append(data)
                    if not silent and reply is not None:
                        conn.sendall(reply)
                    stop.wait(5)

            if listen:
                server.listen(1)
                thread = threading.Thread(target=serve, daemon=True)
                thread.start()
            else:
                server.close()
            try:
                result = subprocess.run(
                    ["bash", "-c", script.replace("127.0.0.1/9092", f"127.0.0.1/{port}")],
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
            finally:
                stop.set()
                if listen:
                    thread.join(10)
                    server.close()
            return result.returncode, requests

        rc, requests = run_probe(metadata_reply(0x2A, 1))
        self.assertEqual(rc, 0)
        self.assertEqual(len(requests), 1)
        size, api_key, api_version, correlation_id = struct.unpack(">ihhi", requests[0][:12])
        self.assertEqual(size, len(requests[0]) - 4)
        self.assertEqual((api_key, correlation_id), (3, 0x2A))
        # Metadata v4 is the oldest version Kafka 4.x still serves (KIP-896)
        # and is not a flexible version, so the fixed byte layout holds.
        self.assertEqual(api_version, 4)
        client_len = struct.unpack(">h", requests[0][12:14])[0]
        topics, allow_create = struct.unpack(">ib", requests[0][14 + client_len:])
        self.assertEqual((topics, allow_create), (0, 0))

        for label, kwargs in (
            ("no live broker", {"reply": metadata_reply(0x2A, 0)}),
            ("wrong correlation id", {"reply": metadata_reply(7, 1)}),
            ("short reply", {"reply": metadata_reply(0x2A, 1)[:10]}),
            ("accepts but never answers", {"reply": None, "silent": True}),
            ("nothing listening", {"listen": False}),
        ):
            with self.subTest(case=label):
                rc, _ = run_probe(**kwargs)
                self.assertNotEqual(rc, 0)

    def test_old_topic_overrides_do_not_change_observation_namespace(self):
        config = compose(
            PROPERTY_CATALOG_KAFKA_TOPIC="old-ordered",
            PROPERTY_CATALOG_CANDIDATE_KAFKA_TOPIC="old-candidates",
            PROPERTY_CATALOG_ORDERED_KAFKA_TOPIC="old-ordered",
            PROPERTY_CATALOG_KAFKA_CONSUMER_GROUP="old-group",
        )
        services = config["services"]
        topic = services["property-catalog-topic-init"]["environment"][
            "OBSERVED_CATALOG_KAFKA_TOPIC"
        ]
        self.assertEqual(topic, "futureagi.observed-attributes.v1")
        for name in ("fi-collector", "fi-property-catalog-consumer"):
            values = list(services[name]["environment"].values())
            self.assertIn(topic, values)
            self.assertFalse(
                {"old-ordered", "old-candidates", "old-group"} & set(values)
            )
            self.assertFalse(
                any(
                    word in key
                    for key in services[name]["environment"]
                    for word in ("EPOCH", "REVISION", "PROJECTION", "LEDGER", "DEV_ACK")
                )
            )

    def test_consumer_retention_follows_the_topic_retention(self):
        for override, expected in (
            ({}, "259200000"),
            ({"PROPERTY_CATALOG_KAFKA_RETENTION_MS": "86400000"}, "86400000"),
        ):
            with self.subTest(override=override):
                services = compose(**override)["services"]
                consumer = services["fi-property-catalog-consumer"]["environment"]
                init = services["property-catalog-topic-init"]["environment"]
                self.assertEqual(
                    consumer["FI_OBSERVED_CATALOG_KAFKA_RETENTION_MS"], expected
                )
                self.assertEqual(init["PROPERTY_CATALOG_KAFKA_RETENTION_MS"], expected)

    def test_explicit_new_topic_and_group_are_wired_without_environment_labels(self):
        config = compose(
            OBSERVED_CATALOG_KAFKA_TOPIC="customer.observed-attributes.v1",
            OBSERVED_CATALOG_KAFKA_GROUP="customer.observed-consumer.v1",
        )
        services = config["services"]
        for name in ("fi-collector", "fi-property-catalog-consumer"):
            self.assertEqual(
                services[name]["environment"]["FI_OBSERVED_CATALOG_KAFKA_TOPIC"],
                "customer.observed-attributes.v1",
            )
        self.assertEqual(
            services["fi-property-catalog-consumer"]["environment"][
                "FI_OBSERVED_CATALOG_KAFKA_GROUP"
            ],
            "customer.observed-consumer.v1",
        )
        self.assertEqual(
            services["property-catalog-topic-init"]["environment"][
                "OBSERVED_CATALOG_KAFKA_TOPIC"
            ],
            "customer.observed-attributes.v1",
        )

    def test_bootstrap_and_reader_share_isolated_database_and_credentials(self):
        config = compose(PROPERTY_CATALOG_DATABASE="attributes_custom")
        services = config["services"]
        bootstrap = services["property-catalog-clickhouse-bootstrap"]
        reader = services["backend"]["environment"]
        self.assertEqual(reader["PROPERTY_CATALOG_DATABASE"], "attributes_custom")
        self.assertEqual(
            bootstrap["environment"]["PROPERTY_CATALOG_DATABASE"], "attributes_custom"
        )
        self.assertEqual(
            reader["PROPERTY_CATALOG_CH_PASSWORD"],
            bootstrap["environment"]["PROPERTY_CATALOG_API_PASSWORD"],
        )
        mounts = {mount["target"]: mount for mount in bootstrap["volumes"]}
        self.assertTrue(mounts["/observed-catalog"]["read_only"])
        self.assertEqual(Path(mounts["/observed-catalog"]["source"]), SCHEMA.parent)
        self.assertNotIn("/property-catalog-schema", mounts)

    def test_e2e_uses_one_collector_image_and_separate_kafka_port(self):
        config = compose(
            "e2e/stack/docker-compose.e2e.yml",
            E2E_FI_COLLECTOR_VERSION="contract-test",
            PROPERTY_CATALOG_KAFKA_PORT="29093",
        )
        services = config["services"]
        self.assertEqual(
            services["fi-collector"]["image"], "futureagi/fi-collector:contract-test"
        )
        self.assertEqual(
            services["fi-collector"]["image"],
            services["fi-property-catalog-consumer"]["image"],
        )
        self.assertEqual(
            str(services["property-catalog-kafka"]["ports"][0]["published"]), "29093"
        )
        self.assertIn(
            "PROPERTY_CATALOG_KAFKA_PORT=29093",
            (ROOT / "e2e/stack/e2e.env").read_text(),
        )
        runner = (ROOT / "bin/e2e").read_text()
        self.assertIn(
            "fi-property-catalog-consumer",
            runner.split("SERVICES=(", 1)[1].split(")", 1)[0],
        )

    def test_e2e_manages_exact_aggregation_and_sql_workers_without_other_worker_profiles(self):
        # Parse only the literal list; never execute the harness or Compose.
        runner = (ROOT / "bin/e2e").read_text()
        services = shlex.split(
            runner.split("SERVICES=(", 1)[1].split(")", 1)[0], comments=True
        )
        self.assertEqual(
            services,
            [
                "frontend",
                "backend",
                "worker",
                "worker-reading",
                "worker-exact-aggregation",
                "worker-sql-workbench",
                "code-executor",
                "link-canary",
                "link-worker-canary",
                "postgres",
                "clickhouse",
                "redis",
                "minio",
                "temporal",
                "agentcc-gateway",
                "fi-collector",
                "fi-property-catalog-consumer",
                "mock-llm",
                "mock-slack",
                "mock-daytona",
                "mock-google",
                "skills-fakes",
                "peerdb-server",
                "peerdb-flow-worker",
                "peerdb-flow-snapshot-worker",
                "peerdb-minio",
                # Attachment playback (OBS-E2E-066): the S3 double and the
                # https media origin are managed Distributed services too.
                "attachments-s3",
                "attachments-origin",
            ],
        )
        self.assertIn(
            'up)      "${COMPOSE[@]}" up -d --wait --wait-timeout 1200 "${SERVICES[@]}"',
            runner,
        )

    def test_e2e_metric_log_merges_fit_the_bounded_clickhouse(self):
        config_path = ROOT / "e2e/stack/clickhouse-metric-log.xml"
        target = "/etc/clickhouse-server/config.d/e2e-metric-log.xml"
        service = compose("e2e/stack/docker-compose.e2e.yml")["services"]["clickhouse"]
        self.assertEqual(int(service["mem_limit"]), 3 * 1024**3)
        mount = next((v for v in service["volumes"] if v["target"] == target), None)
        self.assertIsNotNone(mount)
        self.assertEqual(mount["source"], str(config_path))
        self.assertTrue(mount["read_only"])
        # Restrict the override to log-table layout: retain telemetry, budgets,
        # source tables and their storage policy. This is not a query-limit fix.
        root = ET.parse(config_path).getroot()
        self.assertEqual(root.tag, "clickhouse")
        self.assertEqual([child.tag for child in root], ["metric_log"])
        metric_log = root.find("metric_log")
        self.assertEqual(metric_log.attrib, {})
        self.assertEqual([child.tag for child in metric_log], ["settings"])
        settings = dict(
            tuple(part.strip() for part in item.split("=", 1))
            for item in metric_log.findtext("settings").split(",")
        )
        self.assertEqual(
            settings,
            {
                "index_granularity": "8192",
                "min_bytes_for_wide_part": "134217728",
                "vertical_merge_algorithm_min_bytes_to_activate": "134217728",
            },
        )
        # SystemLog compares formatted CREATE definitions, including order.
        self.assertEqual(
            list(settings),
            [
                "index_granularity",
                "min_bytes_for_wide_part",
                "vertical_merge_algorithm_min_bytes_to_activate",
            ],
        )
        for overlays in ((), ("docker-compose.distributed.dev.yml",)):
            other = compose(*overlays)["services"]["clickhouse"]
            self.assertNotIn(target, [v["target"] for v in other["volumes"]])

    def test_e2e_temporal_leaves_postgres_capacity_for_api_and_cdc(self):
        settings = {
            "SQL_MAX_CONNS": "5",
            "SQL_MAX_IDLE_CONNS": "2",
            "SQL_VIS_MAX_CONNS": "2",
            "SQL_VIS_MAX_IDLE_CONNS": "1",
        }
        runtime = compose("e2e/stack/docker-compose.e2e.yml")["services"]
        for name, value in settings.items():
            self.assertEqual(runtime["temporal"]["environment"].get(name), value)
        # This local qualification budget must not silently tune deployments.
        base = compose()["services"]["temporal"]["environment"]
        self.assertTrue(settings.keys().isdisjoint(base))

    def test_hosted_simulator_google_credentials_fall_back_to_worker_values(self):
        # Synthetic host paths only; 'config' never reads the files.
        key_target = "/app/backend/Hosted_Simulator_Creds.json"
        worker_target = "/app/backend/Vertex_AI_Creds.json"
        worker_key = "/compose-contract/google/worker.json"
        simulator_key = "/compose-contract/google/simulator.json"
        worker = {
            "GOOGLE_APPLICATION_CREDENTIALS": worker_key,
            "GOOGLE_CLOUD_PROJECT": "compose-contract-worker-project",
        }
        explicit = {
            "HOSTED_SIMULATOR_GOOGLE_APPLICATION_CREDENTIALS": simulator_key,
            "HOSTED_SIMULATOR_GOOGLE_CLOUD_PROJECT": "compose-contract-simulator-project",
            "HOSTED_SIMULATOR_GOOGLE_CLOUD_LOCATION": "europe-west4",
        }
        # (case, overrides, simulator mount source, project, location, worker mount source)
        for name, overrides, source, project, location, worker_source in (
            ("fallback", worker, worker_key,
             "compose-contract-worker-project", "global", worker_key),
            # Worker values are set too, so 'explicit wins' cannot pass by fallback.
            ("explicit", {**worker, **explicit}, simulator_key,
             "compose-contract-simulator-project", "europe-west4", worker_key),
            ("unset", {}, "/dev/null", "", "global", "/dev/null"),
        ):
            with self.subTest(case=name):
                runner = compose(COMPOSE_PROFILES="workers", **overrides)["services"][
                    "worker-simulation-runner"
                ]
                env = runner["environment"]
                # The child always gets the in-container path, never the host path.
                self.assertEqual(
                    env["HOSTED_SIMULATOR_GOOGLE_APPLICATION_CREDENTIALS"], key_target
                )
                self.assertEqual(env["HOSTED_SIMULATOR_GOOGLE_CLOUD_PROJECT"], project)
                self.assertEqual(
                    env["HOSTED_SIMULATOR_GOOGLE_CLOUD_LOCATION"], location
                )
                mounts = {mount["target"]: mount for mount in runner["volumes"]}
                for target, expected in (
                    (key_target, source),
                    (worker_target, worker_source),
                ):
                    mount = mounts[target]
                    self.assertEqual(mount["type"], "bind")
                    self.assertEqual(mount["source"], expected)
                    self.assertTrue(mount["read_only"])


class ProductionCatalogContractTests(unittest.TestCase):
    def setUp(self):
        self.env = {
            key: "production-contract-only"
            for key in (
                "SECRET_KEY",
                "AGENTCC_INTERNAL_API_KEY",
                "AGENTCC_ADMIN_TOKEN",
                "PG_PASSWORD",
                "MINIO_ROOT_PASSWORD",
            )
        }
        # Distinct synthetic inputs, including characters needing shell/SQL care.
        self.env.update(
            **PRODUCTION_PINS,
            FRONTEND_URL="https://app.example.com",
            BASE_URL="https://app.example.com/api",
            VITE_HOST_API="/api",
            PROPERTY_CATALOG_API_PASSWORD="reader '\"\\$${not_an_env}\n\t ü",
            PROPERTY_CATALOG_CONSUMER_PASSWORD="writer '\"\\$${not_an_env}\n\t ø",
            COMPOSE_PROFILES="full",
        )

    def test_production_requires_public_api_url(self):
        env = self.env.copy()
        url = env.pop("BASE_URL")
        overlay = "deploy/docker-compose.production.yml"
        for missing in ({}, {"BASE_URL": ""}):
            with self.subTest(missing=missing), self.assertRaisesRegex(AssertionError, "BASE_URL"):
                compose(overlay, **env, **missing)

        services = compose(overlay, BASE_URL=url, **env)["services"]
        workers = [name for name in services if name.startswith("worker")]
        bootstrap_jobs = [
            "postgres-schema-bootstrap",
            "clickhouse-native-bootstrap",
            "clickhouse-cdc-bootstrap",
            "metrics-schema-bootstrap",
            "peerdb-init",
            "peerdb-temporal-init",
            "post-rollout-reconcile",
        ]
        apps = ["backend", "serving", "agentcc-gateway"]
        for name in [*apps, *workers, *bootstrap_jobs]:
            self.assertEqual(services[name]["environment"].get("BASE_URL"), url, name)

    def test_all_production_application_images_require_explicit_pins(self):
        for key in PRODUCTION_PINS:
            for empty in (False, True):
                with self.subTest(key=key, empty=empty):
                    env = {k: v for k, v in self.env.items() if k != key}
                    if empty:
                        env[key] = ""
                    with self.assertRaisesRegex(AssertionError, key):
                        compose("deploy/docker-compose.production.yml", **env)

    def test_all_production_workers_use_production_settings_and_pinned_images(self):
        env = dict(self.env, COMPOSE_PROFILES="*")
        services = compose("deploy/docker-compose.production.yml", **env)["services"]
        self.assertIn("worker-sql-workbench", services)
        for name, service in services.items():
            if name.startswith("worker"):
                with self.subTest(service=name):
                    self.assertEqual(service["environment"]["ENV_TYPE"], "production")
                    self.assertEqual(service["restart"], "always")
                    self.assertTrue(service["image"].endswith(":contract-test"), service["image"])
                    repository = service["image"].rpartition(":")[0]
                    self.assertIn(repository, ("futureagi/future-agi", "futureagi/future-agi-simulation-runner"),
                                  service["image"])
                    self.assertNotIn("build", service)

    def test_production_pins_cover_bootstrap_and_specialized_workers(self):
        services = compose("deploy/docker-compose.production.yml", **self.env)["services"]
        expected = {
            "frontend": "futureagi/frontend:contract-test",
            "agentcc-gateway": "futureagi/agentcc-gateway:contract-test",
            "serving": "futureagi/serving:contract-test",
            "code-executor": "futureagi/code-executor:contract-test",
            "worker-simulation-runner": "futureagi/future-agi-simulation-runner:contract-test",
        }
        for name in ("backend", "postgres-schema-bootstrap", "clickhouse-native-bootstrap",
                     "clickhouse-cdc-bootstrap", "metrics-schema-bootstrap", "peerdb-init",
                     "peerdb-temporal-init", "post-rollout-reconcile"):
            expected[name] = "futureagi/future-agi:contract-test"
        for name in services:
            if name.startswith("worker") and name != "worker-simulation-runner":
                expected[name] = "futureagi/future-agi:contract-test"
        for name, image in expected.items():
            self.assertEqual(services[name]["image"], image, name)
        # Requiring production pins must not change root local defaults: the release this checkout ships.
        release = "v" + json.loads((ROOT / ".release-please-manifest.json").read_text())["."]
        root = compose()["services"]
        self.assertEqual(root["backend"]["image"], f"futureagi/future-agi:{release}")
        self.assertEqual(root["frontend"]["image"], f"futureagi/frontend:{release}")

    def test_production_requires_explicit_collector_image_and_removes_source_build(self):
        services = compose("deploy/docker-compose.production.yml", **self.env)["services"]
        for name in ("fi-collector", "fi-property-catalog-consumer"):
            self.assertEqual(services[name]["image"], "futureagi/fi-collector:contract-test")
            self.assertFalse(services[name].get("build"))
        for value in (None, ""):
            env = {k: v for k, v in self.env.items() if k != "FI_COLLECTOR_VERSION"}
            if value is not None:
                env["FI_COLLECTOR_VERSION"] = value
            with self.assertRaisesRegex(AssertionError, "FI_COLLECTOR_VERSION"):
                compose("deploy/docker-compose.production.yml", **env)

    def test_production_bootstrap_remains_check_only(self):
        services = compose("deploy/docker-compose.production.yml", **self.env)["services"]
        expected = {
            "postgres-schema-bootstrap": ["manage.py", "migrate", "--check", "--noinput"],
            "property-catalog-clickhouse-bootstrap": ["--check"],
            "clickhouse-native-bootstrap": ["--phase", "native"],
            "peerdb-temporal-init": [],
            "peerdb-init": ["--wait-for-mirrors", "--timeout", "900"],
            "clickhouse-cdc-bootstrap": ["--phase", "cdc", "--wait-for-mirrors", "--timeout", "900"],
            "metrics-schema-bootstrap": ["--check", "--advisory"],
            # Reports seal status; the post-rollout step is an operator step.
            "post-rollout-reconcile": ["--status", "--check"],
        }
        for name, command in expected.items():
            self.assertEqual(services[name]["command"], command)
        self.assertEqual(services["post-rollout-reconcile"]["entrypoint"],
                         ["python", "manage.py", "seal_org_api_keys"])
        self.assertEqual(services["post-rollout-reconcile"]["environment"]["STARTUP_DB_MUTATION_MODE"], "disabled")
        for name in ("postgres-schema-bootstrap", "backend", "worker", "worker-exact-aggregation",
                     "post-rollout-reconcile"):
            self.assertEqual(services[name]["environment"]["NO_STARTUP_DB_MUTATIONS"], "true")

    def test_blank_simulate_cutoff_in_the_env_file_reaches_the_app(self):
        key = "RESTRICT_SIMULATE_TO_ENVIRONMENTS_CUTOFF"
        for line, expected in (("", "2026-10-28T00:00:00Z"), (f"{key}=\n", "")):
            with self.subTest(line=line), tempfile.NamedTemporaryFile("w") as env_file:
                env_file.write(line)
                env_file.flush()
                services = compose(
                    "deploy/docker-compose.production.yml",
                    env_file=env_file.name,
                    **self.env,
                )["services"]
                for name in ("backend", "worker", "serving"):
                    self.assertEqual(
                        services[name]["environment"].get(key), expected, name
                    )

    def test_live_and_backfill_services_share_default_and_overridden_extraction_limits(self):
        for overlays in ((), ("deploy/docker-compose.production.yml",)):
            for values in (("128", "256"), ("512", "1024")):
                overrides = {} if values == ("128", "256") else {
                    "FI_OBSERVED_CATALOG_MAX_KEYS_PER_SPAN": values[0],
                    "FI_OBSERVED_CATALOG_MAX_ARRAY_MEMBERS_PER_SPAN": values[1],
                }
                services = compose(*overlays, **self.env, **overrides)["services"]
                for name in ("fi-collector", "fi-property-catalog-consumer"):
                    env = services[name]["environment"]
                    self.assertEqual(env.get("FI_OBSERVED_CATALOG_MAX_KEYS_PER_SPAN"), values[0])
                    self.assertEqual(env.get("FI_OBSERVED_CATALOG_MAX_ARRAY_MEMBERS_PER_SPAN"), values[1])

    def test_production_checks_with_reader_and_preserves_database_scope(self):
        for database in ("property_catalog", "customer_observations"):
            with self.subTest(database=database):
                services = compose(
                    "deploy/docker-compose.production.yml",
                    **self.env,
                    PROPERTY_CATALOG_DATABASE=database,
                    FI_CH_DATABASE="separate_source_spans",
                )["services"]
                bootstrap = services["property-catalog-clickhouse-bootstrap"]
                self.assertEqual(bootstrap.get("command"), ["--check"])
                self.assertEqual(
                    bootstrap["entrypoint"],
                    ["/bin/sh", "/bootstrap/bootstrap_clickhouse.sh"],
                )
                env = bootstrap["environment"]
                self.assertEqual(env["CLICKHOUSE_USER"], "observed_catalog_reader")
                self.assertEqual(env["PROPERTY_CATALOG_DATABASE"], database)
                self.assertEqual(
                    env["PROPERTY_CATALOG_SOURCE_DATABASE"], "separate_source_spans"
                )
                # Compose config escapes dollars for a reusable manifest, even
                # in JSON. Never print credentials in failure artifacts.
                reader = self.env["PROPERTY_CATALOG_API_PASSWORD"].replace("$", "$$")
                writer = self.env["PROPERTY_CATALOG_CONSUMER_PASSWORD"].replace(
                    "$", "$$"
                )
                self.assertTrue(env["CLICKHOUSE_PASSWORD"] == reader)
                self.assertTrue(env["PROPERTY_CATALOG_API_PASSWORD"] == reader)
                self.assertTrue(env["PROPERTY_CATALOG_CONSUMER_PASSWORD"] == writer)
                consumer = services["fi-property-catalog-consumer"]["environment"]
                self.assertEqual(
                    consumer["FI_OBSERVED_CATALOG_CH_USERNAME"],
                    "observed_catalog_writer",
                )
                self.assertTrue(consumer["FI_OBSERVED_CATALOG_CH_PASSWORD"] == writer)
                self.assertEqual(consumer["FI_OBSERVED_CATALOG_CH_DATABASE"], database)
                runtimes = {
                    name
                    for name in services
                    if name == "backend" or name.startswith("worker")
                }
                self.assertIn("worker-sql-workbench", runtimes)
                self.assertEqual(len(runtimes), 11)
                for name in sorted(runtimes):
                    with self.subTest(runtime=name):
                        runtime = services[name]["environment"]
                        self.assertEqual(
                            runtime["PROPERTY_CATALOG_CH_USER"],
                            "observed_catalog_reader",
                        )
                        self.assertTrue(
                            runtime["PROPERTY_CATALOG_CH_PASSWORD"] == reader
                        )
                        self.assertEqual(runtime["PROPERTY_CATALOG_DATABASE"], database)

    def assert_required_password(self, name, *, empty):
        env = dict(self.env)
        if empty:
            env[name] = ""
        else:
            del env[name]
        with self.assertRaisesRegex(AssertionError, name):
            compose("deploy/docker-compose.production.yml", **env)

    def test_production_rejects_missing_api_password(self):
        self.assert_required_password("PROPERTY_CATALOG_API_PASSWORD", empty=False)

    def test_production_rejects_empty_api_password(self):
        self.assert_required_password("PROPERTY_CATALOG_API_PASSWORD", empty=True)

    def test_production_rejects_missing_consumer_password(self):
        self.assert_required_password("PROPERTY_CATALOG_CONSUMER_PASSWORD", empty=False)

    def test_production_rejects_empty_consumer_password(self):
        self.assert_required_password("PROPERTY_CATALOG_CONSUMER_PASSWORD", empty=True)

    def test_local_bootstrap_keeps_no_argument_provisioning_defaults(self):
        services = compose()["services"]
        bootstrap = services["property-catalog-clickhouse-bootstrap"]
        self.assertFalse(bootstrap.get("command"))
        env = bootstrap["environment"]
        # ClickHouse's default user provisions the index's users, with the
        # password ClickHouse itself is given.
        self.assertNotIn("CLICKHOUSE_USER", env)
        self.assertEqual(env["CLICKHOUSE_PASSWORD"], "")
        for password in ("generated-ch-password", "with $dollar"):
            with self.subTest(password=password):
                services = compose(CH_PASSWORD=password)["services"]
                bootstrap = services["property-catalog-clickhouse-bootstrap"]
                given = bootstrap["environment"]["CLICKHOUSE_PASSWORD"]
                clickhouse = services["clickhouse"]["environment"]
                # Compose config escapes dollars; never print credentials.
                self.assertTrue(given == password.replace("$", "$$"))
                self.assertTrue(given == clickhouse["CLICKHOUSE_PASSWORD"])
        for name, value in (
            ("PROPERTY_CATALOG_API_PASSWORD", "oss-observed-reader-local-only"),
            ("PROPERTY_CATALOG_CONSUMER_PASSWORD", "oss-observed-writer-local-only"),
        ):
            self.assertTrue(env[name] == value)


class ReceiverAdminTokenGuardTests(unittest.TestCase):
    """Compose itself stops the backend and gateway without the admin token."""

    OVERLAY = ROOT / "deploy/docker-compose.production.yml"
    GUARD = 'x-admin-token-required: "${AGENTCC_ADMIN_TOKEN:?'
    MESSAGE = "the backend and gateway need the admin token"
    WORKER_GUARD = (
        "        AGENTCC_ADMIN_TOKEN: ${AGENTCC_ADMIN_TOKEN:?must be set for production}\n"
    )

    def test_receivers_use_the_required_form_for_the_current_token(self):
        overlay = self.OVERLAY.read_text()
        for name in ("backend", "agentcc-gateway"):
            with self.subTest(service=name):
                block = overlay.split(f"\n  {name}:\n", 1)[1].split("\n\n", 1)[0]
                self.assertIn(self.GUARD, block)

    def render(self, token: str) -> subprocess.CompletedProcess:
        """`config` as bin/update runs it: raw Compose over the projection,
        without the helper's own checks. In a copy of the overlay the workers'
        guard is relaxed, so only the receivers' guards can stop the render."""
        # compose_test_tools puts the checkout on sys.path for deploy.update.
        try:
            from .compose_test_tools import compose_command
        except ImportError:
            from compose_test_tools import compose_command
        from deploy.update.admin_tokens import admin_environment

        command = compose_command()

        overlay = self.OVERLAY.read_text()
        self.assertEqual(overlay.count(self.WORKER_GUARD), 1)
        relaxed = overlay.replace(
            self.WORKER_GUARD, "        AGENTCC_ADMIN_TOKEN: ${AGENTCC_ADMIN_TOKEN:-}\n"
        )
        values = {
            **PRODUCTION_PINS,
            "SECRET_KEY": "guard-contract-secret",
            "AGENTCC_INTERNAL_API_KEY": "guard-contract-internal-key",
            "AGENTCC_ADMIN_TOKEN": token,
            "PG_PASSWORD": "guard-contract-pg-password",
            "MINIO_ROOT_PASSWORD": "guard-contract-minio-password",
            "PROPERTY_CATALOG_API_PASSWORD": "guard-contract-reader",
            "PROPERTY_CATALOG_CONSUMER_PASSWORD": "guard-contract-writer",
            "BASE_URL": "https://api.example.com",
            "FRONTEND_URL": "https://app.example.com",
            "VITE_HOST_API": "https://api.example.com",
        }
        base = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME")}
        with tempfile.TemporaryDirectory() as directory:
            selected = Path(directory) / "production.env"
            selected.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
            selected.chmod(0o600)
            copy = Path(directory) / "production.yml"
            copy.write_text(relaxed)
            with admin_environment(selected, base) as env:
                return subprocess.run(
                    [*command, "--env-file", str(selected),
                     "-f", "docker-compose.distributed.yml", "-f", str(copy),
                     "config", "--format", "json"],
                    cwd=ROOT, env=env, text=True, capture_output=True, timeout=60,
                )

    def test_compose_stops_the_receivers_without_the_current_token(self):
        result = self.render("")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("AGENTCC_ADMIN_TOKEN", result.stderr)
        self.assertIn(self.MESSAGE, result.stderr)

    def test_compose_renders_the_receivers_with_the_current_token(self):
        result = self.render("guard-contract-admin-token")
        self.assertEqual(result.returncode, 0, result.stderr)


def service_networks(service: dict) -> set[str]:
    """Networks a rendered service joins; one that lists none is on default."""
    return set(service.get("networks") or {"default": None})


class CodeExecutorNetworkContractTests(unittest.TestCase):
    """code-executor shares a network only with the services that call it."""

    # Services that must never share a network with the executor.
    INFRASTRUCTURE = (
        "temporal", "peerdb-temporal", "postgres", "clickhouse", "redis",
        "minio", "peerdb-catalog", "peerdb-minio", "property-catalog-kafka",
        "agentcc-gateway", "fi-collector",
    )

    def production_env(self) -> dict:
        env = {
            key: "network-contract-only"
            for key in (
                "SECRET_KEY",
                "AGENTCC_INTERNAL_API_KEY",
                "AGENTCC_ADMIN_TOKEN",
                "PG_PASSWORD",
                "MINIO_ROOT_PASSWORD",
                "PROPERTY_CATALOG_API_PASSWORD",
                "PROPERTY_CATALOG_CONSUMER_PASSWORD",
            )
        }
        env.update(
            **PRODUCTION_PINS,
            BASE_URL="https://api.example.com",
            FRONTEND_URL="https://app.example.com",
            VITE_HOST_API="https://api.example.com",
        )
        return env

    @staticmethod
    def callers(services: dict) -> set[str]:
        return {
            name
            for name, service in services.items()
            if name == "backend"
            or (service.get("environment") or {}).get("SERVICE_TYPE")
            == "temporal-worker"
        }

    def test_only_the_api_and_workers_share_the_executor_network(self):
        for overlays, env in (
            ((), {}),
            (("docker-compose.distributed.dev.yml",), {}),
            (("deploy/docker-compose.production.yml",), self.production_env()),
        ):
            with self.subTest(overlays=overlays):
                config = compose(*overlays, COMPOSE_PROFILES="all", **env)
                services = config["services"]
                executor = service_networks(services["code-executor"])
                self.assertTrue(executor)
                self.assertNotIn("default", executor)
                callers = self.callers(services)
                # The all-queue worker, the per-queue workers (profile all)
                # and the always-on specialised workers.
                for name in (
                    "backend", "worker", "worker-default", "worker-tasks-s",
                    "worker-exact-aggregation", "worker-sql-workbench",
                    "worker-simulation-runner",
                ):
                    self.assertIn(name, callers)
                for name, service in services.items():
                    if name == "code-executor":
                        continue
                    shared = executor & service_networks(service)
                    with self.subTest(service=name):
                        if name in callers:
                            self.assertTrue(shared, f"{name} must reach code-executor")
                            # The callers keep the data stores and Temporal.
                            self.assertIn("default", service_networks(service))
                        else:
                            self.assertFalse(
                                shared, f"{name} must not share a network with code-executor"
                            )
                for name in self.INFRASTRUCTURE:
                    self.assertIn(name, services)
                    self.assertFalse(executor & service_networks(services[name]), name)
                # Code evals may fetch URLs, so the executor keeps outbound access;
                # its host port stays on loopback.
                for name in executor:
                    self.assertFalse(config["networks"][name].get("internal", False), name)
                ports = services["code-executor"].get("ports", [])
                self.assertTrue(ports)
                self.assertTrue(all(port["host_ip"] == "127.0.0.1" for port in ports))
                # The Desktop/Colima host aliases resolve to the container itself.
                hosts = services["code-executor"].get("extra_hosts") or []
                if isinstance(hosts, dict):
                    hosts = [f"{k}:{v}" for k, v in hosts.items()]
                for alias in ("host.docker.internal", "gateway.docker.internal"):
                    self.assertTrue(any(h.replace("=", ":").startswith(alias + ":") and h.endswith("127.0.0.1")
                                        for h in hosts), alias)
                self.assertEqual(
                    services["backend"]["environment"]["CODE_EXECUTOR_URL"],
                    "http://code-executor:8060",
                )

    def test_e2e_executor_stays_off_the_workflow_and_data_networks(self):
        services = compose("e2e/stack/docker-compose.e2e.yml", COMPOSE_PROFILES="all")[
            "services"
        ]
        executor = service_networks(services["code-executor"])
        self.assertEqual(executor, {"link-public", "link-private"})
        for name in self.INFRASTRUCTURE:
            if name in services:
                self.assertFalse(executor & service_networks(services[name]), name)
        callers = self.callers(services)
        self.assertIn("backend", callers)
        self.assertIn("worker", callers)
        for name in sorted(callers):
            with self.subTest(service=name):
                # Exact membership: the managed-mock harness attests it.
                self.assertEqual(service_networks(services[name]), {"default", "link-public"})

    def test_standalone_runs_temporal_inside_the_app_on_loopback(self):
        # Standalone has no Temporal container for the sandbox profile's
        # executor to share a network with; the app's dev server binds loopback.
        services = compose(base_file="docker-compose.yml", COMPOSE_PROFILES="sandbox")[
            "services"
        ]
        self.assertIn("code-executor", services)
        self.assertFalse([name for name in services if "temporal" in name])
        supervisor = (ROOT / "deploy/standalone/supervisord.conf").read_text()
        temporal = next(
            line for line in supervisor.splitlines()
            if line.startswith("command=temporal server start-dev")
        )
        self.assertIn("--ip 127.0.0.1 ", temporal)


class IntegrationHarnessContractTests(unittest.TestCase):
    def test_fixture_has_only_bounded_loopback_dependencies(self):
        config = compose(base_file="fi-collector/test/observed-catalog/compose.yml")
        services = config["services"]
        self.assertEqual(set(services), {"clickhouse", "kafka", "postgres", "redis"})
        for name, published in (
            ("clickhouse", "18143"),
            ("kafka", "19094"),
            ("postgres", "15543"),
            ("redis", "16379"),
        ):
            service = services[name]
            self.assertGreater(int(service["mem_limit"]), 0)
            self.assertEqual(len(service["ports"]), 1)
            self.assertEqual(service["ports"][0]["host_ip"], "127.0.0.1")
            self.assertEqual(str(service["ports"][0]["published"]), published)
        self.assertFalse(config.get("volumes"))


class BootstrapContractTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.record = self.directory / "queries.jsonl"
        client = self.directory / "clickhouse-client"
        client.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "query = sys.argv[sys.argv.index('--query') + 1] if '--query' in sys.argv else ''\n"
            "marker = os.environ.get('CATALOG_TEST_READY_MARKER')\n"
            "if marker:\n"
            "    count = int(open(marker).read()) + 1 if os.path.exists(marker) else 1\n"
            "    open(marker, 'w').write(str(count))\n"
            "    if count < int(os.environ.get('CATALOG_TEST_READY_AFTER', '1')):\n"
            "        print('Code: 210. Connection refused', file=sys.stderr); sys.exit(210)\n"
            "if query == 'SELECT 1': sys.exit(0)\n"
            "if '--param_password' in sys.argv and os.environ.get('CATALOG_TEST_USER_ERROR'):\n"
            "    print('Code: 497. ' + os.environ['PROPERTY_CATALOG_CONSUMER_PASSWORD'], file=sys.stderr)\n"
            "    sys.exit(241)\n"
            "with open(os.environ['CATALOG_TEST_RECORD'], 'a') as output:\n"
            "    output.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "if '--multiquery' in sys.argv: sys.stdin.read()\n"
            "if '--format' in sys.argv: print(os.environ.get('CATALOG_TEST_SCHEMA_MATCH', '1'))\n"
            "if '--query' in sys.argv:\n"
            "    denied = os.environ.get('CATALOG_TEST_DENY_TABLE')\n"
            "    if denied and query.startswith('SELECT ') and denied in query: sys.exit(77)\n"
        )
        client.chmod(0o700)
        sleep = self.directory / "sleep"
        sleep.write_text('#!/bin/sh\nprintf "%s\\n" "$1" >> "$CATALOG_TEST_DELAYS"\n')
        sleep.chmod(0o700)
        self.env = {
            "CATALOG_TEST_DELAYS": str(self.directory / "delays"),
            "PATH": str(self.directory) + os.pathsep + os.defpath,
            "CATALOG_TEST_RECORD": str(self.record),
            "PROPERTY_CATALOG_SOURCE_DATABASE": "source_spans",
            "PROPERTY_CATALOG_DATABASE": "property_catalog",
            "PROPERTY_CATALOG_SCHEMA_FILE": str(SCHEMA),
        }

    def run_bootstrap(self, *args: str, **overrides: str):
        return subprocess.run(
            ["/bin/sh", str(BOOTSTRAP), *args],
            env={**self.env, **overrides},
            text=True,
            capture_output=True,
        )

    def queries(self):
        return [json.loads(line) for line in self.record.read_text().splitlines()]

    def test_unknown_or_extra_arguments_fail_before_any_client_call(self):
        for args in (("--unknown",), ("--check", "extra"), ("--check", "--check")):
            with self.subTest(args=args):
                result = self.run_bootstrap(*args)
                self.assertEqual(result.returncode, 64)
                self.assertFalse(self.record.exists())

    def test_bootstrap_waits_for_native_server_before_schema_queries(self):
        marker = self.directory / "ready-attempts"
        result = self.run_bootstrap(
            CATALOG_TEST_READY_MARKER=str(marker), CATALOG_TEST_READY_AFTER="3"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.directory / "delays").read_text().split(), ["1", "2"])
        first = self.queries()[0]
        self.assertEqual(
            first[first.index("--query") + 1],
            "CREATE DATABASE IF NOT EXISTS `property_catalog`",
        )

    def test_readiness_timeout_reports_probe_and_server_error(self):
        marker = self.directory / "ready-attempts"
        result = self.run_bootstrap(
            CATALOG_TEST_READY_MARKER=str(marker), CATALOG_TEST_READY_AFTER="31"
        )
        self.assertEqual(result.returncode, 210)
        self.assertIn("SELECT 1", result.stderr)
        self.assertIn("Code: 210. Connection refused", result.stderr)
        self.assertIn("59s budget", result.stderr)
        self.assertEqual(marker.read_text(), "8")
        self.assertEqual(
            (self.directory / "delays").read_text().split(), list("1245555")
        )
        self.assertFalse(self.record.exists())

    def test_failed_user_statement_reports_error_code_but_not_password(self):
        result = self.run_bootstrap(
            CATALOG_TEST_USER_ERROR="1",
            PROPERTY_CATALOG_CONSUMER_PASSWORD="private-example",
        )
        self.assertEqual(result.returncode, 241)
        self.assertIn(
            "CREATE USER IF NOT EXISTS observed_catalog_writer", result.stderr
        )
        self.assertIn("497", result.stderr)
        self.assertNotIn("private-example", result.stdout + result.stderr)

    def test_check_only_validates_schema_and_reads_both_indexes_with_reader(self):
        password = "reader '\"\\$${not_an_env}\n\t ü"
        result = self.run_bootstrap(
            "--check",
            PROPERTY_CATALOG_DATABASE="customer_observations",
            CLICKHOUSE_USER="observed_catalog_reader",
            CLICKHOUSE_PASSWORD=password,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.queries()
        self.assertEqual(len(calls), 3)
        validation = calls[0]
        self.assertEqual(
            validation[validation.index("--queries-file") + 1],
            str(BOOTSTRAP.with_name("validate_clickhouse.sql")),
        )
        self.assertEqual(
            validation[validation.index("--param_database") + 1],
            "customer_observations",
        )
        self.assertEqual(
            [call[call.index("--query") + 1] for call in calls[1:]],
            [
                f"SELECT * FROM `customer_observations`.{table} LIMIT 0"
                for table in ("observed_attribute_keys", "observed_attribute_values")
            ],
        )
        for call in calls:
            self.assertNotIn("--multiquery", call)
            self.assertNotIn("--param_password", call)
            self.assertEqual(call[call.index("--user") + 1], "observed_catalog_reader")
            self.assertTrue(call[call.index("--password") + 1] == password)
        self.assertNotIn(password, result.stdout + result.stderr)

    def test_check_incompatible_schema_stops_before_index_reads_or_writes(self):
        result = self.run_bootstrap("--check", CATALOG_TEST_SCHEMA_MATCH="0")
        self.assertEqual(result.returncode, 65)
        calls = self.queries()
        self.assertEqual(len(calls), 1)
        self.assertIn("--queries-file", calls[0])

    def test_check_requires_select_permission_on_each_index(self):
        for index, table in enumerate(
            ("observed_attribute_keys", "observed_attribute_values")
        ):
            with self.subTest(table=table):
                result = self.run_bootstrap("--check", CATALOG_TEST_DENY_TABLE=table)
                self.assertEqual(result.returncode, 77)
                calls = self.queries()
                self.assertEqual(len(calls), index + 2)
                self.assertIn("--queries-file", calls[0])
                self.assertEqual(
                    [call[call.index("--query") + 1] for call in calls[1:]],
                    [
                        f"SELECT * FROM `property_catalog`.{name} LIMIT 0"
                        for name in (
                            "observed_attribute_keys",
                            "observed_attribute_values",
                        )[: index + 1]
                    ],
                )
                self.record.unlink()

    def test_check_rejects_invalid_or_source_database_before_any_client_call(self):
        for database in ("source_spans", "system", "bad-name", "db;DROP", "1bad"):
            with self.subTest(database=database):
                result = self.run_bootstrap(
                    "--check", PROPERTY_CATALOG_DATABASE=database
                )
                self.assertEqual(result.returncode, 64)
                self.assertFalse(self.record.exists())

    def test_bootstrap_can_repeat_without_source_or_historical_data_writes(self):
        for _ in range(2):
            result = self.run_bootstrap()
            self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.queries()
        ddl_calls = [args for args in calls if "--multiquery" in args]
        self.assertEqual(len(ddl_calls), 2)
        for args in ddl_calls:
            self.assertEqual(args[args.index("--database") + 1], "property_catalog")
        queries = [
            args[args.index("--query") + 1] for args in calls if "--query" in args
        ]
        for query in queries:
            self.assertNotRegex(query, r"(?i)\b(DROP|TRUNCATE|DELETE|REVOKE)\b")
            self.assertNotIn("source_spans", query)
            self.assertNotIn("property_catalog_activations", query)
        grants = [query for query in queries if query.startswith("GRANT")]
        self.assertEqual(len(grants), 8)
        for query in grants:
            self.assertRegex(
                query, r"ON `property_catalog`\.observed_attribute_(keys|values) TO"
            )

    def test_bad_or_source_database_is_rejected_before_any_client_call(self):
        for database in ("source_spans", "system", "bad-name", "db;DROP", "1bad"):
            with self.subTest(database=database):
                result = self.run_bootstrap(PROPERTY_CATALOG_DATABASE=database)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.record.exists())

    def test_custom_database_has_no_environment_label_restriction(self):
        result = self.run_bootstrap(PROPERTY_CATALOG_DATABASE="customer_observations")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_passwords_are_bound_as_values_not_sql_literals(self):
        writer = "quote'\\\"+slash/=and\\\\backslash"
        reader = "spaces and\nnewlines\t+slash/= ü"
        result = self.run_bootstrap(
            PROPERTY_CATALOG_CONSUMER_PASSWORD=writer,
            PROPERTY_CATALOG_API_PASSWORD=reader,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.queries()
        credentials = [call for call in calls if "--param_password" in call]
        self.assertEqual(len(credentials), 4)
        for call in credentials:
            query = call[call.index("--query") + 1]
            parameter = call[call.index("--param_password") + 1]
            self.assertIn("BY {password:String}", query)
            password = writer if "observed_catalog_writer" in query else reader
            self.assertNotIn(password, query)
            self.assertEqual(
                parameter, "".join(f"\\x{byte:02x}" for byte in password.encode())
            )
        self.assertTrue(
            any("SETTINGS readonly=2" in arg for call in credentials for arg in call)
        )
        validation = [call for call in calls if "--queries-file" in call]
        self.assertEqual(len(validation), 1)
        self.assertIn("property_catalog", validation[0])
        self.assertLess(calls.index(validation[0]), calls.index(credentials[0]))

    def test_incompatible_new_tables_fail_before_grants(self):
        result = self.run_bootstrap(CATALOG_TEST_SCHEMA_MATCH="0")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any("GRANT" in arg for call in self.queries() for arg in call))


if __name__ == "__main__":
    unittest.main()
