"""Only the browser- and SDK-facing services listen beyond 127.0.0.1."""

import json
import os
import subprocess
import unittest
from pathlib import Path

from compose_test_tools import compose_command

ROOT = Path(__file__).resolve().parents[2]

# What the dev overlay requires to render; placeholders, never real values.
DEV_OVERLAY_ENV = {
    "ALK_HOST_WORKSPACE_ROOT": "/compose-contract/workspace",
    "FI_API_KEY": "compose-contract-api-key",
    "FI_SECRET_KEY": "compose-contract-secret-key",
}


def beyond_loopback(*files: str, **env_overrides: str) -> tuple[set[str], set[str]]:
    env = {key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ}
    env["COMPOSE_PROFILES"] = "all"
    env.update(env_overrides)
    args = ["--env-file", os.devnull]
    for name in files:
        args += ["-f", name]
    result = subprocess.run(
        [*compose_command(), *args, "config", "--format", "json"],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=120,
    )
    if result.returncode:
        raise AssertionError(result.stderr)
    services = json.loads(result.stdout)["services"]
    beyond = {
        name
        for name, service in services.items()
        for port in service.get("ports") or []
        if port.get("host_ip") != "127.0.0.1"
    }
    return set(services), beyond


class DistributedHostPortTest(unittest.TestCase):
    def test_only_the_public_services_listen_beyond_loopback(self):
        services, beyond = beyond_loopback("docker-compose.distributed.yml")
        self.assertTrue({"temporal-ui", "peerdb-ui", "serving"} <= services)
        self.assertEqual(beyond, {"backend"})

    def test_ui_and_gateway_bind_vars_override_loopback_and_persist_on_update(self):
        from deploy.update.envfile import render_changes

        services, beyond = beyond_loopback(
            "docker-compose.distributed.yml",
            FI_UI_BIND="0.0.0.0",
            FI_GATEWAY_BIND="0.0.0.0",
        )
        self.assertIn("frontend", services)
        self.assertEqual(beyond, {"frontend", "backend", "agentcc-gateway"})

        # Empty bind values preserve dual-stack (IPv4 + IPv6) publishing without host_ip.
        services, beyond = beyond_loopback(
            "docker-compose.distributed.yml",
            FI_UI_BIND="",
            FI_GATEWAY_BIND="",
        )
        self.assertEqual(beyond, {"frontend", "backend", "agentcc-gateway"})

        # Updater version rewrites preserve operator bind interface settings in .env.
        env_before = "FUTURE_AGI_VERSION=v1.65.0\nFI_UI_BIND=0.0.0.0\nFI_GATEWAY_BIND=0.0.0.0\n"
        env_after = render_changes(env_before, {"FUTURE_AGI_VERSION": "v1.66.0"})
        self.assertIn("FI_UI_BIND=0.0.0.0\n", env_after)
        self.assertIn("FI_GATEWAY_BIND=0.0.0.0\n", env_after)

    def test_the_dev_overlay_keeps_datastores_and_ops_ports_on_loopback(self):
        services, beyond = beyond_loopback(
            "docker-compose.distributed.yml",
            "docker-compose.distributed.dev.yml",
            **DEV_OVERLAY_ENV,
        )
        self.assertTrue({"postgres", "pgbouncer", "temporal-ui", "backend"} <= services)
        self.assertEqual(beyond, {"frontend", "dev-api-proxy"})
