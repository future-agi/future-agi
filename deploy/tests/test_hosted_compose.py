"""Validation tests for deploy/docker-compose.hosted.yml."""

from __future__ import annotations

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
HOSTED_COMPOSE = ROOT / "deploy" / "docker-compose.hosted.yml"


class HostedComposeTests(unittest.TestCase):
    def test_hosted_compose_is_valid_hardened_manifest(self):
        data = yaml.safe_load(HOSTED_COMPOSE.read_text(encoding="utf-8"))
        services = data["services"]
        self.assertEqual(set(services), {"backend", "agentcc-gateway", "worker"})

        for name, svc in services.items():
            self.assertNotIn("ports", svc, f"{name} must not publish host ports")
            self.assertIn("@${", svc["image"], f"{name} image must be digest-pinned")
            env = svc["environment"]
            self.assertEqual(env["AGENTCC_DEPLOYMENT_PROFILE"], "hosted")
            self.assertEqual(str(env["AGENTCC_REDIS_DB"]), "4")

        self.assertEqual(services["backend"]["environment"]["NO_STARTUP_DB_MUTATIONS"], "true")
        self.assertEqual(services["worker"]["profiles"], ["resume-workers-after-acceptance"])

        gw_volumes = services["agentcc-gateway"]["volumes"]
        self.assertTrue(any("config.hosted.example.yaml" in v for v in gw_volumes))
        config_path = (HOSTED_COMPOSE.parent / "../agentcc-gateway/config.hosted.example.yaml").resolve()
        self.assertTrue(config_path.is_file(), f"missing mounted config: {config_path}")
