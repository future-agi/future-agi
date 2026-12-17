"""Shipped images are pinned: no `latest` or untagged default, one frontend lockfile.

A `latest` or untagged image is whatever the registry serves on the day of the
pull, so two installs of one checkout can run different releases. Every image
default in the compose files an install runs must name a tag (or a digest),
the Future AGI ones the release this checkout ships, inside a release-please
block so the release bump moves them. bin/install (bin/lib/images.sh) and
bin/update (deploy/update/floating.py) refuse a floating image an override or
env value selects, unless FI_ALLOW_FLOATING_IMAGES is set; their rules are
tested here too (the updater's refusal in test_update_apply.py).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy.update.floating import floating_allowed, floating_images, is_floating  # noqa: E402

# Every compose file an install or deploy/README.md's production setup runs.
SHIPPED_COMPOSE_FILES = (
    "docker-compose.yml",
    "docker-compose.distributed.yml",
    "docker-compose.frontend.yml",
    "deploy/docker-compose.production.yml",
    "deploy/docker-compose.host-status.standalone.yml",
    "deploy/docker-compose.host-status.distributed.yml",
    "deploy/docker-compose.memory-limits.standalone.yml",
    "deploy/docker-compose.omega.standalone.yml",
    "deploy/docker-compose.omega.distributed.yml",
)
# Release-please bumps these; each must carry its Future AGI image defaults.
RELEASED_COMPOSE_FILES = (
    "docker-compose.yml",
    "docker-compose.distributed.yml",
    "docker-compose.frontend.yml",
)
# Built from this checkout, never pulled: their `local` default is not a release.
LOCAL_BUILDS = {"futureagi/fi-collector"}

IMAGE_LINE = re.compile(r"^(?P<indent>\s*)image:\s*[\"']?(?P<image>[^\"'\s#]+)", re.M)
# The innermost ${VAR...} of a value: ${VAR}, ${VAR:-default}, ${VAR-default},
# ${VAR:?message} or ${VAR?message}.
INTERPOLATION = re.compile(r"\$\{(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?:(?P<op>:?[-?])(?P<arg>[^${}]*))?\}")


class Required(Exception):
    """The value needs a variable the operator must set (${VAR:?...})."""


def default_of(value: str) -> str:
    """`value` as Compose resolves it when no variable is set; Required for ${VAR:?}."""

    while True:
        match = INTERPOLATION.search(value)
        if match is None:
            return value
        op = match.group("op") or ""
        if op.endswith("?"):
            raise Required(match.group("name"))
        replacement = match.group("arg") if op.endswith("-") else ""
        value = value[: match.start()] + (replacement or "") + value[match.end():]


def image_defaults(name: str) -> list[tuple[int, str, str]]:
    """(line number, raw image, default image) of each image: line of a compose file."""

    text = (ROOT / name).read_text(encoding="utf-8")
    found = []
    for match in IMAGE_LINE.finditer(text):
        raw = match.group("image")
        line = text.count("\n", 0, match.start()) + 1
        try:
            found.append((line, raw, default_of(raw)))
        except Required:
            continue
    return found


def repository(image: str) -> str:
    rest = image.split("@", 1)[0]
    last = rest.rsplit("/", 1)[-1]
    return rest.rsplit(":", 1)[0] if ":" in last else rest


def release_blocks(text: str) -> list[tuple[int, int]]:
    """Line ranges (1-based, inclusive) between x-release-please-start-version and -end markers."""

    blocks, start = [], None
    for number, line in enumerate(text.splitlines(), 1):
        if "x-release-please-start-version" in line:
            start = number
        elif "x-release-please-end" in line and start is not None:
            blocks.append((start, number))
            start = None
    return blocks


class ComposeImagePinTests(unittest.TestCase):
    def test_default_resolution(self) -> None:
        self.assertEqual(default_of("futureagi/x:${V:-v1.2.3}"), "futureagi/x:v1.2.3")
        self.assertEqual(default_of("futureagi/x:${V-v1}"), "futureagi/x:v1")
        self.assertEqual(default_of("futureagi/x:${V}"), "futureagi/x:")
        self.assertEqual(default_of("futureagi/x:${A:-${B:-v2}}"), "futureagi/x:v2")
        with self.assertRaises(Required):
            default_of("futureagi/x:${V:?set it}")

    def test_no_shipped_compose_default_floats(self) -> None:
        checked = 0
        for name in SHIPPED_COMPOSE_FILES:
            for line, raw, image in image_defaults(name):
                checked += 1
                if repository(image) in LOCAL_BUILDS:
                    continue
                with self.subTest(file=name, line=line, image=raw):
                    self.assertFalse(
                        is_floating(image) or image.endswith(":"),
                        f"{name}:{line} defaults to {image!r}: name a release tag or a digest",
                    )
        self.assertGreater(checked, 20)

    def test_future_agi_defaults_are_the_release_this_checkout_ships(self) -> None:
        manifest = json.loads((ROOT / ".release-please-manifest.json").read_text(encoding="utf-8"))
        release = f"v{manifest['.']}"
        for name in RELEASED_COMPOSE_FILES:
            ours = [(line, raw, image) for line, raw, image in image_defaults(name)
                    if image.startswith("futureagi/") and repository(image) not in LOCAL_BUILDS]
            self.assertTrue(ours, f"{name} has no Future AGI image")
            for line, raw, image in ours:
                with self.subTest(file=name, line=line, image=raw):
                    self.assertEqual(image.split("@", 1)[0].rsplit(":", 1)[1], release)

    def test_release_please_moves_every_future_agi_default(self) -> None:
        config = json.loads((ROOT / "release-please-config.json").read_text(encoding="utf-8"))
        extra = {entry["path"] for entry in config["packages"]["."]["extra-files"]}
        for name in RELEASED_COMPOSE_FILES:
            self.assertIn(name, extra)
            blocks = release_blocks((ROOT / name).read_text(encoding="utf-8"))
            for line, raw, image in image_defaults(name):
                if not image.startswith("futureagi/") or repository(image) in LOCAL_BUILDS:
                    continue
                with self.subTest(file=name, line=line, image=raw):
                    self.assertTrue(
                        any(start < line < end for start, end in blocks),
                        f"{name}:{line} is outside an x-release-please-start-version block",
                    )

    def test_the_helm_chart_ships_the_same_release(self) -> None:
        manifest = json.loads((ROOT / ".release-please-manifest.json").read_text(encoding="utf-8"))
        chart = (ROOT / "deploy/helm/futureagi/Chart.yaml").read_text(encoding="utf-8")
        match = re.search(r'^appVersion:\s*"?([^"\s#]+)"?', chart, re.M)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), f"v{manifest['.']}")


class FrontendLockfileTests(unittest.TestCase):
    def test_the_frontend_installs_from_one_lockfile(self) -> None:
        frontend = ROOT / "frontend"
        self.assertTrue((frontend / "yarn.lock").is_file())
        self.assertFalse(
            (frontend / "package-lock.json").exists(),
            "frontend/Dockerfile, Dockerfile.base and CI install from yarn.lock; "
            "a package-lock.json next to it drifts and misleads dependency scanners",
        )


class FloatingRuleTests(unittest.TestCase):
    """deploy/update/floating.py, the updater's rule."""

    def test_is_floating(self) -> None:
        for image in ("redis", "redis:latest", "temporalio/admin-tools", "registry.example:5000/team/app",
                      "registry.example:5000/team/app:latest"):
            with self.subTest(image=image):
                self.assertTrue(is_floating(image))
        for image in ("redis:7-alpine", "futureagi/standalone:v1.66.0", "registry.example:5000/team/app:v1",
                      "postgres@sha256:" + "a" * 64, "postgres:latest@sha256:" + "a" * 64, "futureagi/x:local",
                      "not a reference"):
            with self.subTest(image=image):
                self.assertFalse(is_floating(image))

    def test_floating_images_skips_built_and_named_services(self) -> None:
        config = {"services": {
            "app": {"image": "futureagi/standalone:latest"},
            "admin": {"image": "temporalio/admin-tools"},
            "built": {"image": "sandbox", "build": {"context": "."}},
            "db": {"image": "postgres:16"},
            "none": {},
        }}
        self.assertEqual(floating_images(config, skip={"app"}), [("admin", "temporalio/admin-tools")])
        self.assertEqual([name for name, _ in floating_images(config)], ["admin", "app"])

    def test_floating_allowed(self) -> None:
        for value in ("1", "true", "TRUE", "yes", " Yes "):
            with self.subTest(value=value):
                self.assertTrue(floating_allowed({}, {"FI_ALLOW_FLOATING_IMAGES": value}))
        for value in ("", "0", "false", "no", "latest"):
            with self.subTest(value=value):
                self.assertFalse(floating_allowed({"FI_ALLOW_FLOATING_IMAGES": value}, None))
        self.assertFalse(floating_allowed(None, {}))


class InstallerRuleTests(unittest.TestCase):
    """bin/lib/images.sh, the installer's rule (the refusal itself: test_oss_install_hardening.py)."""

    def bash(self, script: str, *, env_file: str = "", **variables: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".env").write_text(env_file, encoding="utf-8")
            environment = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": tmp, **variables}
            return subprocess.run(
                ["bash", "-c", f'set -euo pipefail; . "$1/bin/lib/env.sh"; . "$1/bin/lib/images.sh"; {script}',
                 "-", str(ROOT)],
                cwd=tmp, env=environment, capture_output=True, text=True, timeout=60, check=False,
            )

    def test_image_ref_floats(self) -> None:
        cases = {
            "redis": True, "redis:latest": True, "futureagi/x:": True, "temporalio/admin-tools": True,
            "registry.example:5000/team/app": True, "registry.example:5000/team/app:v1": False,
            "redis:7-alpine": False, "futureagi/x:local": False, "futureagi/standalone:v1.66.0": False,
            "postgres@sha256:" + "a" * 64: False, "postgres:latest@sha256:" + "a" * 64: False,
        }
        for image, floats in cases.items():
            with self.subTest(image=image):
                result = self.bash('if image_ref_floats "$IMAGE"; then echo yes; else echo no; fi', IMAGE=image)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), "yes" if floats else "no")

    def test_floating_service_images_lists_only_floating_ones(self) -> None:
        lines = "app\tfutureagi/standalone:v1.66.0\nadmin\ttemporalio/admin-tools\n\nui\tfutureagi/frontend:latest\n"
        result = self.bash('floating_service_images <<<"$LINES"', LINES=lines)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "admin\ttemporalio/admin-tools\nui\tfutureagi/frontend:latest\n")

    def test_floating_images_allowed_reads_the_shell_then_dotenv(self) -> None:
        check = 'if floating_images_allowed; then echo allowed; else echo refused; fi'
        self.assertEqual(self.bash(check).stdout.strip(), "refused")
        self.assertEqual(self.bash(check, FI_ALLOW_FLOATING_IMAGES="1").stdout.strip(), "allowed")
        self.assertEqual(self.bash(check, env_file="FI_ALLOW_FLOATING_IMAGES=yes\n").stdout.strip(), "allowed")
        self.assertEqual(self.bash(check, env_file="FI_ALLOW_FLOATING_IMAGES=0\n").stdout.strip(), "refused")
        # Exported, even empty, the shell wins over .env, as it does for Compose.
        self.assertEqual(
            self.bash(check, env_file="FI_ALLOW_FLOATING_IMAGES=1\n", FI_ALLOW_FLOATING_IMAGES="").stdout.strip(),
            "refused",
        )


if __name__ == "__main__":
    unittest.main()
