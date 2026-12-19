"""Verify OMEGA_EE_INTERNAL_URL/TOKEN Helm and Compose wiring."""

from __future__ import annotations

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


class TestOmegaEeInternalEnvWiring(unittest.TestCase):
    def test_compose_files_forward_omega_ee_internal_vars(self) -> None:
        standalone = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())
        app_env = standalone["services"]["app"]["environment"]
        self.assertEqual(app_env["OMEGA_EE_INTERNAL_URL"], "${OMEGA_EE_INTERNAL_URL:-}")
        self.assertEqual(
            app_env["OMEGA_EE_INTERNAL_TOKEN"], "${OMEGA_EE_INTERNAL_TOKEN:-}"
        )

        dist = yaml.safe_load(
            (REPO_ROOT / "docker-compose.distributed.yml").read_text()
        )
        backend_env = dist["x-backend-env"]
        self.assertEqual(
            backend_env["OMEGA_EE_INTERNAL_URL"], "${OMEGA_EE_INTERNAL_URL:-}"
        )
        self.assertEqual(
            backend_env["OMEGA_EE_INTERNAL_TOKEN"], "${OMEGA_EE_INTERNAL_TOKEN:-}"
        )

    @unittest.skipUnless(shutil.which("helm"), "helm binary not installed")
    def test_helm_renders_omega_ee_internal_url_and_secret_token(self) -> None:
        default_proc = subprocess.run(
            [
                "helm",
                "template",
                "futureagi",
                str(CHART),
                "-f",
                str(CHART / "examples" / "bundled.yaml"),
                *RENDER_ONLY_PEPPER,
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertNotIn("OMEGA_EE_INTERNAL_URL", default_proc.stdout)
        self.assertNotIn("OMEGA_EE_INTERNAL_TOKEN", default_proc.stdout)

        set_proc = subprocess.run(
            [
                "helm",
                "template",
                "futureagi",
                str(CHART),
                "-f",
                str(CHART / "examples" / "bundled.yaml"),
                *RENDER_ONLY_PEPPER,
                "--set",
                "config.omegaEeInternalUrl=https://omega-ee.internal:8443",
                "--set",
                "secrets.omegaEeInternalToken=test-ee-internal-token",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        docs = [d for d in yaml.safe_load_all(set_proc.stdout) if d]
        backend = next(
            d
            for d in docs
            if d.get("kind") == "Deployment"
            and d["metadata"]["name"] == "futureagi-backend"
        )
        env = backend["spec"]["template"]["spec"]["containers"][0]["env"]
        by_name = {entry["name"]: entry for entry in env}
        self.assertEqual(
            by_name["OMEGA_EE_INTERNAL_URL"]["value"],
            "https://omega-ee.internal:8443",
        )
        self.assertEqual(
            by_name["OMEGA_EE_INTERNAL_TOKEN"]["valueFrom"]["secretKeyRef"],
            {"name": "futureagi-secrets", "key": "OMEGA_EE_INTERNAL_TOKEN"},
        )
        secrets_doc = next(
            d
            for d in docs
            if d.get("kind") == "Secret"
            and d["metadata"]["name"] == "futureagi-secrets"
        )
        self.assertIn("OMEGA_EE_INTERNAL_TOKEN", secrets_doc["data"])


if __name__ == "__main__":
    unittest.main()
