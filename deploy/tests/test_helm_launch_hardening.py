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


def _render(*args: str) -> list[dict[str, Any]]:
    cmd = ["helm", "template", "futureagi", str(CHART), *args]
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


@unittest.skipIf(shutil.which("helm") is None, "helm binary not installed")
class HelmLaunchHardeningTests(unittest.TestCase):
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
        env = {
            item["name"]: item.get("value")
            for item in deploy["spec"]["template"]["spec"]["containers"][0].get(
                "env", []
            )
        }
        self.assertEqual(env.get("CODE_EXECUTOR_ALLOW_NETWORK", "false"), "false")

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

        ce_np = _by_kind_and_suffix(docs, "NetworkPolicy", "-code-executor")
        ce_exprs = ce_np["spec"]["ingress"][0]["from"][0]["podSelector"].get(
            "matchExpressions", []
        )
        self.assertTrue(
            any(
                e["key"] == "app.kubernetes.io/component"
                and e["operator"] == "In"
                and set(e["values"]) == {"backend", "worker"}
                for e in ce_exprs
            )
        )
        # Default allowInternetEgress=false: only DNS egress is permitted.
        self.assertEqual(len(ce_np["spec"]["egress"]), 1)

    def test_code_executor_internet_egress_opt_in_blocks_private_ranges(self) -> None:
        docs = _render(
            "-f",
            str(CHART / "examples" / "external.yaml"),
            "--set",
            "codeExecutor.enabled=true",
            "--set",
            "codeExecutor.allowNetwork=true",
            "--set",
            "networkPolicy.clusterCIDRs={10.4.0.0/14,10.8.0.0/20}",
            "--set",
            "networkPolicy.enabled=true",
        )
        deploy = _by_kind_and_suffix(docs, "Deployment", "-code-executor")
        env = {
            item["name"]: item.get("value")
            for item in deploy["spec"]["template"]["spec"]["containers"][0].get(
                "env", []
            )
        }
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
        self.assertEqual(gw_cfg["server"]["max_in_flight"], 1024)
        self.assertEqual(gw_cfg["providers"]["openai"]["max_concurrent"], 1024)
        self.assertIs(gw_cfg["rate_limiting"]["enabled"], True)

        # NetworkPolicies are enabled in the large profile.
        self.assertTrue(any(doc.get("kind") == "NetworkPolicy" for doc in docs))


if __name__ == "__main__":
    unittest.main()
