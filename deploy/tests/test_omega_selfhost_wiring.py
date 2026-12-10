"""Self-host release integrity and Omega Console/Gateway wiring tests.

Covers OME-1628 (standalone pinned image tag & Redis 6380 mismatch diagnostic),
OME-1633 (Embedded Console nginx proxy, compose wiring, and Helm console URL),
and OME-1654/OME-1672 (default self-host route policy & deployment engine docs).
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[2]


class StandaloneComposePinTests(unittest.TestCase):
    def test_standalone_compose_pins_non_floating_release_tags(self):
        compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
        app_image = compose["services"]["app"]["image"]
        serving_image = compose["services"]["serving"]["image"]

        self.assertNotIn(":-latest", app_image)
        self.assertRegex(
            app_image,
            r"^futureagi/standalone:\$\{FUTURE_AGI_VERSION:-v\d+\.\d+\.\d+\}$",
        )
        self.assertNotIn(":-latest", serving_image)
        self.assertRegex(
            serving_image,
            r"^futureagi/serving:\$\{SERVING_VERSION:-v\d+\.\d+\.\d+\}$",
        )

    def test_release_please_tracks_docker_compose_version_pins(self):
        cfg = json.loads((ROOT / "release-please-config.json").read_text(encoding="utf-8"))
        extra_files = cfg["packages"]["."]["extra-files"]
        self.assertIn({"type": "generic", "path": "docker-compose.yml"}, extra_files)
        text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertGreaterEqual(text.count("# x-release-please-start-version"), 2)
        self.assertGreaterEqual(text.count("# x-release-please-end"), 2)

    def test_standalone_compose_renders_valid_config(self):
        try:
            from .compose_test_tools import compose_command
        except ImportError:
            from compose_test_tools import compose_command

        env = {
            **{k: v for k, v in os.environ.items() if k in ("PATH", "HOME")},
            "SECRET_KEY": "test-secret-key",
            "FI_API_SECRET_PEPPER": "test-pepper-value",
            "FI_COLLECTOR_MEDIA_SECRET": "test-media-secret",
            "REDIS_PASSWORD": "testredispassword",
            "MINIO_ROOT_PASSWORD": "testminiopassword",
            "PG_PASSWORD": "testpgpassword",
            "CH_PASSWORD": "testchpassword",
            "PROPERTY_CATALOG_API_PASSWORD": "testcatalogreader",
            "PROPERTY_CATALOG_CONSUMER_PASSWORD": "testcatalogwriter",
        }
        rendered = subprocess.run(
            [*compose_command(), "-f", "docker-compose.yml", "config", "--format", "json"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        data = json.loads(rendered.stdout)
        app_svc = data["services"]["app"]
        self.assertNotIn(":latest", app_svc["image"])
        self.assertIn("127.0.0.1:6380", app_svc["environment"]["REDIS_URL"])
        self.assertIn("VITE_OMEGA_CONSOLE_URL", app_svc["environment"])
        self.assertEqual(app_svc["environment"]["SIGNUP_MODE"], "auto")
        self.assertEqual(app_svc["environment"]["OMEGA_SELFHOST_DEFAULT_ADMIT"], "true")


class OmegaConsoleProxyAndHelmWiringTests(unittest.TestCase):
    def test_nginx_example_proxies_console_api_and_websockets_without_query_logs(self):
        conf = (ROOT / "services/omega-gateway/config/nginx.conf.example").read_text(
            encoding="utf-8"
        )
        self.assertIn("location /omega/console/", conf)
        self.assertIn("location /omega/api/", conf)
        self.assertIn("location /ws/", conf)
        self.assertIn("proxy_buffering off;", conf)
        self.assertIn("Upgrade $http_upgrade;", conf)
        # Access log on /omega/api must log $uri, never $request (contains query tokens).
        self.assertIn('"$request_method $uri $server_protocol"', conf)
        self.assertNotIn("$request\"", conf)

    def test_helm_frontend_wires_console_url_when_console_origin_enabled(self):
        template = (
            ROOT / "deploy/helm/futureagi/templates/frontend/deployment.yaml"
        ).read_text(encoding="utf-8")
        self.assertIn("VITE_OMEGA_CONSOLE_URL", template)
        self.assertIn("futureagi.omega.consoleOrigin", template)

    def test_selfhost_gateway_compose_validates_cleanly(self):
        try:
            from .compose_test_tools import compose_command
        except ImportError:
            from compose_test_tools import compose_command

        env = {
            **{k: v for k, v in os.environ.items() if k in ("PATH", "HOME")},
            "OMEGA_ASSERTION_JWKS_FILE": "/tmp/omega-issuer.jwks.json",
            "OMEGA_HOST_EVENTS_SECRETS_FILE": "/tmp/omega-host-events-secrets.json",
            "OMEGA_CONSOLE_STATIC_DIR": "/tmp/omega-console-dist",
        }
        res = subprocess.run(
            [
                *compose_command(),
                "-f",
                "services/omega-gateway/docker-compose.selfhost.yml",
                "config",
                "--quiet",
            ],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_installation_guide_covers_console_proxy_policy_and_deploy_engine(self):
        guide = (ROOT / "INSTALLATION.md").read_text(encoding="utf-8")
        for needle in (
            "OMEGA_GATEWAY_ROUTE_POLICY_FILE",
            "OMEGA_HOST_EVENTS_SECRETS_FILE",
            "services/omega-gateway/config/selfhost-route-policy.json",
            "services/omega-gateway/scripts/init-selfhost.sh",
            "/omega/console/",
            "/omega/api/",
            "/ws/",
            "VITE_OMEGA_CONSOLE_URL",
            "OMEGA_DEPLOYMENTS_PREVIEW=accept",
            "deploy/selfhost/README.md",
            "SIGNUP_MODE",
            "AUTH_DISABLE_SIGNUP",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, guide)


if __name__ == "__main__":
    unittest.main()
