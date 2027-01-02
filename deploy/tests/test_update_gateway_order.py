"""Tests for gateway-first version guard across deploy/update, setup.sh, and bin/install."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy.update.gateway_order import (
    check_gateway_version_order,
    parse_release_semver,
)
from deploy.update.plan import build_plan
from deploy.update.settings import load_settings


def _setup_sandbox(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    deploy = tmp_path / "deploy"
    deploy.mkdir(parents=True, exist_ok=True)
    for name in ("setup.sh", ".env.production.example"):
        shutil.copyfile(ROOT / "deploy" / name, deploy / name)
    shutil.copytree(
        ROOT / "deploy/update",
        deploy / "update",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake = (
        f"#!{sys.executable}\n"
        + """import os, sys
from pathlib import Path
tool = Path(sys.argv[0]).name
args = sys.argv[1:]
if tool == "openssl":
    print("a" * (2 * int(args[2])))
    sys.exit(0)
elif tool == "docker":
    if args == ["compose", "version"]:
        sys.exit(0)
    if "--images" in args:
        print("futureagi/fi-collector:" + os.environ.get("FI_COLLECTOR_VERSION", "v1.53.0"))
    sys.exit(0)
sys.exit(1)
"""
    )
    for tool in ("docker", "openssl"):
        exe = fake_bin / tool
        exe.write_text(fake, encoding="utf-8")
        exe.chmod(0o700)
    env = {
        "PATH": f"{fake_bin}{os.pathsep}{os.defpath}",
        "FRONTEND_URL": "https://app.example.invalid",
        "BASE_URL": "https://app.example.invalid/api",
        "VITE_HOST_API": "/api",
        "FI_COLLECTOR_VERSION": "v1.53.0",
        "FUTURE_AGI_VERSION": "v1.53.0",
        "FRONTEND_VERSION": "v1.53.0",
        "AGENTCC_GATEWAY_VERSION": "v1.53.0",
        "SERVING_VERSION": "v1.53.0",
        "CODE_EXECUTOR_VERSION": "v1.53.0",
        "SIMULATION_RUNNER_VERSION": "v1.53.0",
        "PROPERTY_CATALOG_API_PASSWORD": "reader-password",
        "PROPERTY_CATALOG_CONSUMER_PASSWORD": "writer-password",
    }
    return tmp_path, env


class GatewayFirstVersionGuardTests(unittest.TestCase):
    def test_gateway_order_refuses_older_gateway(self) -> None:
        digest = "sha256:" + "a" * 64
        cases = [
            ("v1.53.0", "v1.52.0", "v1.53.0"),
            ("v1.53.0", "v1.52.9", "v1.53.0"),
            ("1.53.0", "1.52.0", "1.53.0"),
            ("v1.53.0", "v1.53.0-rc.1", "v1.53.0"),
            ("v1.53.0-rc.2", "v1.53.0-rc.1", "v1.53.0-rc.2"),
            ("v1.53.0-rc.1", "v1.53.0-beta.9", "v1.53.0-rc.1"),
            (f"v1.53.0@{digest}", "v1.52.0", "v1.53.0"),
        ]
        for backend, gateway, expected_target in cases:
            with self.subTest(backend=backend, gateway=gateway):
                error = check_gateway_version_order(backend, gateway)
                self.assertIsNotNone(error)
                assert error is not None
                self.assertIn("FUTURE_AGI_VERSION", error)
                self.assertIn("AGENTCC_GATEWAY_VERSION", error)
                self.assertIn("agentcc-gateway", error)
                self.assertIn(f"to at least {expected_target} first", error)
                self.assertNotIn(f"to at least {expected_target}@", error)

    def test_gateway_order_allows_equal_newer_or_non_semver(self) -> None:
        cases = [
            ("v1.53.0", "v1.53.0"),
            ("v1.52.0", "v1.53.0"),
            ("v1.53.0-rc.1", "v1.53.0"),
            ("v1.53.0-beta.1", "v1.53.0-rc.1"),
            ("v1.53.0", ""),
            ("", "v1.52.0"),
            ("v1.53.0", "latest"),
            ("v1.53.0", "local"),
            ("v1.53.0", "dev"),
            ("dev", "v1.52.0"),
            ("latest", "v1.52.0"),
            ("test-backend-release", "test-gateway-release"),
        ]
        for backend, gateway in cases:
            with self.subTest(backend=backend, gateway=gateway):
                self.assertIsNone(check_gateway_version_order(backend, gateway))

    def test_parse_release_semver_rejects_non_semver_tags(self) -> None:
        for tag in ("", "latest", "local", "dev", "main", "v01.2.3", "abc1234", None):
            with self.subTest(tag=tag):
                self.assertIsNone(parse_release_semver(tag))

    def test_cli_env_file_runs_isolated_and_handles_missing_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "FUTURE_AGI_VERSION=v1.53.0\nAGENTCC_GATEWAY_VERSION=v1.52.0\n",
                encoding="utf-8",
            )
            bad = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(ROOT / "deploy/update/gateway_order.py"),
                    "--env-file",
                    str(env_file),
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(bad.returncode, 1)
            self.assertIn("AGENTCC_GATEWAY_VERSION", bad.stderr)
            self.assertNotIn("Traceback", bad.stderr)

            env_file.write_text(
                "FUTURE_AGI_VERSION=v1.53.0\nAGENTCC_GATEWAY_VERSION=v1.53.0\n",
                encoding="utf-8",
            )
            good = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(ROOT / "deploy/update/gateway_order.py"),
                    "--env-file",
                    str(env_file),
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(good.returncode, 0, good.stderr)

            missing = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(ROOT / "deploy/update/gateway_order.py"),
                    "--env-file",
                    str(Path(tmp) / "does-not-exist.env"),
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(missing.returncode, 1)
            self.assertNotIn("Traceback", missing.stderr)

    def test_bash_images_helper_matches_gateway_order_contract(self) -> None:
        digest = "sha256:" + "b" * 64
        cases = [
            ("v1.53.0", "v1.52.0", 1),
            ("v1.53.0", "v1.53.0-rc.1", 1),
            (f"v1.53.0@{digest}", "v1.52.0", 1),
            ("v1.53.0", "v1.53.0", 0),
            ("v1.52.0", "v1.53.0", 0),
            ("v1.53.0", "dev", 0),
            ("v1.53.0", "latest", 0),
            ("v1.53.0", "local", 0),
            ("v1.53.0", "", 0),
        ]
        for backend, gateway, expected_rc in cases:
            with self.subTest(backend=backend, gateway=gateway):
                script = (
                    f"source {str(ROOT / 'bin/lib/images.sh')!r}; "
                    f"check_gateway_version_order {backend!r} {gateway!r}"
                )
                proc = subprocess.run(
                    ["/bin/bash", "-c", script],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                self.assertEqual(proc.returncode, expected_rc)
                if expected_rc == 1:
                    self.assertIn("AGENTCC_GATEWAY_VERSION", proc.stderr)
                    self.assertIn("FUTURE_AGI_VERSION", proc.stderr)
                    self.assertNotIn("to at least v1.53.0@", proc.stderr)

    def test_bash_images_helper_refuses_a_collector_older_than_the_backend(
        self,
    ) -> None:
        digest = "sha256:" + "b" * 64
        cases = [
            ("v1.69.0", "v1.68.0", 1),
            ("v1.69.0", "v1.69.0-rc.1", 1),
            (f"v1.69.0@{digest}", "v1.68.0", 1),
            ("v1.69.0", "v1.69.0", 0),
            ("v1.68.0", "v1.69.0", 0),
            ("v1.69.0", "local", 0),
            ("v1.69.0", "", 0),
            ("", "v1.68.0", 0),
            ("local", "v1.68.0", 0),
        ]
        for backend, collector, expected_rc in cases:
            with self.subTest(backend=backend, collector=collector):
                script = (
                    f"source {str(ROOT / 'bin/lib/images.sh')!r}; "
                    f"check_collector_version_order {backend!r} {collector!r}"
                )
                proc = subprocess.run(
                    ["/bin/bash", "-c", script],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                self.assertEqual(proc.returncode, expected_rc, proc.stderr)
                if expected_rc == 1:
                    self.assertIn("FI_COLLECTOR_VERSION (", proc.stderr)
                    self.assertIn("Set FI_COLLECTOR_VERSION to v1.69.0 too", proc.stderr)

    def test_bin_install_checks_the_collector_order_before_it_pulls(self) -> None:
        source = (ROOT / "bin/install").read_text(encoding="utf-8")
        check = source.index("check_collector_version_order")
        gate = source.rindex("if (( DISTRIBUTED == 1 )); then", 0, check)
        self.assertNotIn("\nfi\n", source[gate:check])
        self.assertLess(check, source.index('if $DC "${pull_command[@]}"'))

    def test_bin_install_guard_is_gated_on_distributed_mode(self) -> None:
        install_source = (ROOT / "bin/install").read_text(encoding="utf-8")
        anchor = "# Enforce gateway-first upgrade order"
        self.assertIn(anchor, install_source)
        block = install_source[
            install_source.index(anchor) : install_source.index(anchor) + 420
        ]
        self.assertIn("if (( DISTRIBUTED == 1 )); then", block)
        self.assertIn("check_gateway_version_order", block)

    def test_setup_sh_refuses_older_gateway_on_fresh_and_existing_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, env = _setup_sandbox(Path(tmp))
            bad = subprocess.run(
                [
                    "/bin/bash",
                    str(root / "deploy/setup.sh"),
                    "--skip-up",
                    "--non-interactive",
                ],
                cwd=root,
                env={
                    **env,
                    "FUTURE_AGI_VERSION": "v1.53.0",
                    "AGENTCC_GATEWAY_VERSION": "v1.52.0",
                },
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(bad.returncode, 1)
            self.assertIn("AGENTCC_GATEWAY_VERSION", bad.stderr)
            self.assertFalse((root / "deploy/.env.production").exists())

            good = subprocess.run(
                [
                    "/bin/bash",
                    str(root / "deploy/setup.sh"),
                    "--skip-up",
                    "--non-interactive",
                ],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(good.returncode, 0, good.stderr)
            env_file = root / "deploy/.env.production"
            self.assertTrue(env_file.is_file())

            text = env_file.read_text(encoding="utf-8").replace(
                "AGENTCC_GATEWAY_VERSION=v1.53.0", "AGENTCC_GATEWAY_VERSION=v1.52.0"
            )
            env_file.write_text(text, encoding="utf-8")
            existing_bad = subprocess.run(
                [
                    "/bin/bash",
                    str(root / "deploy/setup.sh"),
                    "--skip-up",
                    "--non-interactive",
                ],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(existing_bad.returncode, 1)
            self.assertIn("AGENTCC_GATEWAY_VERSION", existing_bad.stderr)

    def test_setup_sh_allows_newer_gateway_and_dev_tags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            root, env = _setup_sandbox(tmp_path / "newer")
            newer_gw = subprocess.run(
                [
                    "/bin/bash",
                    str(root / "deploy/setup.sh"),
                    "--skip-up",
                    "--non-interactive",
                ],
                cwd=root,
                env={
                    **env,
                    "FUTURE_AGI_VERSION": "v1.52.0",
                    "AGENTCC_GATEWAY_VERSION": "v1.53.0",
                },
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(newer_gw.returncode, 0, newer_gw.stderr)

            root2, env2 = _setup_sandbox(tmp_path / "dev-case")
            dev_gw = subprocess.run(
                [
                    "/bin/bash",
                    str(root2 / "deploy/setup.sh"),
                    "--skip-up",
                    "--non-interactive",
                ],
                cwd=root2,
                env={
                    **env2,
                    "FUTURE_AGI_VERSION": "v1.53.0",
                    "AGENTCC_GATEWAY_VERSION": "dev",
                },
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(dev_gw.returncode, 0, dev_gw.stderr)

    def test_update_plan_refuses_backend_upgrade_when_planned_gateway_remains_older(
        self,
    ) -> None:
        from unittest.mock import patch

        from deploy.tests.test_update_plan import (
            VERIFIED,
            FakeInstallation,
            make_manifest,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".env.example").write_text("SECRET_KEY=\n", encoding="utf-8")
            installation: Any = FakeInstallation(
                root,
                services={
                    "backend": "futureagi/future-agi:v1.51.0",
                    "agentcc-gateway": "futureagi/agentcc-gateway:v1.51.0",
                },
                env={
                    "FUTURE_AGI_VERSION": "v1.51.0",
                    "AGENTCC_GATEWAY_VERSION": "v1.51.0",
                    "SECRET_KEY": "x",
                },
                mode="distributed",
            )
            installation.run("backend", "v1.51.0")
            installation.run("agentcc-gateway", "v1.51.0")
            manifest = make_manifest(root, version="v1.52.0")
            settings = load_settings(root, {}, environ={})
            with patch(
                "deploy.update.plan.component_tag",
                side_effect=lambda _m, name: (
                    "v1.51.0" if name == "agentcc_gateway" else "v1.52.0"
                ),
            ):
                plan = build_plan(
                    manifest,
                    VERIFIED,
                    installation,
                    settings,
                    history=[],
                )
            self.assertTrue(plan["reasons"])
            self.assertFalse(plan.get("ok", False))
            self.assertTrue(
                any(
                    "AGENTCC_GATEWAY_VERSION" in reason
                    and "FUTURE_AGI_VERSION" in reason
                    for reason in plan["reasons"]
                ),
                plan["reasons"],
            )

    def test_update_plan_allows_backend_upgrade_when_no_service_uses_gateway(
        self,
    ) -> None:
        from deploy.tests.test_update_plan import (
            VERIFIED,
            FakeInstallation,
            make_manifest,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".env.example").write_text("SECRET_KEY=\n", encoding="utf-8")
            installation: Any = FakeInstallation(
                root,
                services={"backend": "futureagi/future-agi:v1.51.0"},
                env={
                    "FUTURE_AGI_VERSION": "v1.51.0",
                    "AGENTCC_GATEWAY_VERSION": "v1.50.0",
                    "SECRET_KEY": "x",
                },
                mode="distributed",
            )
            installation.repository_services = False
            installation.run("backend", "v1.51.0")
            manifest = make_manifest(root, version="v1.52.0")
            settings = load_settings(root, {}, environ={})
            plan = build_plan(
                manifest,
                VERIFIED,
                installation,
                settings,
                history=[],
            )
            self.assertFalse(
                any(
                    "Refusing to upgrade FUTURE_AGI_VERSION" in reason
                    for reason in plan["reasons"]
                ),
                plan["reasons"],
            )

    def test_update_plan_allows_backend_upgrade_when_gateway_matches_or_newer(
        self,
    ) -> None:
        from deploy.tests.test_update_plan import (
            VERIFIED,
            FakeInstallation,
            make_manifest,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".env.example").write_text("SECRET_KEY=\n", encoding="utf-8")
            installation: Any = FakeInstallation(
                root,
                services={
                    "backend": "futureagi/future-agi:v1.51.0",
                    "agentcc-gateway": "futureagi/agentcc-gateway:v1.51.0",
                },
                env={
                    "FUTURE_AGI_VERSION": "v1.51.0",
                    "AGENTCC_GATEWAY_VERSION": "v1.51.0",
                    "SECRET_KEY": "x",
                },
                mode="distributed",
            )
            installation.run("backend", "v1.51.0")
            installation.run("agentcc-gateway", "v1.51.0")
            manifest = make_manifest(root, version="v1.52.0")
            settings = load_settings(root, {}, environ={})
            plan = build_plan(
                manifest,
                VERIFIED,
                installation,
                settings,
                history=[],
            )
            self.assertFalse(
                any(
                    "Refusing to upgrade FUTURE_AGI_VERSION" in reason
                    for reason in plan["reasons"]
                ),
                plan["reasons"],
            )


if __name__ == "__main__":
    unittest.main()
