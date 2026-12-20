"""The local ALK sandbox service's merged compose settings. No Docker daemon required."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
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


def _load_compose(name: str) -> dict:
    return yaml.load(  # noqa: S506 - SafeLoader subclass
        (ROOT / name).read_text(encoding="utf-8"),
        Loader=_ComposeLoader,
    )


def _merge_service(base: dict, overlay: dict) -> dict:
    merged = dict(base)
    for key, value in overlay.items():
        if key == "environment" and isinstance(value, dict):
            env = dict(merged.get("environment") or {})
            env.update(value)
            merged["environment"] = env
        else:
            merged[key] = value
    return merged


def _services() -> dict:
    base = _load_compose("docker-compose.distributed.yml")["services"]
    overlay = _load_compose("docker-compose.distributed.dev.yml")["services"]
    merged = {name: dict(cfg) for name, cfg in base.items()}
    for name, cfg in overlay.items():
        merged[name] = _merge_service(merged.get(name, {}), cfg)
    return merged


def test_sandbox_gets_time_to_stop_its_jobs_before_docker_kills_it():
    sandbox = _services()["alk-harness-sandbox"]
    assert _seconds(sandbox.get("stop_grace_period", "")) > CLEANUP_WAIT_SECONDS


def test_sandbox_runs_under_an_init_that_forwards_its_stop_signal():
    sandbox = _services()["alk-harness-sandbox"]
    assert sandbox.get("init") is True


def test_merged_backend_and_sandbox_share_sandbox_token_without_duplicate():
    services = _services()
    backend_env = services["backend"]["environment"]
    sandbox_env = services["alk-harness-sandbox"]["environment"]
    overlay_services = _load_compose("docker-compose.distributed.dev.yml")["services"]
    overlay_backend_env = overlay_services["backend"]["environment"]

    assert (
        backend_env.get("ALK_HARNESS_SANDBOX_TOKEN") == "${ALK_HARNESS_SANDBOX_TOKEN:-}"
    )
    assert sandbox_env.get("ALK_SANDBOX_TOKEN") == "${ALK_HARNESS_SANDBOX_TOKEN:-}"
    assert "ALK_HARNESS_SANDBOX_TOKEN" not in overlay_backend_env


@pytest.mark.parametrize(
    "bad_token",
    [
        "",
        "   ",
        " tok-secret-99",
        "tok-secret-99 ",
        "tok secret-99",
        "tok\tsecret-99",
        "tok\nsecret-99",
        "tok\rsecret-99",
    ],
    ids=[
        "empty",
        "whitespace-only",
        "leading-space",
        "trailing-space",
        "interior-space",
        "tab",
        "newline",
        "carriage-return",
    ],
)
def test_sandbox_check_rejects_missing_or_whitespace_harness_sandbox_token(bad_token):
    check = _services()["alk-harness-sandbox-check"]
    check_env = check["environment"]
    command = check["command"]

    assert (
        check_env.get("ALK_HARNESS_SANDBOX_TOKEN") == "${ALK_HARNESS_SANDBOX_TOKEN:-}"
    )
    assert command[:2] == ["sh", "-c"]
    raw_script = command[2]
    assert "$$ALK_HARNESS_SANDBOX_TOKEN" in raw_script

    # Compose unescapes $$ to $ before invoking sh -c inside the check container.
    script = raw_script.replace("$$", "$")
    base_env = {
        "ALK_HOST_WORKSPACE_ROOT_SET": "yes",
        "FI_API_KEY_SET": "yes",
        "FI_SECRET_KEY_SET": "yes",
    }

    bad = subprocess.run(
        ["/bin/sh", "-c", script],
        env={**base_env, "ALK_HARNESS_SANDBOX_TOKEN": bad_token},
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode == 1
    assert "ALK_HARNESS_SANDBOX_TOKEN" in bad.stderr
    assert "secret-99" not in bad.stderr
    assert "secret-99" not in bad.stdout
    if bad_token.strip():
        assert bad_token not in bad.stderr
        assert bad_token not in bad.stdout


def test_sandbox_check_accepts_non_whitespace_harness_sandbox_token():
    check = _services()["alk-harness-sandbox-check"]
    script = check["command"][2].replace("$$", "$")
    base_env = {
        "ALK_HOST_WORKSPACE_ROOT_SET": "yes",
        "FI_API_KEY_SET": "yes",
        "FI_SECRET_KEY_SET": "yes",
        "ALK_HARNESS_SANDBOX_TOKEN": "tok-valid-99",
    }

    present = subprocess.run(
        ["/bin/sh", "-c", script],
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert present.returncode == 0
    assert "tok-valid-99" not in present.stderr
    assert "tok-valid-99" not in present.stdout
