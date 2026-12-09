"""The connectors runtime's two compose settings: off unless the operator sets them.

Backend and workers read AGENTCC_CONNECTORS_RUNTIME_URL (Django serves
FutureAGI's REST apps only with it); the gateway reads
AGENTCC_CONNECTORS_RUNTIME_ADDR, its one scoped dial to the runtime. Both
default empty, and no service gets a broad private allow for the runtime.
Static checks; no daemon needed.
"""

from __future__ import annotations

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "docker-compose.distributed.yml"
URL = "AGENTCC_CONNECTORS_RUNTIME_URL"
ADDR = "AGENTCC_CONNECTORS_RUNTIME_ADDR"


def env_of(service: dict) -> dict:
    env = service.get("environment") or {}
    if isinstance(env, list):
        return dict(item.split("=", 1) if "=" in item else (item, "") for item in env)
    return env


class ConnectorsRuntimeEnvTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]

    def test_backend_and_workers_read_the_runtime_url_empty_by_default(self) -> None:
        for name in ("backend", "worker"):
            self.assertEqual(env_of(self.services[name]).get(URL), "${%s:-}" % URL, name)

    def test_the_gateway_reads_the_scoped_runtime_address_empty_by_default(self) -> None:
        self.assertEqual(env_of(self.services["agentcc-gateway"]).get(ADDR), "${%s:-}" % ADDR)

    def test_only_the_gateway_gets_the_runtime_address(self) -> None:
        holders = sorted(n for n, s in self.services.items() if ADDR in env_of(s))
        self.assertEqual(holders, ["agentcc-gateway"])

    def test_no_service_gets_a_broad_private_allow_for_the_runtime(self) -> None:
        for name, service in self.services.items():
            value = str(env_of(service).get("AGENTCC_MCP_EGRESS_PRIVATE_ALLOW", ""))
            self.assertNotIn("agentcc-connectors", value, name)


if __name__ == "__main__":
    unittest.main()
