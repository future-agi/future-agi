"""Helm render tests verifying fi-collector FI_AUTH_REDIS_DB matches backend/worker REDIS_URL."""

from __future__ import annotations

import re
import shutil
import subprocess
import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
CHART = REPO_ROOT / "deploy" / "helm" / "futureagi"


# helm template cannot read a generated FI_API_SECRET_PEPPER back, so the
# chart refuses to render without one ("API key pepper" in the chart README).
RENDER_ONLY_PEPPER = ["--set-string", "secrets.apiSecretPepper=render-only-test-pepper-never-applied-00"]


def _render_chart(*extra_args: str) -> list[dict]:
    cmd = ["helm", "template", "futureagi", str(CHART), *RENDER_ONLY_PEPPER, *extra_args]
    res = subprocess.run(cmd, check=True, capture_output=True, text=True)
    return [doc for doc in yaml.safe_load_all(res.stdout) if doc]


def _deployment_env(docs: list[dict], component_name: str) -> dict[str, str]:
    for doc in docs:
        if doc.get("kind") != "Deployment":
            continue
        labels = (doc.get("metadata") or {}).get("labels") or {}
        if labels.get("app.kubernetes.io/component") == component_name:
            containers = doc["spec"]["template"]["spec"]["containers"]
            return {
                entry["name"]: entry.get("value", "")
                for entry in containers[0].get("env", [])
                if "value" in entry
            }
    raise AssertionError(f"Deployment for component {component_name!r} not found")


def _redis_db(url: str) -> str:
    stripped = re.sub(r"[?#].*$", "", url)
    match = re.search(r"/([0-9]+)$", stripped)
    return match.group(1) if match else "0"


@unittest.skipIf(
    shutil.which("helm") is None,
    "helm binary not installed in this environment",
)
class CollectorRedisDBHelmTests(unittest.TestCase):
    def test_collector_redis_db_matches_backend_worker_redis_url(self):
        cases = [
            (
                "bundled-default-even-with-gateway-db-4",
                [
                    "-f",
                    str(CHART / "examples" / "bundled.yaml"),
                    "--set",
                    "agentccGateway.redis.db=4",
                    "--set",
                    "agentccGateway.replicas=2",
                ],
                "0",
            ),
            (
                "external-redis-default",
                [
                    "-f",
                    str(CHART / "examples" / "external.yaml"),
                ],
                "0",
            ),
            (
                "config-extra-env-redis-url-override",
                [
                    "-f",
                    str(CHART / "examples" / "bundled.yaml"),
                    "--set-string",
                    "config.extraEnv.REDIS_URL=redis://custom-redis:6379/5",
                ],
                "5",
            ),
            (
                "config-extra-env-rediss-with-query-params",
                [
                    "-f",
                    str(CHART / "examples" / "bundled.yaml"),
                    "--set-string",
                    "config.extraEnv.REDIS_URL=rediss://:pass@custom-redis:6380/7?ssl_cert_reqs=required",
                ],
                "7",
            ),
            (
                "config-extra-env-redis-url-without-db-path",
                [
                    "-f",
                    str(CHART / "examples" / "bundled.yaml"),
                    "--set-string",
                    "config.extraEnv.REDIS_URL=redis://custom-redis:6379",
                ],
                "0",
            ),
            (
                "backend-extra-env-redis-url-override",
                [
                    "-f",
                    str(CHART / "examples" / "bundled.yaml"),
                    "--set-string",
                    "backend.extraEnv.REDIS_URL=redis://backend-redis:6379/3",
                ],
                "3",
            ),
            (
                "worker-extra-env-redis-url-override",
                [
                    "-f",
                    str(CHART / "examples" / "bundled.yaml"),
                    "--set-string",
                    "worker.extraEnv.REDIS_URL=redis://worker-redis:6379/6",
                ],
                "6",
            ),
        ]
        for label, extra_args, expected_db in cases:
            with self.subTest(case=label):
                docs = _render_chart(*extra_args)
                collector_env = _deployment_env(docs, "fi-collector")
                backend_env = _deployment_env(docs, "backend")

                self.assertEqual(collector_env["FI_AUTH_REDIS_DB"], expected_db)
                if "worker-extra-env" not in label:
                    self.assertEqual(_redis_db(backend_env["REDIS_URL"]), expected_db)


if __name__ == "__main__":
    unittest.main()
