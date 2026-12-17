"""Tests for gateway-first version guard across deploy/update, setup.sh, and bin/install."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deploy.update.gateway_order import (
    check_gateway_version_order,
    parse_release_semver,
)
from deploy.update.plan import build_plan
from deploy.update.settings import load_settings


@pytest.mark.parametrize(
    ("backend", "gateway"),
    [
        ("v1.53.0", "v1.52.0"),
        ("v1.53.0", "v1.52.9"),
        ("1.53.0", "1.52.0"),
        ("v1.53.0", "v1.53.0-rc.1"),
        ("v1.53.0-rc.2", "v1.53.0-rc.1"),
        ("v1.53.0-rc.1", "v1.53.0-beta.9"),
        (
            "v1.53.0@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "v1.52.0",
        ),
    ],
)
def test_gateway_order_refuses_older_gateway(backend: str, gateway: str):
    error = check_gateway_version_order(backend, gateway)
    assert error is not None
    assert "FUTURE_AGI_VERSION" in error
    assert "AGENTCC_GATEWAY_VERSION" in error
    assert "agentcc-gateway" in error


@pytest.mark.parametrize(
    ("backend", "gateway"),
    [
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
    ],
)
def test_gateway_order_allows_equal_newer_or_non_semver(backend: str, gateway: str):
    assert check_gateway_version_order(backend, gateway) is None


def test_parse_release_semver_rejects_non_semver_tags():
    for tag in ("", "latest", "local", "dev", "main", "v01.2.3", "abc1234", None):
        assert parse_release_semver(tag) is None


@pytest.mark.parametrize(
    ("backend", "gateway", "expected_rc"),
    [
        ("v1.53.0", "v1.52.0", 1),
        ("v1.53.0", "v1.53.0-rc.1", 1),
        ("v1.53.0", "v1.53.0", 0),
        ("v1.52.0", "v1.53.0", 0),
        ("v1.53.0", "dev", 0),
        ("v1.53.0", "latest", 0),
        ("v1.53.0", "local", 0),
        ("v1.53.0", "", 0),
    ],
)
def test_bash_images_helper_matches_gateway_order_contract(
    backend: str, gateway: str, expected_rc: int
):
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
    assert proc.returncode == expected_rc
    if expected_rc == 1:
        assert "AGENTCC_GATEWAY_VERSION" in proc.stderr
        assert "FUTURE_AGI_VERSION" in proc.stderr


def _setup_sandbox(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    deploy = tmp_path / "deploy"
    deploy.mkdir()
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


def test_setup_sh_refuses_older_gateway_on_fresh_and_existing_env(tmp_path: Path):
    root, env = _setup_sandbox(tmp_path)
    bad = subprocess.run(
        ["/bin/bash", str(root / "deploy/setup.sh"), "--skip-up", "--non-interactive"],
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
    assert bad.returncode == 1
    assert "AGENTCC_GATEWAY_VERSION" in bad.stderr
    assert not (root / "deploy/.env.production").exists()

    # Fresh install with equal versions succeeds and writes .env.production.
    good = subprocess.run(
        ["/bin/bash", str(root / "deploy/setup.sh"), "--skip-up", "--non-interactive"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert good.returncode == 0, good.stderr
    env_file = root / "deploy/.env.production"
    assert env_file.is_file()

    # Editing existing .env.production to an older gateway is also refused.
    text = env_file.read_text(encoding="utf-8").replace(
        "AGENTCC_GATEWAY_VERSION=v1.53.0", "AGENTCC_GATEWAY_VERSION=v1.52.0"
    )
    env_file.write_text(text, encoding="utf-8")
    existing_bad = subprocess.run(
        ["/bin/bash", str(root / "deploy/setup.sh"), "--skip-up", "--non-interactive"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert existing_bad.returncode == 1
    assert "AGENTCC_GATEWAY_VERSION" in existing_bad.stderr


def test_setup_sh_allows_newer_gateway_and_dev_tags(tmp_path: Path):
    root, env = _setup_sandbox(tmp_path)
    newer_gw = subprocess.run(
        ["/bin/bash", str(root / "deploy/setup.sh"), "--skip-up", "--non-interactive"],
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
    assert newer_gw.returncode == 0, newer_gw.stderr

    # Non-semver dev tag on gateway does not trigger a false refusal.
    root2 = tmp_path / "dev-case"
    root2.mkdir()
    r2, env2 = _setup_sandbox(root2)
    dev_gw = subprocess.run(
        ["/bin/bash", str(r2 / "deploy/setup.sh"), "--skip-up", "--non-interactive"],
        cwd=r2,
        env={**env2, "FUTURE_AGI_VERSION": "v1.53.0", "AGENTCC_GATEWAY_VERSION": "dev"},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert dev_gw.returncode == 0, dev_gw.stderr


def test_update_plan_refuses_backend_upgrade_when_gateway_remains_older():
    from deploy.tests.test_update_plan import (
        VERIFIED,
        FakeInstallation,
        make_manifest,
    )

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / ".env.example").write_text("SECRET_KEY=\n", encoding="utf-8")
        installation = FakeInstallation(
            root,
            services={"backend": "futureagi/future-agi:v1.51.0"},
            env={
                "FUTURE_AGI_VERSION": "v1.51.0",
                "AGENTCC_GATEWAY_VERSION": "v1.51.0",
                "SECRET_KEY": "x",
            },
            mode="distributed",
        )
        # Simulate gateway running outside this compose rollout with an older pin in .env.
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
        assert plan["reasons"]
        assert not plan.get("ok", False)
        assert any(
            "AGENTCC_GATEWAY_VERSION" in reason and "FUTURE_AGI_VERSION" in reason
            for reason in plan["reasons"]
        )


def test_update_plan_allows_backend_upgrade_when_gateway_matches_or_newer():
    from deploy.tests.test_update_plan import (
        VERIFIED,
        FakeInstallation,
        make_manifest,
    )

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / ".env.example").write_text("SECRET_KEY=\n", encoding="utf-8")
        installation = FakeInstallation(
            root,
            services={"backend": "futureagi/future-agi:v1.51.0"},
            env={
                "FUTURE_AGI_VERSION": "v1.51.0",
                "AGENTCC_GATEWAY_VERSION": "v1.52.0",
                "SECRET_KEY": "x",
            },
            mode="distributed",
        )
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
        assert not any(
            "Refusing to upgrade FUTURE_AGI_VERSION" in reason
            for reason in plan["reasons"]
        )
