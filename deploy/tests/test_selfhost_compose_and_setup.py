"""Tests for standalone compose image pinning, runtime UI env forwarding, and production setup secrets."""

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


# helm template cannot read a generated FI_API_SECRET_PEPPER back, so the
# chart refuses to render without one ("API key pepper" in the chart README).
RENDER_ONLY_PEPPER = ["--set-string", "secrets.apiSecretPepper=render-only-test-pepper-never-applied-00"]


class SelfHostComposeAndSetupTests(unittest.TestCase):
    def test_standalone_compose_pins_release_version_instead_of_latest(self):
        manifest = json.loads((ROOT / ".release-please-manifest.json").read_text())
        expected_tag = f"v{manifest['.']}"
        compose_text = (ROOT / "docker-compose.yml").read_text()

        self.assertIn(
            f"image: futureagi/standalone:${{FUTURE_AGI_VERSION:-{expected_tag}}}",
            compose_text,
        )
        self.assertIn(
            f"FUTURE_AGI_VERSION: ${{FUTURE_AGI_VERSION:-{expected_tag}}}",
            compose_text,
        )
        self.assertIn(
            f"image: futureagi/serving:${{SERVING_VERSION:-{expected_tag}}}",
            compose_text,
        )
        self.assertNotIn(
            "futureagi/standalone:${FUTURE_AGI_VERSION:-latest}", compose_text
        )

        rp_config = json.loads((ROOT / "release-please-config.json").read_text())
        extra_paths = {
            entry["path"] for entry in rp_config["packages"]["."]["extra-files"]
        }
        self.assertIn("docker-compose.yml", extra_paths)

    def test_frontend_entrypoint_and_compose_forward_runtime_ui_vars(self):
        entrypoint = (ROOT / "frontend/docker-entrypoint.sh").read_text()
        standalone = (ROOT / "docker-compose.yml").read_text()
        distributed = (ROOT / "docker-compose.distributed.yml").read_text()

        for var in (
            "VITE_AG_GRID_LICENSE_KEY",
            "VITE_OMEGA_CONSOLE",
            "VITE_OMEGA_CONSOLE_URL",
            "VITE_OMEGA_CONSOLE_SKILLS",
        ):
            with self.subTest(var=var):
                self.assertIn(var, entrypoint)
                self.assertIn(f"{var}: ${{{var}:-}}", standalone)
                self.assertIn(f"{var}: ${{{var}:-}}", distributed)

        standalone_start = (ROOT / "deploy/standalone/bin/start").read_text()
        self.assertIn("AGENTCC_GATEWAY_PORT", entrypoint)
        self.assertIn("AGENTCC_GATEWAY_PORT: ${AGENTCC_GATEWAY_PORT:-8090}", standalone)
        self.assertIn(
            "AGENTCC_GATEWAY_PORT: ${AGENTCC_GATEWAY_PORT:-8090}", distributed
        )
        self.assertIn(
            'AGENTCC_GATEWAY_PORT="${AGENTCC_GATEWAY_PORT:-8090}"',
            standalone_start,
        )

    def test_helm_gateway_qualification_env_vars_are_optional_and_fail_closed(self):
        helm_bin = shutil.which("helm")
        if not helm_bin:
            self.skipTest("helm binary not installed")
        chart = ROOT / "deploy/helm/futureagi"

        default_render = subprocess.run(
            [
                helm_bin,
                "template",
                "test-rel",
                str(chart),
                "-f",
                str(chart / "examples/bundled.yaml"),
                *RENDER_ONLY_PEPPER,
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        for var in (
            "AGENTCC_HOSTED_MCP_QUALIFICATION",
            "AGENTCC_HOSTED_TOOLS_QUALIFICATION",
            "AGENTCC_DEPLOYMENT_ENVIRONMENT",
        ):
            self.assertNotIn(var, default_render)

        mcp_digest = "a" * 64
        tools_digest = "b" * 64
        qualified_render = subprocess.run(
            [
                helm_bin,
                "template",
                "test-rel",
                str(chart),
                "-f",
                str(chart / "examples/bundled.yaml"),
                *RENDER_ONLY_PEPPER,
                "--set",
                f"agentccGateway.hostedMcpQualification={mcp_digest}",
                "--set",
                f"agentccGateway.hostedToolsQualification={tools_digest}",
                "--set",
                "agentccGateway.deploymentEnvironment=staging",
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        self.assertIn("AGENTCC_HOSTED_MCP_QUALIFICATION", qualified_render)
        self.assertIn(mcp_digest, qualified_render)
        self.assertIn("AGENTCC_HOSTED_TOOLS_QUALIFICATION", qualified_render)
        self.assertIn(tools_digest, qualified_render)
        self.assertIn("AGENTCC_DEPLOYMENT_ENVIRONMENT", qualified_render)
        self.assertIn("staging", qualified_render)

    def test_production_setup_writes_ch_redis_peerdb_secrets_and_app_url(self):
        setup_text = (ROOT / "deploy/setup.sh").read_text()
        example_text = (ROOT / "deploy/.env.production.example").read_text()

        required_secrets = (
            "CH_PASSWORD",
            "REDIS_PASSWORD",
            "PEERDB_CATALOG_PASSWORD",
            "PEERDB_MINIO_ROOT_PASSWORD",
            "PEERDB_SERVER_PASSWORD",
            "PEERDB_UI_PASSWORD",
            "PEERDB_UI_NEXTAUTH_SECRET",
        )
        match = re.search(
            r"^INITIAL_SECRET_NAMES=\(([^)]*)\)", setup_text, re.MULTILINE
        )
        self.assertIsNotNone(match)
        secret_names = set(match.group(1).split())

        for secret in required_secrets:
            with self.subTest(secret=secret):
                self.assertIn(secret, secret_names)
                self.assertIn(f"{secret}=${{{secret}:-$(openssl rand -hex", setup_text)
                self.assertIn(f"{secret}=", example_text)

        self.assertIn("APP_URL=${APP_URL:-${FRONTEND_URL}}", setup_text)

    def test_distributed_serving_does_not_receive_code_executor_api_token(self):
        distributed = (ROOT / "docker-compose.distributed.yml").read_text()
        match = re.search(
            r"^  serving:\n(?P<body>(?:    .*\n|\n)+?)(?=^  \S|\Z)",
            distributed,
            re.MULTILINE,
        )
        self.assertIsNotNone(match)
        # Its settings, not the comment that says what must stay out of them.
        serving_block = re.sub(r"(?m)^\s*#.*\n", "", match.group("body"))
        self.assertNotIn("CODE_EXECUTOR_API_TOKEN", serving_block)
        self.assertNotIn("*backend-env", serving_block)
        self.assertNotIn("env_file:", serving_block)

    def test_standalone_supervisord_drops_embedded_sandbox(self):
        conf = (ROOT / "deploy/standalone/supervisord.conf").read_text()
        self.assertNotIn("[program:sandbox]", conf)
        compose_text = (ROOT / "docker-compose.yml").read_text()
        match = re.search(
            r"^  code-executor:\n(?P<body>(?:    .*\n|\n)+?)(?=^(?:  \S|\S)|\Z)",
            compose_text,
            re.MULTILINE,
        )
        self.assertIsNotNone(match)
        executor_block = match.group("body")
        self.assertNotIn("profiles:", executor_block)
        self.assertNotIn("privileged:", executor_block)

    def test_standalone_start_persists_integration_encryption_key(self):
        import tempfile

        start_script = ROOT / "deploy/standalone/bin/start"
        with tempfile.TemporaryDirectory() as tmp:
            key_file = Path(tmp) / ".integration-encryption-key"
            cmd = (
                f'source "{start_script}" && '
                f'resolve_standalone_integration_encryption_key "{key_file}" && '
                'printf "%s" "$INTEGRATION_ENCRYPTION_KEY"'
            )
            env = {"PATH": "/usr/local/bin:/usr/bin:/bin"}
            first = subprocess.run(
                ["bash", "-c", cmd],
                check=True,
                capture_output=True,
                text=True,
                env=env,
            ).stdout
            second = subprocess.run(
                ["bash", "-c", cmd],
                check=True,
                capture_output=True,
                text=True,
                env=env,
            ).stdout
            self.assertTrue(first)
            self.assertEqual(first, second)
            self.assertEqual(key_file.stat().st_mode & 0o777, 0o600)

            explicit = subprocess.run(
                ["bash", "-c", cmd],
                check=True,
                capture_output=True,
                text=True,
                env={**env, "INTEGRATION_ENCRYPTION_KEY": "explicit-operator-key"},
            ).stdout
            self.assertEqual(explicit, "explicit-operator-key")
            self.assertEqual(key_file.read_text().strip(), first)

    def test_standalone_start_keeps_the_volume_key_to_decrypt_with(self):
        import tempfile

        start_script = ROOT / "deploy/standalone/bin/start"
        volume_key = "v" * 43 + "="
        env_key = "e" * 43 + "="
        with tempfile.TemporaryDirectory() as tmp:
            key_file = Path(tmp) / ".integration-encryption-key"
            cmd = (
                f'source "{start_script}" && '
                f'resolve_standalone_integration_encryption_key "{key_file}" && '
                "sh -c 'printf \"%s|%s\" \"$INTEGRATION_ENCRYPTION_KEY\" "
                "\"${INTEGRATION_ENCRYPTION_PREVIOUS_KEYS-unset}\"'"
            )
            for stored, previous, expected in (
                (None, None, "unset"),
                (volume_key, None, volume_key),
                (volume_key, "older", f"older,{volume_key}"),
                (volume_key, volume_key, volume_key),
                (env_key, None, "unset"),
                ("not a key", None, "unset"),
                ("", None, "unset"),
            ):
                with self.subTest(stored=stored, previous=previous):
                    if stored is not None:
                        key_file.write_text(f"{stored}\n")
                    env = {
                        "PATH": "/usr/local/bin:/usr/bin:/bin",
                        "INTEGRATION_ENCRYPTION_KEY": env_key,
                    }
                    if previous is not None:
                        env["INTEGRATION_ENCRYPTION_PREVIOUS_KEYS"] = previous
                    result = subprocess.run(
                        ["bash", "-c", cmd],
                        check=True,
                        capture_output=True,
                        text=True,
                        env=env,
                    )
                    # .env's key always encrypts; no key is ever logged.
                    self.assertEqual(result.stdout, f"{env_key}|{expected}")
                    self.assertNotIn(volume_key, result.stderr)
                    self.assertNotIn(env_key, result.stderr)

    def test_distributed_peerdb_minio_uses_env_credentials_not_hardcoded_defaults(self):
        distributed = (ROOT / "docker-compose.distributed.yml").read_text()
        self.assertIn(
            "PEERDB_CLICKHOUSE_AWS_CREDENTIALS_AWS_ACCESS_KEY_ID: "
            "${PEERDB_MINIO_ROOT_USER:-_peerdb_minioadmin}",
            distributed,
        )
        self.assertIn(
            "PEERDB_CLICKHOUSE_AWS_CREDENTIALS_AWS_SECRET_ACCESS_KEY: "
            "${PEERDB_MINIO_ROOT_PASSWORD:-_peerdb_minioadmin}",
            distributed,
        )
        match = re.search(
            r"^  peerdb-minio:\n(?P<body>(?:    .*\n|\n)+?)(?=^  \S|\Z)",
            distributed,
            re.MULTILINE,
        )
        self.assertIsNotNone(match)
        block = match.group("body")
        self.assertIn(
            "MINIO_ROOT_USER: ${PEERDB_MINIO_ROOT_USER:-_peerdb_minioadmin}",
            block,
        )
        self.assertIn(
            "MINIO_ROOT_PASSWORD: ${PEERDB_MINIO_ROOT_PASSWORD:-_peerdb_minioadmin}",
            block,
        )
        self.assertIn(
            'mc alias set myminiopeerdb http://localhost:9000 '
            '"$${MINIO_ROOT_USER}" "$${MINIO_ROOT_PASSWORD}"',
            block,
        )
        self.assertNotIn(
            "mc alias set myminiopeerdb http://localhost:9000 "
            "_peerdb_minioadmin _peerdb_minioadmin",
            block,
        )

if __name__ == "__main__":
    unittest.main()
