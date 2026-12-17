"""Verify Helm wiring for Omega backend, worker, bootstrap, frontend, and NetworkPolicy."""

from __future__ import annotations

import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
CHART = REPO_ROOT / "deploy" / "helm" / "futureagi"
HACK_DIR = CHART / "hack"
if str(HACK_DIR) not in sys.path:
    sys.path.insert(0, str(HACK_DIR))

import rendered_omega_checks as roc


def _helm_template(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["helm", "template", "futureagi", str(CHART), "-n", "futureagi", *args],
        check=check,
        capture_output=True,
        text=True,
    )


def _load_docs(stdout: str) -> list[dict]:
    return [doc for doc in yaml.safe_load_all(stdout) if doc]


def _env_map(container: dict) -> dict[str, dict]:
    return {entry["name"]: entry for entry in container.get("env", [])}


@unittest.skipUnless(shutil.which("helm"), "helm binary not installed")
class TestHelmOmegaWiring(unittest.TestCase):
    def test_omega_enabled_wires_backend_workers_bootstrap_frontend_and_netpol(
        self,
    ) -> None:
        proc = _helm_template(
            "-f",
            str(CHART / "examples" / "external.yaml"),
            "-f",
            str(CHART / "examples" / "ingress.yaml"),
            "-f",
            str(CHART / "ci" / "omega.yaml"),
        )
        docs = _load_docs(proc.stdout)
        errors = roc.check_omega(docs) + roc.check_sender_label("omega", docs)
        self.assertEqual(errors, [], "\n".join(errors))

        backend = next(
            d
            for d in docs
            if d["kind"] == "Deployment"
            and d["metadata"]["name"] == "futureagi-backend"
        )
        backend_container = next(
            c
            for c in backend["spec"]["template"]["spec"]["containers"]
            if c["name"] == "backend"
        )
        benv = _env_map(backend_container)
        self.assertEqual(
            benv["OMEGA_EE_INTERNAL_URL"]["value"],
            "https://omega-os.omega.svc:8443",
        )

        frontend = next(
            d
            for d in docs
            if d["kind"] == "Deployment"
            and d["metadata"]["name"] == "futureagi-frontend"
        )
        fenv = _env_map(frontend["spec"]["template"]["spec"]["containers"][0])
        self.assertEqual(fenv["VITE_OMEGA_CONSOLE"]["value"], "1")
        self.assertEqual(
            fenv["VITE_OMEGA_CONSOLE_URL"]["value"],
            "https://console.futureagi.example.com/omega/console/?embed=1",
        )

    def test_omega_disabled_omits_all_omega_objects_and_env(self) -> None:
        proc = _helm_template("-f", str(CHART / "examples" / "bundled.yaml"))
        docs = _load_docs(proc.stdout)
        errors = roc.check_omega_absent("bundled", docs) + roc.check_sender_label(
            "bundled", docs
        )
        self.assertEqual(errors, [], "\n".join(errors))
        self.assertNotIn("OMEGA_EE_INTERNAL_URL", proc.stdout)
        self.assertNotIn("OMEGA_EE_INTERNAL_TOKEN", proc.stdout)

    def test_omega_disabled_with_extra_env_from_pins_reserved_vars_blank(self) -> None:
        proc = _helm_template(
            "-f",
            str(CHART / "examples" / "bundled.yaml"),
            "--set",
            "config.extraEnvFrom[0].configMapRef.name=external-config",
        )
        docs = _load_docs(proc.stdout)
        errors = roc.check_omega_absent(
            "extra-env-from", docs
        ) + roc.check_sender_label("extra-env-from", docs)
        self.assertEqual(errors, [], "\n".join(errors))

        for kind, name, cname in (
            ("Deployment", "futureagi-backend", "backend"),
            ("Deployment", "futureagi-worker", "worker"),
            ("Job", "futureagi-bootstrap", "bootstrap"),
        ):
            doc = next(
                d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name
            )
            container = next(
                c
                for c in doc["spec"]["template"]["spec"]["containers"]
                if c["name"] == cname
            )
            env = _env_map(container)
            for reserved in roc.RESERVED_ENV:
                self.assertIn(reserved, env, f"{name} missing pin for {reserved}")
                self.assertEqual(env[reserved]["value"], "")

    def test_explicit_omega_ee_internal_url_and_token_render_on_backend_and_workers(
        self,
    ) -> None:
        proc = _helm_template(
            "-f",
            str(CHART / "examples" / "bundled.yaml"),
            "--set",
            "config.omegaEeInternalUrl=https://omega-ee.internal:8443",
            "--set",
            "secrets.omegaEeInternalToken=test-ee-internal-token",
        )
        docs = _load_docs(proc.stdout)
        for name, cname in (
            ("futureagi-backend", "backend"),
            ("futureagi-worker", "worker"),
        ):
            dep = next(
                d
                for d in docs
                if d["kind"] == "Deployment" and d["metadata"]["name"] == name
            )
            env = _env_map(
                next(
                    c
                    for c in dep["spec"]["template"]["spec"]["containers"]
                    if c["name"] == cname
                )
            )
            self.assertEqual(
                env["OMEGA_EE_INTERNAL_URL"]["value"],
                "https://omega-ee.internal:8443",
            )
            self.assertEqual(
                env["OMEGA_EE_INTERNAL_TOKEN"]["valueFrom"]["secretKeyRef"],
                {"name": "futureagi-secrets", "key": "OMEGA_EE_INTERNAL_TOKEN"},
            )
        secret = next(
            d
            for d in docs
            if d["kind"] == "Secret" and d["metadata"]["name"] == "futureagi-secrets"
        )
        self.assertIn("OMEGA_EE_INTERNAL_TOKEN", secret["data"])

    def test_validation_refuses_reserved_env_and_manual_sender_label(self) -> None:
        bad_env = _helm_template(
            "-f",
            str(CHART / "examples" / "bundled.yaml"),
            "--set",
            "backend.extraEnv.OMEGA_HOST_EVENTS_URL=https://evil.example/host/events",
            check=False,
        )
        self.assertNotEqual(bad_env.returncode, 0)
        self.assertIn("omega:", bad_env.stderr)

        bad_label = _helm_template(
            "-f",
            str(CHART / "examples" / "bundled.yaml"),
            "--set-string",
            r"backend.podLabels.omega\.futureagi\.ai/host-events-sender=true",
            check=False,
        )
        self.assertNotEqual(bad_label.returncode, 0)
        self.assertIn("omega.futureagi.ai/host-events-sender", bad_label.stderr)


if __name__ == "__main__":
    unittest.main()
