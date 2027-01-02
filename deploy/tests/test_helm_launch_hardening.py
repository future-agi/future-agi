"""Helm manifest invariants for launch security and scale hardening."""

from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parents[2]
CHART = REPO / "deploy" / "helm" / "futureagi"


# helm template cannot read a generated FI_API_SECRET_PEPPER back, so the
# chart refuses to render without one ("API key pepper" in the chart README).
RENDER_ONLY_PEPPER = [
    "--set-string",
    "secrets.apiSecretPepper=render-only-test-pepper-never-applied-00",
]


def _render(*args: str) -> list[dict[str, Any]]:
    cmd = ["helm", "template", "futureagi", str(CHART), *RENDER_ONLY_PEPPER, *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return [doc for doc in yaml.safe_load_all(proc.stdout) if doc]


def _by_kind_and_suffix(
    docs: list[dict[str, Any]], kind: str, suffix: str
) -> dict[str, Any]:
    matches = [
        doc
        for doc in docs
        if doc.get("kind") == kind and doc["metadata"]["name"].endswith(suffix)
    ]
    if len(matches) != 1:
        raise AssertionError(f"expected 1 {kind}/*{suffix}, got {len(matches)}")
    return matches[0]


def _code_executor_allowed_callers(docs: list[dict[str, Any]]) -> set[str]:
    ce_np = _by_kind_and_suffix(docs, "NetworkPolicy", "-code-executor")
    ce_exprs = ce_np["spec"]["ingress"][0]["from"][0]["podSelector"].get(
        "matchExpressions", []
    )
    for expr in ce_exprs:
        if (
            expr.get("key") == "app.kubernetes.io/component"
            and expr.get("operator") == "In"
        ):
            return set(expr.get("values", []))
    raise AssertionError("code-executor NetworkPolicy missing component In expression")


def _rendered_backend_and_worker_components(docs: list[dict[str, Any]]) -> set[str]:
    components: set[str] = set()
    for doc in docs:
        if doc.get("kind") != "Deployment":
            continue
        labels = doc["spec"]["template"]["metadata"].get("labels", {})
        comp = labels.get("app.kubernetes.io/component", "")
        if comp == "backend" or comp == "worker" or comp.startswith("worker-"):
            components.add(comp)
    return components


def _container_env(deploy: dict[str, Any]) -> dict[str, str | None]:
    return {
        item["name"]: item.get("value")
        for item in deploy["spec"]["template"]["spec"]["containers"][0].get("env", [])
    }


def _gateway_limits(docs: list[dict[str, Any]]) -> tuple[Any, Any, Any]:
    """Requests at once, the most of one organization, and calls to OpenAI at once."""
    config = yaml.safe_load(
        _by_kind_and_suffix(docs, "ConfigMap", "-agentcc-gateway")["data"][
            "config.yaml"
        ]
    )
    server = config["server"]
    openai = (config.get("providers") or {}).get("openai") or {}
    return (
        server.get("max_in_flight"),
        server.get("max_in_flight_per_org"),
        openai.get("max_concurrent"),
    )


@unittest.skipIf(shutil.which("helm") is None, "helm binary not installed")
class HelmLaunchHardeningTests(unittest.TestCase):
    def test_trajectdb_cutover_manifests_are_pinned_and_legacy_files_absent(self) -> None:
        source_files = [
            path
            for root in (CHART / "templates", CHART / "files")
            for path in root.rglob("*")
            if path.is_file() and path.name != "_provider_config.tpl"
        ]
        self.assertFalse(
            any(("click" + "house") in path.name.lower() for path in source_files),
            "legacy datastore template/config files must not return",
        )
        self.assertFalse(
            any(("peer" + "db") in path.name.lower() for path in source_files),
            "legacy CDC template/config files must not return",
        )
        docs = _render(
            "-f",
            str(CHART / "examples" / "bundled.yaml"),
        )
        tdb = _by_kind_and_suffix(docs, "StatefulSet", "-trajectdb")
        tdb_container = tdb["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(tdb_container["image"], "ghcr.io/future-agi/trajectdb:v1.14.2")
        self.assertEqual(
            tdb_container["readinessProbe"]["exec"]["command"],
            [
                "sh",
                "-c",
                "trajectdb healthcheck --url http://127.0.0.1:8081/readyz",
            ],
        )
        self.assertNotIn("--no-auto-cost-estimation", tdb_container["args"])
        self.assertEqual(_container_env(tdb)["TRAJECTDB_AUTO_COST_ESTIMATION"], "false")
        self.assertEqual(tdb_container["livenessProbe"]["httpGet"]["path"], "/healthz")
        self.assertEqual(tdb_container["startupProbe"]["httpGet"]["path"], "/readyz")
        cold_docs = _render(
            "-f",
            str(CHART / "examples" / "bundled.yaml"),
            "-f",
            str(CHART / "ci" / "trajectdb-cold-storage.yaml"),
        )
        cold_tdb = _by_kind_and_suffix(cold_docs, "StatefulSet", "-trajectdb")
        cold_container = cold_tdb["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(
            cold_container["readinessProbe"]["exec"]["command"],
            ["sh", "-c", "trajectdb healthcheck --url http://127.0.0.1:8081/readyz"],
        )
        self.assertNotIn("--no-auto-cost-estimation", cold_container["args"])
        self.assertEqual(_container_env(cold_tdb)["TRAJECTDB_AUTO_COST_ESTIMATION"], "false")
        mirror = _by_kind_and_suffix(docs, "Deployment", "-pg-mirror")
        self.assertEqual(mirror["spec"]["replicas"], 1)
        self.assertEqual(mirror["spec"]["strategy"]["type"], "Recreate")
        mirror_container = mirror["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(mirror_container["image"], "ghcr.io/future-agi/trajectdb:v1.14.2")
        # Bundled installs run bootstrap as a post-install hook, so pg-mirror probes
        # /healthz until bootstrap creates the 17 PostgreSQL tables.
        self.assertEqual(mirror_container["readinessProbe"]["httpGet"]["path"], "/healthz")
        self.assertEqual(mirror_container["livenessProbe"]["httpGet"]["path"], "/healthz")
        self.assertIn("--auto-create-publication", mirror_container["args"])
        self.assertIn("0.0.0.0:8082", mirror_container["args"])

    def test_code_executor_network_isolated_by_default(self) -> None:
        docs = _render(
            "-f",
            str(CHART / "examples" / "external.yaml"),
            "--set",
            "codeExecutor.enabled=true",
            "--set",
            "networkPolicy.enabled=true",
        )
        deploy = _by_kind_and_suffix(docs, "Deployment", "-code-executor")
        env = _container_env(deploy)
        self.assertEqual(env["CODE_EXECUTOR_ALLOW_NETWORK"], "false")

        internal_np = _by_kind_and_suffix(docs, "NetworkPolicy", "-internal")
        exprs = internal_np["spec"]["ingress"][0]["from"][0]["podSelector"].get(
            "matchExpressions", []
        )
        self.assertTrue(
            any(
                e["key"] == "app.kubernetes.io/component"
                and e["operator"] == "NotIn"
                and "code-executor" in e["values"]
                for e in exprs
            )
        )

        allowed = _code_executor_allowed_callers(docs)
        expected = _rendered_backend_and_worker_components(docs)
        # `helm test` (component "test") checks code-executor health.
        self.assertIn("test", allowed)
        allowed = allowed - {"test"}
        self.assertEqual(
            allowed,
            {"backend", "worker", "worker-exact-aggregation", "worker-sql-workbench"},
        )
        self.assertEqual(allowed, expected)
        self.assertNotIn("code-executor", allowed)
        self.assertNotIn("frontend", allowed)

        # Default allowInternetEgress=false: only DNS egress is permitted.
        ce_np = _by_kind_and_suffix(docs, "NetworkPolicy", "-code-executor")
        self.assertEqual(len(ce_np["spec"]["egress"]), 1)

    def test_code_executor_netpol_admits_all_large_profile_workers_and_stays_isolated(
        self,
    ) -> None:
        docs = _render(
            "-f",
            str(CHART / "examples" / "external.yaml"),
            "-f",
            str(CHART / "examples" / "sizes" / "large.yaml"),
            "--set",
            "codeExecutor.enabled=true",
        )
        allowed = _code_executor_allowed_callers(docs)
        rendered_callers = _rendered_backend_and_worker_components(docs)
        self.assertIn("test", allowed)
        allowed = allowed - {"test"}
        self.assertEqual(allowed, rendered_callers)
        self.assertEqual(
            allowed,
            {
                "backend",
                "worker",
                "worker-exact-aggregation",
                "worker-sql-workbench",
                "worker-default",
                "worker-tasks-s",
                "worker-tasks-l",
                "worker-tasks-xl",
                "worker-agent-compass",
            },
        )
        self.assertNotIn("code-executor", allowed)
        self.assertNotIn("frontend", allowed)
        self.assertNotIn("fi-collector", allowed)
        self.assertNotIn("agentcc-gateway", allowed)

        # code-executor remains strictly excluded from internal services/datastores
        # and has DNS-only egress (no path to DB proxy / Postgres / metadata).
        internal_np = _by_kind_and_suffix(docs, "NetworkPolicy", "-internal")
        internal_exprs = internal_np["spec"]["ingress"][0]["from"][0][
            "podSelector"
        ].get("matchExpressions", [])
        self.assertTrue(
            any(
                e["key"] == "app.kubernetes.io/component"
                and e["operator"] == "NotIn"
                and "code-executor" in e["values"]
                for e in internal_exprs
            )
        )
        ce_np = _by_kind_and_suffix(docs, "NetworkPolicy", "-code-executor")
        self.assertEqual(len(ce_np["spec"]["egress"]), 1)
        egress_ports = {p["port"] for p in ce_np["spec"]["egress"][0]["ports"]}
        self.assertEqual(egress_ports, {53})

    def test_code_executor_netpol_normalizes_custom_queue_slug_and_optional_workers(
        self,
    ) -> None:
        docs = _render(
            "-f",
            str(CHART / "examples" / "external.yaml"),
            "--set",
            "codeExecutor.enabled=true",
            "--set",
            "networkPolicy.enabled=true",
            "--set",
            "worker.allQueues.enabled=false",
            "--set",
            "worker.exactAggregation.enabled=false",
            "--set",
            "worker.queues[0].name=tasks_s",
            "--set",
            "worker.queues[1].name=tasks_l",
            "--set",
            "worker.queues[2].name=agent_compass",
        )
        allowed = _code_executor_allowed_callers(docs)
        rendered_callers = _rendered_backend_and_worker_components(docs)
        self.assertIn("test", allowed)
        allowed = allowed - {"test"}
        self.assertEqual(allowed, rendered_callers)
        self.assertEqual(
            allowed,
            {
                "backend",
                "worker-sql-workbench",
                "worker-tasks-s",
                "worker-tasks-l",
                "worker-agent-compass",
            },
        )

    def test_code_executor_internet_egress_opt_in_blocks_private_ranges(self) -> None:
        docs = _render(
            "-f",
            str(CHART / "examples" / "external.yaml"),
            "--set",
            "codeExecutor.enabled=true",
            "--set",
            "codeExecutor.allowInternetEgress=true",
            "--set",
            "networkPolicy.enabled=true",
        )
        deploy = _by_kind_and_suffix(docs, "Deployment", "-code-executor")
        env = _container_env(deploy)
        self.assertEqual(env["CODE_EXECUTOR_ALLOW_NETWORK"], "true")

        ce_np = _by_kind_and_suffix(docs, "NetworkPolicy", "-code-executor")
        except_cidrs = set(ce_np["spec"]["egress"][1]["to"][0]["ipBlock"]["except"])
        self.assertLessEqual(
            {
                "10.0.0.0/8",
                "172.16.0.0/12",
                "192.168.0.0/16",
                "169.254.0.0/16",
            },
            except_cidrs,
        )

    def test_hosted_sandbox_max_concurrent_wired_in_backend_and_workers(self) -> None:
        docs = _render("-f", str(CHART / "examples" / "external.yaml"))
        backend_env = _container_env(
            _by_kind_and_suffix(docs, "Deployment", "-backend")
        )
        worker_env = _container_env(_by_kind_and_suffix(docs, "Deployment", "-worker"))
        self.assertEqual(backend_env["ALK_HOSTED_SANDBOX_MAX_CONCURRENT"], "80")
        self.assertEqual(worker_env["ALK_HOSTED_SANDBOX_MAX_CONCURRENT"], "80")

        override_docs = _render(
            "-f",
            str(CHART / "examples" / "external.yaml"),
            "-f",
            str(CHART / "examples" / "sizes" / "large.yaml"),
            "--set",
            "config.hostedSandboxMaxConcurrent=250",
        )
        for comp in ("-backend", "-worker", "-worker-tasks-l"):
            env = _container_env(_by_kind_and_suffix(override_docs, "Deployment", comp))
            self.assertEqual(env["ALK_HOSTED_SANDBOX_MAX_CONCURRENT"], "250")

    def test_frontend_nginx_connection_limits_and_redis_noeviction(self) -> None:
        docs = _render("-f", str(CHART / "examples" / "bundled.yaml"))
        fe_cm = _by_kind_and_suffix(docs, "ConfigMap", "-frontend")
        nginx_conf = fe_cm["data"]["nginx.conf"]
        self.assertIn("worker_rlimit_nofile 32768;", nginx_conf)
        self.assertIn("worker_connections 16384;", nginx_conf)

        redis_sts = _by_kind_and_suffix(docs, "StatefulSet", "-redis")
        redis_args = "\n".join(
            redis_sts["spec"]["template"]["spec"]["containers"][0]["args"]
        )
        self.assertIn("--maxmemory-policy noeviction", redis_args)

    def test_large_profile_scale_and_gateway_hardening(self) -> None:
        docs = _render(
            "-f",
            str(CHART / "examples" / "external.yaml"),
            "-f",
            str(CHART / "examples" / "sizes" / "large.yaml"),
        )
        backend_hpa = _by_kind_and_suffix(docs, "HorizontalPodAutoscaler", "-backend")
        self.assertGreaterEqual(backend_hpa["spec"]["minReplicas"], 6)
        backend_metrics = [
            m["resource"]["name"] for m in backend_hpa["spec"]["metrics"]
        ]
        self.assertEqual(backend_metrics, ["cpu"])

        frontend_hpa = _by_kind_and_suffix(docs, "HorizontalPodAutoscaler", "-frontend")
        self.assertGreaterEqual(frontend_hpa["spec"]["minReplicas"], 3)

        collector_hpa = _by_kind_and_suffix(
            docs, "HorizontalPodAutoscaler", "-fi-collector"
        )
        self.assertGreaterEqual(collector_hpa["spec"]["minReplicas"], 6)
        collector_deploy = _by_kind_and_suffix(docs, "Deployment", "-fi-collector")
        collector_container = collector_deploy["spec"]["template"]["spec"][
            "containers"
        ][0]
        collector_env = {e["name"]: e.get("value") for e in collector_container["env"]}
        self.assertEqual(collector_env["FI_INSERT_CONCURRENCY"], "12")
        self.assertEqual(str(collector_container["resources"]["limits"]["cpu"]), "4")

        gw_hpa = _by_kind_and_suffix(
            docs, "HorizontalPodAutoscaler", "-agentcc-gateway"
        )
        self.assertGreaterEqual(gw_hpa["spec"]["minReplicas"], 3)
        gw_cm = _by_kind_and_suffix(docs, "ConfigMap", "-agentcc-gateway")
        gw_cfg = yaml.safe_load(gw_cm["data"]["config.yaml"])
        self.assertEqual(_gateway_limits(docs), (1536, 1024, 1536))
        self.assertEqual(gw_cfg["provider_defaults"]["queue_timeout"], "5s")
        self.assertIs(gw_cfg["rate_limiting"]["enabled"], True)
        self.assertEqual(gw_cfg["rate_limiting"]["global_rpm"], 600)
        self.assertEqual(gw_cfg["rate_limiting"]["fair_share_rpm"], 10000)
        self.assertNotIn("default_rpm", gw_cfg["rate_limiting"])

        # NetworkPolicies are enabled in the large profile.
        self.assertTrue(any(doc.get("kind") == "NetworkPolicy" for doc in docs))

    def test_gateway_keeps_places_for_other_organizations(self) -> None:
        """Without limits of its own an install gets a share for each organization.
        One that sets a limit keeps its places and gets no share."""
        config = "agentccGateway.config"
        env = "agentccGateway.extraEnv"
        cases: dict[tuple[str, ...], tuple[Any, Any, Any]] = {
            (): (1536, 1024, 1536),
            (f"{config}.server.max_in_flight=2000",): (2000, None, 1024),
            (f"{config}.server.max_in_flight=0",): (0, None, 1024),
            (f"{config}.server.max_in_flight=null",): (None, None, 1024),
            (f"{config}.server.max_in_flight_per_org=300",): (1024, 300, 1024),
            (
                f"{config}.server.max_in_flight=2000",
                f"{config}.server.max_in_flight_per_org=300",
            ): (2000, 300, 1024),
            (f"{env}.AGENTCC_MAX_IN_FLIGHT=3000",): (1024, None, 1024),
            (f"{env}.AGENTCC_MAX_IN_FLIGHT_PER_ORG=300",): (1024, None, 1024),
            ("agentccGateway.extraEnvFrom[0].secretRef.name=own",): (1024, None, 1024),
            (f"{config}.providers.openai.max_concurrent=50",): (1536, 1024, 50),
            (f"{config}.providers.openai=null",): (1536, 1024, None),
            (f"{config}.providers=null",): (1536, 1024, None),
        }
        checksums = {}
        for own, want in cases.items():
            with self.subTest(own=own):
                values = [arg for value in own for arg in ("--set", value)]
                docs = _render("-f", str(CHART / "examples" / "external.yaml"), *values)
                self.assertEqual(_gateway_limits(docs), want)
                deploy = _by_kind_and_suffix(docs, "Deployment", "-agentcc-gateway")
                checksums[own] = deploy["spec"]["template"]["metadata"]["annotations"][
                    "checksum/config"
                ]
        # The gateway restarts when a limit moves it to other numbers.
        self.assertNotEqual(
            checksums[()], checksums[(f"{env}.AGENTCC_MAX_IN_FLIGHT=3000",)]
        )

    def test_medium_and_default_gateway_rate_limit_and_queue_timeout_defaults(
        self,
    ) -> None:
        default_docs = _render("-f", str(CHART / "examples" / "external.yaml"))
        default_gw_cm = _by_kind_and_suffix(
            default_docs, "ConfigMap", "-agentcc-gateway"
        )
        default_gw_cfg = yaml.safe_load(default_gw_cm["data"]["config.yaml"])
        self.assertEqual(default_gw_cfg["provider_defaults"]["queue_timeout"], "5s")
        self.assertIs(default_gw_cfg["rate_limiting"]["enabled"], True)
        self.assertEqual(default_gw_cfg["rate_limiting"]["global_rpm"], 0)
        self.assertEqual(default_gw_cfg["rate_limiting"]["fair_share_rpm"], 0)

        medium_docs = _render(
            "-f",
            str(CHART / "examples" / "external.yaml"),
            "-f",
            str(CHART / "examples" / "sizes" / "medium.yaml"),
        )
        medium_gw_cm = _by_kind_and_suffix(medium_docs, "ConfigMap", "-agentcc-gateway")
        medium_gw_cfg = yaml.safe_load(medium_gw_cm["data"]["config.yaml"])
        self.assertEqual(_gateway_limits(medium_docs), (1536, 1024, 1536))
        self.assertEqual(medium_gw_cfg["provider_defaults"]["queue_timeout"], "5s")
        self.assertIs(medium_gw_cfg["rate_limiting"]["enabled"], True)
        self.assertEqual(medium_gw_cfg["rate_limiting"]["global_rpm"], 300)
        self.assertEqual(medium_gw_cfg["rate_limiting"]["fair_share_rpm"], 5000)
        self.assertNotIn("default_rpm", medium_gw_cfg["rate_limiting"])

        medium_gw_deploy = _by_kind_and_suffix(
            medium_docs, "Deployment", "-agentcc-gateway"
        )
        medium_gw_container = medium_gw_deploy["spec"]["template"]["spec"][
            "containers"
        ][0]
        self.assertEqual(str(medium_gw_container["resources"]["limits"]["cpu"]), "2")

    def test_public_networkpolicy_excludes_code_executor_when_ingress_from_set(
        self,
    ) -> None:
        docs = _render(
            "-f",
            str(CHART / "examples" / "external.yaml"),
            "--set",
            "codeExecutor.enabled=true",
            "--set",
            "networkPolicy.enabled=true",
            "--set",
            "networkPolicy.ingressFrom[0].namespaceSelector.matchLabels.kubernetes\\.io/metadata\\.name=ingress-nginx",
        )
        public_np = _by_kind_and_suffix(docs, "NetworkPolicy", "-public")
        pod_peer = public_np["spec"]["ingress"][0]["from"][0]["podSelector"]
        exprs = pod_peer.get("matchExpressions", [])
        self.assertTrue(
            any(
                e["key"] == "app.kubernetes.io/component"
                and e["operator"] == "NotIn"
                and "code-executor" in e["values"]
                for e in exprs
            )
        )

    def test_notes_warn_builtin_code_evals_disabled_by_default(self) -> None:
        notes_template = (CHART / "templates" / "NOTES.txt").read_text(encoding="utf-8")
        marker = "{{- if $v.codeExecutor.enabled }}"
        self.assertIn(marker, notes_template)
        section = notes_template.split(marker, 1)[1]
        enabled_branch, rest = section.split("{{- else }}", 1)
        disabled_branch = rest.split("{{- end }}", 1)[0]
        self.assertIn("built-in function evals such as is_json", disabled_branch)
        self.assertIn("codeExecutor.enabled=true", disabled_branch)
        self.assertNotIn("built-in function evals such as is_json", enabled_branch)

    def test_bundled_postgres_sets_idle_in_transaction_session_timeout(self) -> None:
        docs = _render("-f", str(CHART / "examples" / "bundled.yaml"))
        pg_sts = _by_kind_and_suffix(docs, "StatefulSet", "-postgres")
        pg_args = pg_sts["spec"]["template"]["spec"]["containers"][0]["args"]
        self.assertIn("idle_in_transaction_session_timeout=60s", pg_args)

    def test_dedicated_logs_webhook_off_by_default_and_isolated_when_enabled(
        self,
    ) -> None:
        default_docs = _render("-f", str(CHART / "examples" / "external.yaml"))
        self.assertFalse(
            any(
                d.get("kind") == "Deployment"
                and d["metadata"]["name"].endswith("-backend-logs-webhook")
                for d in default_docs
            )
        )
        default_gw_env = _container_env(
            _by_kind_and_suffix(default_docs, "Deployment", "-agentcc-gateway")
        )
        self.assertNotIn("AGENTCC_LOGS_WEBHOOK_URL", default_gw_env)

        enabled_docs = _render(
            "-f",
            str(CHART / "examples" / "external.yaml"),
            "--set",
            "backend.logsWebhook.enabled=true",
            "--set",
            "networkPolicy.enabled=true",
            "--set",
            "ingress.enabled=true",
            "--set",
            "ingress.app.host=app.example.com",
            "--set",
            "ingress.api.host=api.example.com",
        )
        lw_deploy = _by_kind_and_suffix(
            enabled_docs, "Deployment", "-backend-logs-webhook"
        )
        lw_env = _container_env(lw_deploy)
        self.assertEqual(lw_env["SERVICE_TYPE"], "backend-logs-webhook")
        self.assertNotEqual(lw_env.get("STARTUP_SCHEMA_GUARD_ENABLED"), "true")

        lw_svc = _by_kind_and_suffix(enabled_docs, "Service", "-backend-logs-webhook")
        self.assertEqual(lw_svc["spec"]["type"], "ClusterIP")

        gw_env = _container_env(
            _by_kind_and_suffix(enabled_docs, "Deployment", "-agentcc-gateway")
        )
        self.assertEqual(
            gw_env["AGENTCC_LOGS_WEBHOOK_URL"],
            "http://futureagi-backend-logs-webhook:8000/agentcc/webhook/logs/",
        )

        ingress = next(
            d
            for d in enabled_docs
            if d.get("kind") == "Ingress" and d["metadata"]["name"] == "futureagi"
        )
        api_rule = next(
            r for r in ingress["spec"]["rules"] if r["host"] == "api.example.com"
        )
        webhook_paths = [
            p
            for p in api_rule["http"]["paths"]
            if p["path"] == "/agentcc/webhook/logs/"
        ]
        self.assertEqual(len(webhook_paths), 1)
        self.assertEqual(
            webhook_paths[0]["backend"]["service"]["name"],
            "futureagi-backend-logs-webhook",
        )

        public_np = _by_kind_and_suffix(enabled_docs, "NetworkPolicy", "-public")
        public_components = public_np["spec"]["podSelector"]["matchExpressions"][0][
            "values"
        ]
        self.assertIn("backend-logs-webhook", public_components)

    def test_gateway_log_drop_grafana_alert_rules(self) -> None:
        import json

        alert_path = REPO / "deploy" / "grafana" / "alerts" / "gateway-log-drops.json"
        data = json.loads(alert_path.read_text(encoding="utf-8"))
        rules = {rule["uid"]: rule for rule in data["rules"]}
        self.assertEqual(
            set(rules), {"gateway-log-flusher-drops", "gateway-logspool-drops"}
        )
        self.assertIn(
            "agentcc_log_flusher_dropped_records_total",
            rules["gateway-log-flusher-drops"]["data"][0]["model"]["expr"],
        )
        self.assertIn(
            "agentcc_logspool_dropped_batches_total",
            rules["gateway-logspool-drops"]["data"][0]["model"]["expr"],
        )
        self.assertEqual(
            data["notification_policy_route"]["object_matchers"],
            [["alert_group", "=", "gateway-logs"]],
        )

    def test_trajectdb_and_platform_slo_grafana_alert_rules(self) -> None:
        import json

        slo_path = REPO / "deploy" / "grafana" / "alerts" / "platform-slos.json"
        slo_data = json.loads(slo_path.read_text(encoding="utf-8"))
        slo_rules = {rule["uid"]: rule for rule in slo_data["rules"]}
        self.assertEqual(
            set(slo_rules),
            {
                "collector-span-rows-lost",
                "collector-usage-events-dropped",
                "collector-usage-events-kept",
                "gateway-5xx-error-rate",
                "redis-memory-saturation",
            },
        )
        self.assertIn(
            "fi_collector_writer_rows_lost_total",
            slo_rules["collector-span-rows-lost"]["data"][0]["model"]["expr"],
        )
        self.assertIn(
            "fi_collector_usage_events_dropped_total",
            slo_rules["collector-usage-events-dropped"]["data"][0]["model"]["expr"],
        )
        # While Redis is away usage waits, and nothing is dropped or failed yet.
        kept_rule = slo_rules["collector-usage-events-kept"]
        self.assertIn(
            "fi_collector_usage_events_kept",
            kept_rule["data"][0]["model"]["expr"],
        )
        self.assertEqual(kept_rule["for"], "2m")
        self.assertIn(
            "agentcc_requests_total",
            slo_rules["gateway-5xx-error-rate"]["data"][0]["model"]["expr"],
        )
        self.assertEqual(
            slo_data["notification_policy_route"]["object_matchers"],
            [["alert_group", "=", "platform-slos"]],
        )


if __name__ == "__main__":
    unittest.main()
