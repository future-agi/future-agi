"""Read-only on-disk admission checks and Compose wiring for RabbitMQ."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILE = ROOT / "futureagi/docker-compose.yml"
GUARD = ROOT / "futureagi/config/rabbitmq/preflight.sh"
NODE = "rabbit@rabbitmq"
FLAGS = (
    "[feature_flags_v2, khepri_db, 'rabbitmq_4.0.0', "
    "'rabbitmq_4.1.0', 'rabbitmq_4.2.0'].\n"
)


def render(tmp_path: Path, extra_env: dict[str, str] | None = None):
    staged_dir = tmp_path / "compose"
    staged_dir.mkdir(exist_ok=True)
    staged_compose = staged_dir / "docker-compose.yml"
    staged_compose.write_bytes(COMPOSE_FILE.read_bytes())
    (staged_dir / ".env").write_text("", encoding="utf-8")
    env_file = tmp_path / ".env.rabbitmq"
    values = {
        "RABBITMQ_USER": "test-user",
        "RABBITMQ_PASSWORD": "test-password",
        **(extra_env or {}),
    }
    env_file.write_text(
        "".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8"
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("RABBITMQ_")}
    return subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            str(env_file),
            "-f",
            str(staged_compose),
            "config",
            "--format",
            "json",
        ],
        cwd=str(staged_dir),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def run_guard(data: Path, node: str = NODE):
    return subprocess.run(
        ["sh", str(GUARD), str(data), node],
        capture_output=True,
        text=True,
        check=False,
    )


def populated(tmp_path: Path, flags: str = FLAGS) -> Path:
    data = tmp_path / "data"
    (data / "mnesia" / NODE / "coordination" / NODE).mkdir(parents=True)
    (data / "mnesia" / (NODE + "-feature_flags")).write_text(flags, encoding="utf-8")
    (data / ".erlang.cookie").write_text("synthetic-cookie", encoding="utf-8")
    return data


def snapshot(data: Path):
    return {
        str(p.relative_to(data)): (
            p.lstat().st_mode,
            p.read_bytes() if p.is_file() else None,
        )
        for p in data.rglob("*")
    }


def test_shipping_compose_guards_before_official_entrypoint(tmp_path):
    result = render(tmp_path)
    assert result.returncode == 0, result.stderr
    service = json.loads(result.stdout)["services"]["rabbitmq"]
    assert service["hostname"] == "rabbitmq"
    assert service["environment"]["RABBITMQ_NODENAME"] == NODE
    assert service["entrypoint"] == [
        "/bin/sh",
        "/etc/rabbitmq/futureagi-entrypoint.sh",
    ]
    mounts = {v["target"]: v for v in service["volumes"]}
    for name in ("preflight", "entrypoint"):
        assert mounts[f"/etc/rabbitmq/futureagi-{name}.sh"]["read_only"] is True
    assert (
        mounts["/etc/rabbitmq/conf.d/20-futureagi-compatibility.conf"]["read_only"]
        is True
    )


def test_existing_hostname_is_explicit_not_silently_renamed(tmp_path):
    result = render(tmp_path, {"RABBITMQ_HOSTNAME": "legacy-node"})
    assert result.returncode == 0, result.stderr
    service = json.loads(result.stdout)["services"]["rabbitmq"]
    assert service["hostname"] == "legacy-node"
    assert service["environment"]["RABBITMQ_NODENAME"] == "rabbit@legacy-node"


@pytest.mark.parametrize("layout", ["empty", "cookie", "empty-mnesia", "image-hsts"])
def test_fresh_volume_is_allowed_without_writes(tmp_path, layout):
    data = tmp_path / "data"
    data.mkdir()
    if layout == "cookie":
        (data / ".erlang.cookie").write_text("synthetic-cookie", encoding="utf-8")
    if layout == "empty-mnesia":
        (data / "mnesia").mkdir()
    if layout == "image-hsts":
        # The pinned official image seeds this download-history file in HOME.
        (data / ".wget-hsts").write_text(
            "# HSTS 1.0 Known Hosts database for GNU Wget.\n", encoding="utf-8"
        )
    before = snapshot(data)
    assert run_guard(data).returncode == 0
    assert snapshot(data) == before


@pytest.mark.parametrize("version", ["4.2", "4.3"])
def test_supported_khepri_database_is_allowed_without_writes(tmp_path, version):
    flags = FLAGS if version == "4.2" else FLAGS.replace("].", ", 'rabbitmq_4.3.0'].")
    data = populated(tmp_path, flags)
    before = snapshot(data)
    assert run_guard(data).returncode == 0
    assert snapshot(data) == before


@pytest.mark.parametrize(
    "flags",
    [
        "[feature_flags_v2, quorum_queue].",
        "[khepri_db, 'rabbitmq_4.0.0'].",
        "['rabbitmq_4.2.0'].",
        "[khepri_db, 'rabbitmq_4.2.0']",
        "[khepri_db, 'rabbitmq_4.2.0', 'rabbitmq_4.4.0'].",
        "[khepri_db, 'rabbitmq_4.2.0']. os:cmd(\"touch /tmp/unsafe\").",
        "[khepri_db, 'rabbitmq_4.2.0', khepri_db].",
        "",
        "x" * 16385,
    ],
)
def test_legacy_unknown_or_malformed_flags_refuse_without_writes(tmp_path, flags):
    data = populated(tmp_path, flags)
    before = snapshot(data)
    result = run_guard(data)
    assert result.returncode == 78
    assert "RabbitMQ preflight refused" in result.stderr
    assert "upgrade" in result.stderr.lower()
    assert snapshot(data) == before


@pytest.mark.parametrize(
    "mutation",
    [
        "missing-flags",
        "schema",
        "foreign-node",
        "foreign-flags",
        "unknown-root",
        "unknown-mnesia",
        "missing-coordination",
        "symlink-flags",
        "symlink-node",
        "symlink-mnesia",
        "symlink-cookie",
    ],
)
def test_ambiguous_or_mismatched_database_refuses_without_writes(tmp_path, mutation):
    data = populated(tmp_path)
    mnesia = data / "mnesia"
    flags = mnesia / (NODE + "-feature_flags")
    if mutation == "missing-flags":
        flags.unlink()
    elif mutation == "schema":
        (mnesia / NODE / "schema.DAT").write_bytes(b"legacy Mnesia metadata")
    elif mutation == "foreign-node":
        (mnesia / "rabbit@old-container").mkdir()
    elif mutation == "foreign-flags":
        (mnesia / "rabbit@old-container-feature_flags").write_text(
            FLAGS, encoding="utf-8"
        )
    elif mutation == "unknown-root":
        (data / "other-data").write_text("do not erase", encoding="utf-8")
    elif mutation == "unknown-mnesia":
        (mnesia / "unexpected").write_text("do not erase", encoding="utf-8")
    elif mutation == "missing-coordination":
        (mnesia / NODE / "coordination" / NODE).rmdir()
        (mnesia / NODE / "coordination").rmdir()
    elif mutation == "symlink-flags":
        flags.unlink()
        external = tmp_path / "flags"
        external.write_text(FLAGS, encoding="utf-8")
        flags.symlink_to(external)
    elif mutation == "symlink-node":
        (mnesia / NODE).rename(tmp_path / "external-node")
        (mnesia / NODE).symlink_to(tmp_path / "external-node", target_is_directory=True)
    elif mutation == "symlink-mnesia":
        mnesia.rename(tmp_path / "external-mnesia")
        mnesia.symlink_to(tmp_path / "external-mnesia", target_is_directory=True)
    elif mutation == "symlink-cookie":
        (data / ".erlang.cookie").unlink()
        (tmp_path / "cookie").write_text("synthetic-cookie", encoding="utf-8")
        (data / ".erlang.cookie").symlink_to(tmp_path / "cookie")
    before = snapshot(data)
    assert run_guard(data).returncode == 78
    assert snapshot(data) == before


@pytest.mark.parametrize(
    "node",
    [
        "",
        "rabbit@../other",
        "other@rabbitmq",
        "rabbit@two@hosts",
        "rabbit@host name",
    ],
)
def test_invalid_identity_refuses(tmp_path, node):
    assert run_guard(tmp_path, node).returncode == 78
