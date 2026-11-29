"""Only the browser- and SDK-facing services listen beyond 127.0.0.1."""

import json
import os
import subprocess
import unittest
from pathlib import Path

from compose_test_tools import compose_command

ROOT = Path(__file__).resolve().parents[2]


class DistributedHostPortTest(unittest.TestCase):
    def test_only_the_public_services_listen_beyond_loopback(self):
        env = {key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ}
        env["COMPOSE_PROFILES"] = "all"
        args = ["--env-file", os.devnull, "-f", "docker-compose.distributed.yml"]
        result = subprocess.run(
            [*compose_command(), *args, "config", "--format", "json"],
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        services = json.loads(result.stdout)["services"]
        self.assertTrue({"temporal-ui", "peerdb-ui", "serving"} <= set(services))
        beyond = {
            name
            for name, service in services.items()
            for port in service.get("ports") or []
            if port.get("host_ip") != "127.0.0.1"
        }
        self.assertEqual(beyond, {"frontend", "backend", "agentcc-gateway"})
