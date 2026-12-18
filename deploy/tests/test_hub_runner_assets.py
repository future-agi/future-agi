"""Validation tests for deploy/hub-runner assets."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
HUB_RUNNER = ROOT / "deploy" / "hub-runner"


class HubRunnerAssetsTests(unittest.TestCase):
    def test_daemon_json_requires_runsc_default_runtime(self):
        data = json.loads((HUB_RUNNER / "daemon.json").read_text(encoding="utf-8"))
        self.assertEqual(data["default-runtime"], "runsc")
        self.assertIn("runsc", data["runtimes"])
        self.assertEqual(data["runtimes"]["runsc"]["path"], "/usr/local/bin/runsc")

    def test_dockerfile_pins_dind_digest_and_verifies_gvisor_sha512(self):
        text = (HUB_RUNNER / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("@sha256:", text)
        self.assertIn("sha512sum -c -", text)
        self.assertIn("COPY daemon.json /etc/docker/daemon.json", text)
        self.assertIn("DOCKER_TLS_CERTDIR=/certs", text)
        self.assertIn("HEALTHCHECK", text)

    def test_compose_file_configures_privileged_mtls_runner(self):
        data = yaml.safe_load((HUB_RUNNER / "docker-compose.yml").read_text(encoding="utf-8"))
        runner = data["services"]["hub-runner"]
        self.assertTrue(runner["privileged"])
        self.assertEqual(runner["userns_mode"], "host")
        self.assertIn("DOCKER_TLS_SAN", runner["environment"])
        self.assertTrue(any("2376:2376" in str(p) for p in runner["ports"]))
        for vol in ("hub-runner-ca", "hub-runner-server", "hub-runner-client", "hub-runner-data"):
            self.assertIn(vol, data["volumes"])
