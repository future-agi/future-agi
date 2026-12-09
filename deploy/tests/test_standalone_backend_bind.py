"""The Django API's host port binds loopback unless the operator widens it.

OME-609: the API was published as "${BACKEND_PORT:-8000}:8000", i.e. on every
host interface, so anyone who could reach the host could reach Django
directly, around whatever proxy, TLS or identity-aware edge the operator put
in front. The default is now 127.0.0.1; BACKEND_BIND widens it, by name
(e.g. BACKEND_BIND=0.0.0.0 for a browser on another machine without a
reverse proxy). An empty value keeps loopback: there is no silent 0.0.0.0.

Covers every Compose file that publishes the Django API itself: the default
(standalone) stack, its dev overlay (which replaces the app's ports with
!override, so it must repeat the bind), and the Distributed stack.
deploy/dev-api-proxy (docker-compose.distributed.dev.yml) is an nginx in
front of Django for the shared DEV environment's public API and is not this
publish.

Compose rendering only (`docker compose config`); no services, no daemon.
"""

from __future__ import annotations

import json
import os
import subprocess
import unittest
from pathlib import Path

if __package__:
    from .compose_test_tools import compose_command
    from .test_observed_catalog_compose import DEV_OVERLAY_ENV
else:
    from compose_test_tools import compose_command
    from test_observed_catalog_compose import DEV_OVERLAY_ENV

ROOT = Path(__file__).resolve().parents[2]

# (stack name, compose files, service, container port of the Django API)
STACKS = (
    ("standalone (default)", ("docker-compose.yml",), "app", 8000),
    ("standalone dev", ("docker-compose.yml", "docker-compose.dev.yml"), "app", 8000),
    ("distributed", ("docker-compose.distributed.yml",), "backend", 80),
)


def render(files: tuple[str, ...], **overrides: str) -> dict:
    # Never inherit the caller's .env, credentials or BACKEND_* settings.
    env = {key: value for key, value in os.environ.items() if key in ("PATH", "HOME", "DOCKER_CONTEXT")}
    env.update(DEV_OVERLAY_ENV)
    env.update(overrides)
    args = [*compose_command(), "--env-file", os.devnull]
    for name in files:
        args.extend(["-f", name])
    result = subprocess.run(
        [*args, "config", "--format", "json"],
        cwd=ROOT, env=env, text=True, capture_output=True, timeout=120,
    )
    if result.returncode:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout)


def api_publish(files: tuple[str, ...], service: str, target: int, **overrides: str) -> dict:
    ports = render(files, **overrides)["services"][service].get("ports") or []
    matches = [port for port in ports if port.get("target") == target and port.get("published")]
    if len(matches) != 1:
        raise AssertionError(f"{service}: expected one host publish of :{target}, got {ports}")
    return matches[0]


class BackendLoopbackBindTests(unittest.TestCase):
    def test_the_api_binds_loopback_by_default(self):
        for name, files, service, target in STACKS:
            with self.subTest(stack=name):
                port = api_publish(files, service, target)
                self.assertEqual(port.get("host_ip"), "127.0.0.1", f"{name}: {port}")
                self.assertEqual(port["published"], "8000")

    def test_an_empty_bind_host_is_still_loopback(self):
        for name, files, service, target in STACKS:
            with self.subTest(stack=name):
                port = api_publish(files, service, target, BACKEND_BIND="")
                self.assertEqual(port.get("host_ip"), "127.0.0.1", f"{name}: {port}")

    def test_the_port_setting_keeps_the_loopback_bind(self):
        for name, files, service, target in STACKS:
            with self.subTest(stack=name):
                port = api_publish(files, service, target, BACKEND_PORT="8100")
                self.assertEqual((port.get("host_ip"), port["published"]), ("127.0.0.1", "8100"))

    def test_the_bind_host_setting_widens_it_by_name(self):
        for name, files, service, target in STACKS:
            for host in ("0.0.0.0", "192.0.2.10"):
                with self.subTest(stack=name, host=host):
                    port = api_publish(files, service, target, BACKEND_BIND=host)
                    self.assertEqual(port.get("host_ip"), host, f"{name}: {port}")

    def test_the_bind_host_setting_is_documented(self):
        reference = (ROOT / "deploy/env-reference.toml").read_text(encoding="utf-8")
        self.assertIn('keys = ["BACKEND_BIND"]', reference)


# bin/install's closing summary, with .env, the LAN address and the public
# address stubbed: no network, no Docker.
SUMMARY = r"""
set -u
source bin/lib/env.sh
source bin/lib/summary.sh
env_text() { case "$1" in VITE_HOST_API) printf '%s' "$FAKE_HOST_API";; BACKEND_BIND) printf '%s' "$FAKE_BIND";; esac; }
detect_lan_ip() { echo 192.0.2.5; }
detect_public_ip() { :; }
say() { printf '%s\n' "$*"; }
BOLD= DIM= RESET= GREEN= YELLOW= DC="docker compose" APP_SVC=app DISTRIBUTED=0 FROM_SOURCE=0
LOG_FILE=/dev/null USER_EMAIL=a@example.test ACCOUNT_STATE=x ACCOUNT_CREATED=c ACCOUNT_EXISTS=e ACCOUNT_FAILED=f
print_summary 3000 8000
"""


def summary(host_api: str, bind: str = "") -> str:
    env = {key: value for key, value in os.environ.items() if key in ("PATH", "HOME")}
    env.update(FAKE_HOST_API=host_api, FAKE_BIND=bind)
    result = subprocess.run(
        ["bash", "-c", SUMMARY], cwd=ROOT, env=env, text=True, capture_output=True, timeout=60,
    )
    return result.stdout + result.stderr


class InstallerSummaryTests(unittest.TestCase):
    def test_the_other_devices_hint_names_the_bind(self):
        for host_api in ("", "http://localhost:8000"):
            with self.subTest(host_api=host_api):
                self.assertIn(
                    "set VITE_HOST_API=http://192.0.2.5:8000 and BACKEND_BIND=0.0.0.0 in .env",
                    summary(host_api),
                )

    def test_a_host_api_on_the_loopback_port_is_flagged(self):
        # What the installer told users to set before the API bound loopback.
        for host_api in ("http://192.0.2.5:8000", "http://futureagi.lan:8000/"):
            with self.subTest(host_api=host_api):
                text = summary(host_api)
                self.assertIn("the API listens on 127.0.0.1 only", text)
                self.assertNotIn("Other devices on your network", text)

    def test_a_widened_bind_or_a_proxy_url_is_not_flagged(self):
        for host_api, bind in (
            ("http://192.0.2.5:8000", "0.0.0.0"),
            ("https://api.example.com", ""),
            ("http://192.0.2.5:18000", ""),
        ):
            with self.subTest(host_api=host_api, bind=bind):
                text = summary(host_api, bind)
                self.assertNotIn("127.0.0.1 only", text)
                self.assertIn("Other devices on your network: http://192.0.2.5:3000", text)


if __name__ == "__main__":
    unittest.main()
