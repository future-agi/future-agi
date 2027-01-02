"""Offline backend probe controls using synthetic --set overrides only.

HELM may select the Helm binary. No values files are opened by this test or
passed with -f; Helm evaluates its own chart defaults internally. Only the
non-Secret templates needed by the probe/policy oracle are returned by Helm.
"""

import importlib.util
import os
import subprocess
import unittest
from pathlib import Path

import yaml

CHART = Path(__file__).resolve().parent.parent


def policy_checks():
    spec = importlib.util.spec_from_file_location(
        "rendered_checks", CHART / "hack/rendered_checks.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class BackendProbeRenderTests(unittest.TestCase):
    def render(self, *, gateway=False):
        command = [
            os.environ.get("HELM", "helm"),
            "template",
            "probe-test",
            str(CHART),
            "--namespace",
            "probe-test",
        ]
        settings = [
            "secrets.existingSecret=synthetic-probe-secret",
            "postgres.mode=bundled",
            "trajectdb.mode=bundled",
            "redis.mode=bundled",
            "temporal.mode=bundled",
            "objectStorage.mode=bundled",
        ]
        templates = [
            "backend/deployment.yaml",
            "datastores/trajectdb.yaml",
            "datastores/pg-mirror-deployment.yaml",
        ]
        if gateway:
            settings.extend(
                [
                    "gatewayApi.enabled=true",
                    "gatewayApi.parentRefs[0].name=synthetic-gateway",
                    "gatewayApi.app.host=app.example.com",
                    "gatewayApi.api.host=api.example.com",
                    "gatewayApi.otlp.enabled=false",
                    "gatewayApi.otlpGrpc.enabled=false",
                    "gatewayApi.llmGateway.enabled=false",
                    "gatewayApi.gke.healthChecks.enabled=true",
                ]
            )
            templates.extend(
                [
                    "backend/service.yaml",
                    "frontend/deployment.yaml",
                    "frontend/service.yaml",
                    "gateway-api.yaml",
                ]
            )
        for setting in settings:
            command.extend(["--set", setting])
        for template in templates:
            command.extend(["--show-only", f"templates/{template}"])
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=30, check=False
        )
        # Never include rendered manifests or error output in a failure message.
        self.assertEqual(result.returncode, 0, "synthetic probe chart render failed")
        try:
            return [doc for doc in yaml.safe_load_all(result.stdout) if doc]
        except yaml.YAMLError:
            self.fail("synthetic probe chart render is not valid YAML")

    def backend(self, documents):
        backends = [
            doc
            for doc in documents
            if doc["kind"] == "Deployment"
            and doc["metadata"]["labels"]["app.kubernetes.io/component"] == "backend"
        ]
        self.assertEqual(len(backends), 1)
        return backends[0]["spec"]["template"]["spec"]["containers"][0]

    # Backend readiness uses /health/ in this chart.
    def test_self_hosted_readiness_uses_health(self):
        self.assertEqual(
            self.backend(self.render())["readinessProbe"]["httpGet"]["path"], "/health/"
        )

    def test_startup_and_liveness_remain_health(self):
        backend = self.backend(self.render())
        for name in ("startupProbe", "livenessProbe"):
            with self.subTest(probe=name):
                self.assertEqual(backend[name]["httpGet"]["path"], "/health/")

    def test_probe_hosts_and_ports_are_unchanged(self):
        backend = self.backend(self.render())
        for name in ("startupProbe", "readinessProbe", "livenessProbe"):
            with self.subTest(probe=name):
                probe = backend[name]["httpGet"]
                self.assertEqual(probe["port"], "http")
                self.assertEqual(
                    probe["httpHeaders"], [{"name": "Host", "value": "localhost"}]
                )

    def test_gke_backend_policy_uses_readiness(self):
        policies = [
            doc
            for doc in self.render(gateway=True)
            if doc["kind"] == "HealthCheckPolicy"
            and doc["spec"]["targetRef"]["name"] == "probe-test-futureagi-backend"
        ]
        self.assertEqual(len(policies), 1)
        check = policies[0]["spec"]["default"]["config"]["httpHealthCheck"]
        self.assertEqual(check["requestPath"], "/health/")
        self.assertEqual(check["host"], "localhost")
        self.assertEqual(check["portSpecification"], "USE_SERVING_PORT")

    def test_rendered_policy_consistency_oracle_passes(self):
        documents = self.render(gateway=True)
        self.assertEqual(
            policy_checks().check_health_check_policies("backend-probes", documents), []
        )

    def test_trajectdb_and_pg_mirror_contract(self):
        documents = self.render()
        trajectdb = next(
            doc for doc in documents
            if doc.get("kind") == "StatefulSet"
            and doc["metadata"]["name"].endswith("-trajectdb")
        )
        tdb_container = trajectdb["spec"]["template"]["spec"]["containers"][0]
        self.assertIn("ghcr.io/future-agi/trajectdb:v1.14.2", tdb_container["image"])
        self.assertEqual(tdb_container["ports"][0]["containerPort"], 4318)
        readiness_cmd = " ".join(tdb_container["readinessProbe"]["exec"]["command"])
        self.assertNotIn("lww_unreconciled", readiness_cmd)
        self.assertIn("/readyz", readiness_cmd)
        self.assertEqual(tdb_container["livenessProbe"]["httpGet"]["path"], "/healthz")
        self.assertIn("--max-query-memory-mb", tdb_container["args"])
        self.assertNotIn("--no-auto-cost-estimation", tdb_container["args"])
        self.assertEqual(
            policy_checks().env_values(tdb_container)["TRAJECTDB_AUTO_COST_ESTIMATION"], "false"
        )

        mirror = next(
            doc for doc in documents
            if doc.get("kind") == "Deployment"
            and doc["metadata"]["name"].endswith("-pg-mirror")
        )
        self.assertEqual(mirror["spec"]["replicas"], 1)
        self.assertEqual(mirror["spec"]["strategy"]["type"], "Recreate")
        mirror_container = mirror["spec"]["template"]["spec"]["containers"][0]
        self.assertIn("ghcr.io/future-agi/trajectdb:v1.14.2", mirror_container["image"])
        args = mirror_container["args"]
        for expected in ("--compat-columns", "peer" + "db", "--target-prefix", "pg_", "--auto-create-publication", "--metrics-bind", "0.0.0.0:8082"):
            self.assertIn(expected, args)
        # Bundled installs run bootstrap as a post-install hook, so pg-mirror
        # probes /healthz to avoid deadlocking `helm install --wait` before
        # migrations create the 17 mirrored tables.
        self.assertEqual(mirror_container["readinessProbe"]["httpGet"]["path"], "/healthz")

    def test_trajectdb_render_checks_reject_unsafe_writer_settings(self):
        documents = self.render()
        checks = policy_checks()
        check = checks.check_trajectdb_reconciliation_gate
        self.assertEqual(check("bundled", documents), [])
        server = next(
            c
            for doc in documents
            if doc.get("kind") == "StatefulSet"
            for c in checks.containers(doc)
            if c["name"] == "trajectdb"
        )
        setting = next(e for e in server["env"] if e["name"] == "TRAJECTDB_AUTO_COST_ESTIMATION")
        setting["value"] = "true"
        server["args"].append("--no-auto-cost-estimation")
        server["readinessProbe"]["exec"]["command"][-1] += " && test ! -e /data/lww_unreconciled"
        errors = "\n".join(check("bundled", documents))
        for expected in (
            "TRAJECTDB_AUTO_COST_ESTIMATION", "--no-auto-cost-estimation", "lww_unreconciled"
        ):
            self.assertIn(expected, errors)

    def test_trajectdb_readers_existing_secret_and_unauthenticated_commands(self):
        def render_readers(extra_settings):
            command = [
                os.environ.get("HELM", "helm"),
                "template",
                "probe-test",
                str(CHART),
                "--namespace",
                "probe-test",
                "--set",
                "secrets.existingSecret=synthetic-probe-secret",
                "--set",
                "postgres.mode=bundled",
                "--set",
                "trajectdb.mode=bundled",
                "--set",
                "redis.mode=bundled",
                "--set",
                "temporal.mode=bundled",
                "--set",
                "objectStorage.mode=bundled",
                "--set",
                "trajectdb.bundled.objectStore.enabled=true",
                "--set",
                "trajectdb.bundled.objectStore.uri=gs://probe-bucket/cold",
                "--set",
                "trajectdb.bundled.objectStore.caBundle.configMap=probe-ca",
                "--set",
                "trajectdb.bundled.readers.enabled=true",
                "--show-only",
                "templates/datastores/trajectdb-readers.yaml",
            ]
            for setting in extra_settings:
                command.extend(["--set", setting])
            result = subprocess.run(
                command, capture_output=True, text=True, timeout=30, check=False
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            docs = [doc for doc in yaml.safe_load_all(result.stdout) if doc]
            dep = next(doc for doc in docs if doc.get("kind") == "Deployment")
            return dep["spec"]["template"]["spec"]["containers"][0]

        # existingSecret: prefers optional TRAJECTDB_READER_API_KEY and keeps
        # app key accepted too, unsetting internal env vars before exec.
        with_secret = render_readers(["trajectdb.existingSecret=probe-tdb-secret"])
        env_by_name = {e["name"]: e for e in with_secret["env"]}
        self.assertNotIn("TRAJECTDB_API_KEY", env_by_name)
        self.assertNotIn("TRAJECTDB_API_KEYS", env_by_name)
        self.assertEqual(
            env_by_name["TRAJECTDB_SERVER_APP_API_KEY"]["valueFrom"]["secretKeyRef"],
            {"name": "probe-tdb-secret", "key": "TRAJECTDB_API_KEY"},
        )
        self.assertEqual(
            env_by_name["TRAJECTDB_SERVER_READER_API_KEY"]["valueFrom"]["secretKeyRef"],
            {"name": "probe-tdb-secret", "key": "TRAJECTDB_READER_API_KEY", "optional": True},
        )
        cmd_text = " ".join(with_secret["command"])
        self.assertIn('reader="${TRAJECTDB_SERVER_READER_API_KEY:-}"', cmd_text)
        self.assertIn('keys="reader:$reader,app:$TRAJECTDB_SERVER_APP_API_KEY"', cmd_text)
        self.assertIn("unset TRAJECTDB_SERVER_APP_API_KEY TRAJECTDB_SERVER_READER_API_KEY", cmd_text)
        self.assertIn('exec trajectdb reader "$@"', cmd_text)

        # Without serverKeys (no apiKey / existingSecret), command stays direct.
        without_keys = render_readers([])
        self.assertEqual(without_keys["command"], ["trajectdb", "reader"])
        self.assertIn("--data", without_keys["args"])
        self.assertEqual(
            without_keys["args"][without_keys["args"].index("--data") + 1],
            "/var/lib/trajectdb-reader",
        )
        self.assertNotIn("--audit-log-path", without_keys["args"])

        # Explicit auditLogPath override passes --audit-log-path alongside --data.
        with_audit = render_readers(
            ["trajectdb.bundled.readers.auditLogPath=/var/lib/trajectdb-reader/audit.jsonl"]
        )
        self.assertIn("--audit-log-path", with_audit["args"])
        self.assertEqual(
            with_audit["args"][with_audit["args"].index("--audit-log-path") + 1],
            "/var/lib/trajectdb-reader/audit.jsonl",
        )

    def test_trajectdb_reconcile_never_exposes_api_key_in_argv(self):
        def render_reconcile(extra_settings):
            command = [
                os.environ.get("HELM", "helm"),
                "template",
                "probe-test",
                str(CHART),
                "--namespace",
                "probe-test",
                "--set",
                "secrets.existingSecret=synthetic-probe-secret",
                "--set",
                "postgres.mode=bundled",
                "--set",
                "trajectdb.mode=bundled",
                "--set",
                "redis.mode=bundled",
                "--set",
                "temporal.mode=bundled",
                "--set",
                "objectStorage.mode=bundled",
                "--set",
                "trajectdb.bundled.tls.enabled=true",
                "--set",
                "trajectdb.bundled.tls.existingSecret=probe-tdb-tls",
                "--show-only",
                "templates/datastores/trajectdb.yaml",
            ]
            for setting in extra_settings:
                command.extend(["--set", setting])
            result = subprocess.run(
                command, capture_output=True, text=True, timeout=30, check=False
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            docs = [doc for doc in yaml.safe_load_all(result.stdout) if doc]
            sts = next(doc for doc in docs if doc.get("kind") == "StatefulSet")
            return next(
                c
                for c in sts["spec"]["template"]["spec"]["containers"]
                if c["name"] == "trajectdb-reconcile"
            )

        # 1. Server keys (existingSecret): uses child-scoped TRAJECTDB_API_KEY env,
        # never --api-key in argv, never TRAJECTDB_API_KEY in container env.
        with_secret = render_reconcile(["trajectdb.existingSecret=probe-tdb-secret"])
        env_names = {e["name"] for e in with_secret.get("env", [])}
        self.assertNotIn("TRAJECTDB_API_KEY", env_names)
        self.assertIn("TRAJECTDB_RECONCILE_API_KEY", env_names)
        script = " ".join(with_secret["args"])
        self.assertNotRegex(script, r"--api-key(?:\s|=)")
        self.assertIn('TRAJECTDB_API_KEY="$key" trajectdb query', script)
        self.assertIn("--url https://localhost:4318", script)
        self.assertIn("--ca-cert /run/trajectdb/tls/ca.crt", script)

        # 2. Mounted api-keys file (bundled.auth.enabled): uses --api-key-file,
        # never --api-key in argv and no secret in container env at all.
        with_auth_file = render_reconcile(
            [
                "trajectdb.bundled.auth.enabled=true",
                "trajectdb.bundled.auth.existingSecret=probe-tdb-auth",
            ]
        )
        self.assertEqual(with_auth_file.get("env", []), [])
        auth_script = " ".join(with_auth_file["args"])
        self.assertNotRegex(auth_script, r"--api-key(?:\s|=)")
        self.assertIn("--api-key-file /run/trajectdb/auth/api-keys", auth_script)
        self.assertIn("--url https://localhost:4318", auth_script)

    def test_trajectdb_object_store_primary_skips_lww_unreconciled_gate_and_reconcile(self):
        def render_sts(extra_settings):
            command = [
                os.environ.get("HELM", "helm"),
                "template",
                "probe-test",
                str(CHART),
                "--namespace",
                "probe-test",
                "--set",
                "secrets.existingSecret=synthetic-probe-secret",
                "--set",
                "postgres.mode=bundled",
                "--set",
                "trajectdb.mode=bundled",
                "--set",
                "redis.mode=bundled",
                "--set",
                "temporal.mode=bundled",
                "--set",
                "objectStorage.mode=bundled",
                "--set",
                "trajectdb.bundled.objectStore.enabled=true",
                "--set",
                "trajectdb.bundled.objectStore.uri=gs://probe-bucket/cold",
                "--show-only",
                "templates/datastores/trajectdb.yaml",
            ]
            for setting in extra_settings:
                command.extend(["--set", setting])
            result = subprocess.run(
                command, capture_output=True, text=True, timeout=30, check=False
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            docs = [doc for doc in yaml.safe_load_all(result.stdout) if doc]
            return next(doc for doc in docs if doc.get("kind") == "StatefulSet")

        # objectStore.primary=true (default): readiness probes /readyz only
        # (does not fail on /data/lww_unreconciled) and omits trajectdb-reconcile.
        primary_sts = render_sts(["trajectdb.bundled.objectStore.primary=true"])
        primary_containers = {
            c["name"]: c for c in primary_sts["spec"]["template"]["spec"]["containers"]
        }
        self.assertNotIn("trajectdb-reconcile", primary_containers)
        primary_probe = " ".join(
            primary_containers["trajectdb"]["readinessProbe"]["exec"]["command"]
        )
        self.assertIn("/readyz", primary_probe)
        self.assertNotIn("lww_unreconciled", primary_probe)

        # objectStore.primary=false: retains trajectdb-reconcile sidecar, while
        # readiness probes /readyz alone without gating on /data/lww_unreconciled.
        secondary_sts = render_sts(["trajectdb.bundled.objectStore.primary=false"])
        secondary_containers = {
            c["name"]: c for c in secondary_sts["spec"]["template"]["spec"]["containers"]
        }
        self.assertIn("trajectdb-reconcile", secondary_containers)
        secondary_probe = " ".join(
            secondary_containers["trajectdb"]["readinessProbe"]["exec"]["command"]
        )
        self.assertNotIn("lww_unreconciled", secondary_probe)
        self.assertIn("/readyz", secondary_probe)

    def test_chart_source_contains_no_legacy_datastore_resources(self):
        for path in (CHART / "templates", CHART / "files"):
            for file_path in path.rglob("*"):
                if not file_path.is_file() or file_path.name == "_provider_config.tpl":
                    continue
                text = file_path.read_text(encoding="utf-8").lower()
                self.assertNotIn("click" + "house", text, str(file_path))
                self.assertNotIn("peer" + "db", text, str(file_path))


if __name__ == "__main__":
    unittest.main()
