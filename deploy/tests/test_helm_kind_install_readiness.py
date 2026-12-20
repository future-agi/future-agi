"""Regression tests for the bundled-datastore Helm kind install readiness contract.

Covers the v1.68.0 kind install deadlock where `helm upgrade --install --wait`
waited on agentcc-gateway `/readyz` before running the post-install bootstrap
Job, while backend returned 503 `initializing` instead of `migrations_pending`
on authenticated `/agentcc/api-keys/bulk/`.
"""

from __future__ import annotations

import copy
import importlib.util
import shutil
import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy/helm/futureagi"
RENDERED_CHECKS_PATH = CHART / "hack/rendered_checks.py"


# helm template cannot read a generated FI_API_SECRET_PEPPER back, so the
# chart refuses to render without one ("API key pepper" in the chart README).
RENDER_ONLY_PEPPER = ["--set-string", "secrets.apiSecretPepper=render-only-test-pepper-never-applied-00"]


def _load_rendered_checks():
    spec = importlib.util.spec_from_file_location(
        "helm_rendered_checks", RENDERED_CHECKS_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _render_bundled_kind_smoke() -> list[dict]:
    helm = shutil.which("helm")
    if helm is None:
        raise unittest.SkipTest("helm binary not installed")
    proc = subprocess.run(
        [
            helm,
            "template",
            "futureagi",
            str(CHART),
            "-f",
            str(CHART / "examples/bundled.yaml"),
            "-f",
            str(CHART / "ci/telemetry-loopback.yaml"),
            "--set",
            "bootstrap.admin.existingSecret=smoke-admin",
            *RENDER_ONLY_PEPPER,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if proc.returncode != 0:
        raise AssertionError(f"helm template failed: {proc.stderr}")
    return [doc for doc in yaml.safe_load_all(proc.stdout) if isinstance(doc, dict)]


class HelmKindInstallReadinessTests(unittest.TestCase):
    def test_bundled_kind_smoke_render_wires_bootstrap_and_gateway_sync_contract(
        self,
    ) -> None:
        helm = shutil.which("helm")
        if helm is None:
            self.skipTest("helm binary not installed")
        lint = subprocess.run(
            [
                helm,
                "lint",
                "--strict",
                str(CHART),
                "-f",
                str(CHART / "examples/bundled.yaml"),
                "-f",
                str(CHART / "ci/telemetry-loopback.yaml"),
                "--set",
                "bootstrap.admin.existingSecret=smoke-admin",
                *RENDER_ONLY_PEPPER,
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        self.assertEqual(lint.returncode, 0, lint.stdout + lint.stderr)

        docs = _render_bundled_kind_smoke()
        checks = _load_rendered_checks()
        self.assertEqual(
            checks.check_bundled_gateway_bootstrap_readiness("bundled-kind", docs),
            [],
        )

        # Negative regression checks: dropping STARTUP_SCHEMA_GUARD_ENABLED or
        # mismatching AGENTCC_ADMIN_TOKEN Secret refs must be caught statically.
        broken_guard = copy.deepcopy(docs)
        for doc in broken_guard:
            if doc["kind"] == "Deployment" and checks.component(doc) == "backend":
                for container in checks.containers(doc):
                    for item in container.get("env") or []:
                        if item.get("name") == "STARTUP_SCHEMA_GUARD_ENABLED":
                            item["value"] = "false"
        guard_failures = checks.check_bundled_gateway_bootstrap_readiness(
            "broken-guard", broken_guard
        )
        self.assertTrue(
            any("STARTUP_SCHEMA_GUARD_ENABLED" in msg for msg in guard_failures),
            guard_failures,
        )

        broken_token = copy.deepcopy(docs)
        for doc in broken_token:
            if (
                doc["kind"] == "Deployment"
                and checks.component(doc) == "agentcc-gateway"
            ):
                for container in checks.containers(doc):
                    for item in container.get("env") or []:
                        if item.get("name") == "AGENTCC_ADMIN_TOKEN":
                            item["valueFrom"]["secretKeyRef"]["name"] = "wrong-secret"
        token_failures = checks.check_bundled_gateway_bootstrap_readiness(
            "broken-token", broken_token
        )
        self.assertTrue(
            any("AGENTCC_ADMIN_TOKEN" in msg for msg in token_failures),
            token_failures,
        )

        broken_probe = copy.deepcopy(docs)
        for doc in broken_probe:
            if doc["kind"] == "Deployment" and checks.component(doc) == "backend":
                for container in checks.containers(doc):
                    if container.get("name") == "backend":
                        container["readinessProbe"]["httpGet"]["path"] = "/readyz/"
        probe_failures = checks.check_bundled_gateway_bootstrap_readiness(
            "broken-probe", broken_probe
        )
        self.assertTrue(
            any("must probe /health/" in msg for msg in probe_failures),
            probe_failures,
        )

    def test_backend_and_gateway_share_migrations_pending_handshake_contract(
        self,
    ) -> None:
        middleware = (ROOT / "futureagi/tfc/middleware/schema_readiness.py").read_text()
        self.assertIn(
            'GATEWAY_API_KEYS_BULK_PATH = "/agentcc/api-keys/bulk/"', middleware
        )
        self.assertIn('MIGRATIONS_PENDING_CODE = "migrations_pending"', middleware)
        self.assertIn("schema_readiness.has_no_migrations_table()", middleware)

        checker = (ROOT / "futureagi/tfc/schema_readiness.py").read_text()
        self.assertIn("def has_no_migrations_table(self) -> bool:", checker)
        self.assertIn(
            "with self._lock:", checker.split("def has_no_migrations_table")[1]
        )
        self.assertIn("_is_gateway_admin_token(request)", middleware)

        gateway_sync = (ROOT / "agentcc-gateway/internal/auth/sync.go").read_text()
        self.assertIn(
            'const MigrationsPendingCode = "migrations_pending"', gateway_sync
        )
        self.assertIn("isMigrationsPending(", gateway_sync)
