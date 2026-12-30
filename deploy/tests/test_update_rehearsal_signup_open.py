"""Update rehearsals keep sign-up open for their product witnesses.

Each witness signs up its own account through /accounts/signup/, before and
after the upgrade. Once the first owner exists, self-hosted OSS answers 403
SIGNUP_CLOSED unless SIGNUP_MODE=open, so every rehearsal writes that setting
into the .env it generates and refuses an app that does not receive it.

Renders Compose only; no container is started.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from deploy.tests.compose_test_tools import ROOT, compose_command


def app_environment(env_file: Path, compose: Path) -> dict:
    """The app's environment as Compose renders it, without the host's settings."""
    result = subprocess.run(
        [*compose_command(), "--env-file", str(env_file), "-f", str(compose)]
        + ["config", "--format", "json"],
        cwd=ROOT,
        env={k: v for k, v in os.environ.items() if k in ("PATH", "HOME")},
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout)["services"]["app"]["environment"]


class EnvWritten(Exception):
    """Stop at host setup, after generating .env but before starting Docker."""


class RehearsalSignupOpenTests(unittest.TestCase):
    def test_generated_env_opens_signup_in_the_app(self):
        from deploy.tests.update_e2e.real_automatic import ProductHarness
        from scripts.update_rehearsal_milestone import SnapshotMilestone
        from scripts.update_rehearsal_shipping import ShippingRehearsal

        tag = "v1.53.0"
        for prepare in (
            SnapshotMilestone.install_and_boot,
            ShippingRehearsal._prepare,
            ProductHarness.prepare,
        ):
            with (
                self.subTest(harness=prepare.__qualname__),
                tempfile.TemporaryDirectory() as tmp,
            ):
                root = Path(tmp)
                # The app after the upgrade runs the current compose file.
                compose = root / "docker-compose.yml"
                compose.write_bytes((ROOT / "docker-compose.yml").read_bytes())
                # A release's example that closes sign-up is overwritten.
                (root / ".env.example").write_text("SIGNUP_MODE=closed\n")
                harness = Mock(
                    root=root,
                    project="rehearsal",
                    source_version=tag,
                    source_digest="sha256:" + "a" * 64,
                    source_manifest=None,
                    ports={},
                    _secret_values=set(),
                )
                harness.budgets = SimpleNamespace(
                    startup_seconds=600, stability_seconds=5
                )
                harness.row.deployment_directory = root
                harness.row.execution_deployment = {"files": {}}
                harness.row.release.manifest = {"version": tag}
                harness.docker.return_value.stdout = b""
                harness.dc.side_effect = EnvWritten
                with (
                    patch(
                        "deploy.update.processes.ProcessSupervisor",
                        side_effect=EnvWritten,
                    ),
                    self.assertRaises(EnvWritten),
                ):
                    if prepare is ProductHarness.prepare:
                        prepare(harness, harness.source_digest, version=tag)
                    else:
                        prepare(harness)
                environment = app_environment(root / ".env", compose)
                self.assertEqual(environment.get("SIGNUP_MODE"), "open")
                # One line, so a closed example value is replaced, not left
                # for a later line to override.
                signup_lines = [
                    line
                    for line in (root / ".env").read_text().splitlines()
                    if line.startswith("SIGNUP_MODE=")
                ]
                self.assertEqual(signup_lines, ["SIGNUP_MODE=open"])

    def test_rehearsal_refuses_an_app_without_open_signup(self):
        from scripts.update_rehearsal_shipping import require_rehearsal_signup_open

        for value in (None, "", "closed", "invite_only"):
            environment = {} if value is None else {"SIGNUP_MODE": value}
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(ValueError, "sign-up open"),
            ):
                require_rehearsal_signup_open(
                    {"services": {"app": {"environment": environment}}}
                )
        require_rehearsal_signup_open(
            {"services": {"app": {"environment": {"SIGNUP_MODE": "open"}}}}
        )

    def test_product_harness_refuses_an_app_without_open_signup(self):
        from deploy.tests.update_e2e.real_automatic import ProductHarness
        from deploy.tests.update_e2e.test_real_automatic_harness import model

        for signup in (None, "closed", "open"):
            with (
                self.subTest(signup=signup),
                tempfile.TemporaryDirectory(dir=Path.home()) as tmp,
            ):
                harness = ProductHarness(Path(tmp), ROOT, "fagi-upd-e2e-real-unit")
                harness.root.mkdir(mode=0o700)
                (harness.root / "docker-compose.yml").write_text("fixture")
                resolved = model(harness.project)
                environment = resolved["services"]["app"]["environment"]
                environment.pop("SIGNUP_MODE")
                if signup is not None:
                    environment["SIGNUP_MODE"] = signup
                with (
                    patch.object(harness, "install_updater"),
                    patch.object(
                        harness, "docker", return_value=SimpleNamespace(stdout=b"")
                    ),
                    patch.object(
                        harness,
                        "dc",
                        return_value=SimpleNamespace(
                            stdout=json.dumps(resolved).encode()
                        ),
                    ),
                    patch.object(harness, "record"),
                ):
                    if signup == "open":
                        harness.prepare("sha256:" + "a" * 64, version="v1.53.0")
                        continue
                    with self.assertRaisesRegex(ValueError, "sign-up open"):
                        harness.prepare("sha256:" + "a" * 64, version="v1.53.0")

    def boot_model(self, environment):
        from deploy.tests.test_update_rehearsal_image_identity import (
            IMAGE,
            STORES,
            TRAJECTDB_IMAGE,
        )
        from scripts import rehearse_update_compatibility as p

        return {
            "services": {
                "app": {"image": IMAGE, "environment": environment},
                "postgres": {"image": "postgres:16"},
                **{name: {"image": TRAJECTDB_IMAGE} for name in STORES},
            },
            "volumes": {role: {} for role in p.VOLUME_ROLES},
        }

    def test_milestone_boot_refuses_an_app_without_open_signup(self):
        from deploy.tests.test_update_rehearsal_image_identity import DIGEST, IMAGE
        from scripts import update_rehearsal_milestone as milestones
        from scripts.update_rehearsal_shipping import REHEARSAL_TELEMETRY

        with tempfile.TemporaryDirectory(dir=Path.home()) as temporary:
            driver = object.__new__(milestones.SnapshotMilestone)
            driver.root = Path(temporary).resolve()
            driver.project, driver.context, driver.platform = (
                "unit-signup",
                "colima-fagi-update",
                "linux/amd64",
            )
            driver.source_version, driver.source_digest, driver.source_image = (
                "v1.54.0",
                DIGEST,
                IMAGE,
            )
            driver._secret_values, driver.policy, driver.deadline = set(), object(), 100
            installation = Mock()
            installation.config.return_value = self.boot_model(
                dict(REHEARSAL_TELEMETRY)
            )
            driver._docker = Mock(return_value="")
            inspection = {
                "Id": "sha256:" + "b" * 64,
                "Os": "linux",
                "Architecture": "amd64",
                "RepoDigests": ["futureagi/standalone@" + DIGEST],
            }
            driver._json = lambda *args: (
                {"ID": "unit-daemon", "OSType": "linux", "Architecture": "amd64"}
                if args[0] == "info"
                else [inspection]
            )
            driver.record = Mock()
            with (
                patch("deploy.update.install.Installation", return_value=installation),
                patch(
                    "deploy.update.install.resolve_compose_command",
                    return_value=["docker", "compose"],
                ),
                patch("deploy.update.processes.ProcessSupervisor"),
                patch.object(milestones.socket, "socket") as socket,
                self.assertRaisesRegex(ValueError, "sign-up open"),
            ):
                socket.return_value.getsockname.return_value = ("127.0.0.1", 12345)
                driver.install_and_boot()

    def test_shipping_boot_refuses_an_app_without_open_signup(self):
        from deploy.tests.test_update_rehearsal_image_identity import (
            DIGEST,
            IMAGE,
            LOCK,
            LockedDependencyBootTests,
        )
        from scripts import update_rehearsal_shipping as shipping

        driver = object.__new__(shipping.ShippingRehearsal)
        driver.project, driver.context, driver.deadline = (
            "unit-signup",
            "colima-fagi-update",
            100,
        )
        driver._secret_values = set()
        driver.budgets = SimpleNamespace(startup_seconds=600, stability_seconds=5)
        manifest = {
            "version": "v1.54.0",
            "components": {
                "standalone": {"image": IMAGE.split("@")[0], "digest": DIGEST}
            },
        }
        driver.row = SimpleNamespace(
            platform="linux/amd64", release=SimpleNamespace(manifest=manifest)
        )
        driver.dependencies = LOCK
        installation = Mock()
        installation.config.return_value = self.boot_model(
            dict(shipping.REHEARSAL_TELEMETRY)
        )
        installation.docker_run.side_effect = LockedDependencyBootTests.daemon(None)
        with tempfile.TemporaryDirectory(dir=Path.home()) as temporary:
            driver.root = Path(temporary).resolve()
            driver.row.deployment_directory = driver.root
            driver.row.execution_deployment = {"files": {}}
            with (
                patch("deploy.update.install.Installation", return_value=installation),
                patch(
                    "deploy.update.install.resolve_compose_command",
                    return_value=["docker", "compose"],
                ),
                patch("deploy.update.processes.ProcessSupervisor"),
                patch.object(shipping.socket, "socket") as socket,
                self.assertRaisesRegex(ValueError, "sign-up open"),
            ):
                socket.return_value.getsockname.return_value = ("127.0.0.1", 12345)
                driver._prepare()


if __name__ == "__main__":
    unittest.main()
