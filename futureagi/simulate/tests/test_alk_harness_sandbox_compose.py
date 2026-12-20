"""The local ALK sandbox service's compose settings. Read from the overlay YAML; no services."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
# The sandbox waits up to 170 s for running jobs to clean up on stop; Docker's default is 10 s.
CLEANUP_WAIT_SECONDS = 170


def _seconds(value: str) -> float:
    total = 0.0
    for amount, unit in re.findall(r"(\d+(?:\.\d+)?)(ms|h|m|s)", str(value)):
        total += float(amount) * {"h": 3600, "m": 60, "s": 1, "ms": 0.001}[unit]
    return total


class _ComposeLoader(yaml.SafeLoader):
    """Reads Compose merge tags (!override, !reset) as their plain values."""


def _plain(loader: yaml.SafeLoader, node: yaml.Node):
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_scalar(node)


for _tag in ("!override", "!reset"):
    _ComposeLoader.add_constructor(_tag, _plain)


def _services() -> dict:
    overlay = yaml.load(  # noqa: S506 - SafeLoader subclass
        (ROOT / "docker-compose.distributed.dev.yml").read_text(encoding="utf-8"),
        Loader=_ComposeLoader,
    )
    return overlay["services"]


def test_sandbox_gets_time_to_stop_its_jobs_before_docker_kills_it():
    sandbox = _services()["alk-harness-sandbox"]
    assert _seconds(sandbox.get("stop_grace_period", "")) > CLEANUP_WAIT_SECONDS


def test_sandbox_runs_under_an_init_that_forwards_its_stop_signal():
    sandbox = _services()["alk-harness-sandbox"]
    assert sandbox.get("init") is True


def test_backend_and_sandbox_share_harness_sandbox_token():
    services = _services()
    backend_env = services["backend"]["environment"]
    sandbox_env = services["alk-harness-sandbox"]["environment"]

    assert (
        backend_env.get("ALK_HARNESS_SANDBOX_TOKEN") == "${ALK_HARNESS_SANDBOX_TOKEN:-}"
    )
    assert sandbox_env.get("ALK_SANDBOX_TOKEN") == "${ALK_HARNESS_SANDBOX_TOKEN:-}"


def test_sandbox_check_requires_harness_sandbox_token():
    check = _services()["alk-harness-sandbox-check"]
    check_env = check["environment"]
    command = check["command"]

    assert (
        check_env.get("ALK_HARNESS_SANDBOX_TOKEN_SET")
        == "${ALK_HARNESS_SANDBOX_TOKEN:+yes}"
    )
    assert command[:2] == ["sh", "-c"]
    raw_script = command[2]
    assert "$$ALK_HARNESS_SANDBOX_TOKEN_SET" in raw_script
    assert "ALK_HARNESS_SANDBOX_TOKEN" in raw_script

    # Compose unescapes $$ to $ before invoking sh -c inside the check container.
    script = raw_script.replace("$$", "$")
    base_env = {
        "ALK_HOST_WORKSPACE_ROOT_SET": "yes",
        "FI_API_KEY_SET": "yes",
        "FI_SECRET_KEY_SET": "yes",
    }

    missing = subprocess.run(
        ["/bin/sh", "-c", script],
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing.returncode == 1
    assert "ALK_HARNESS_SANDBOX_TOKEN" in missing.stderr

    present = subprocess.run(
        ["/bin/sh", "-c", script],
        env={**base_env, "ALK_HARNESS_SANDBOX_TOKEN_SET": "yes"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert present.returncode == 0
