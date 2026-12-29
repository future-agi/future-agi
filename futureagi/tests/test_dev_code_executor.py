"""Local dev stacks run the code executor built from this checkout.

The dev overlays pin code-executor to the locally built image and never pull
it; ./bin/dev builds that image when it is missing and rebuilds it on
``rebuild`` (all or executor). No Docker: bin/dev runs against a fake
``docker`` that records its arguments. Read the overlays with yaml.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
LOCAL_EXECUTOR = "futureagi/code-executor:local"


class _ComposeLoader(yaml.SafeLoader):
    """safe_load that reads Compose merge tags (!override, !reset) as plain values."""


def _tagged(loader, _suffix, node):
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_scalar(node)


_ComposeLoader.add_multi_constructor("!", _tagged)
DEV_OVERLAYS = (
    ROOT / "docker-compose.dev.yml",
    ROOT / "docker-compose.distributed.dev.yml",
)


@pytest.mark.parametrize("overlay", DEV_OVERLAYS, ids=lambda p: p.name)
def test_dev_overlay_runs_the_locally_built_executor(overlay: Path) -> None:
    service = yaml.load(overlay.read_text(), Loader=_ComposeLoader)["services"][
        "code-executor"
    ]
    assert service["image"] == LOCAL_EXECUTOR
    assert service["pull_policy"] == "never"


def _checkout_copy(tmp_path: Path) -> Path:
    """bin/ and the executor Dockerfile in a scratch root (bin/dev writes there)."""
    root = tmp_path / "checkout"
    shutil.copytree(ROOT / "bin", root / "bin")
    executor = root / "futureagi" / "code-executor"
    executor.mkdir(parents=True)
    shutil.copy(ROOT / "futureagi" / "code-executor" / "Dockerfile", executor)
    return root


def _run_dev(tmp_path: Path, *args: str, executor_built: bool) -> list[list[str]]:
    root = _checkout_copy(tmp_path)
    record = tmp_path / "docker.jsonl"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker = fake_bin / "docker"
    docker.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "args = sys.argv[1:]\n"
        "with open(os.environ['DEV_TEST_RECORD'], 'a') as log:\n"
        "    log.write(json.dumps(args) + '\\n')\n"
        f"missing = os.environ['DEV_TEST_EXECUTOR_BUILT'] != '1'\n"
        f"if missing and args[:2] == ['image', 'inspect'] and {LOCAL_EXECUTOR!r} in args:\n"
        "    sys.exit(1)\n"
    )
    docker.chmod(0o755)
    result = subprocess.run(
        ["bash", str(root / "bin" / "dev"), *args],
        env={
            "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
            "DEV_TEST_RECORD": str(record),
            "DEV_TEST_EXECUTOR_BUILT": "1" if executor_built else "0",
            "COMPOSE_PROJECT_NAME": "devtest",
        },
        capture_output=True,
        text=True,
        timeout=60,
        cwd=root,
    )
    assert result.returncode == 0, result.stderr
    return [json.loads(line) for line in record.read_text().splitlines()]


def _executor_builds(calls: list[list[str]]) -> list[int]:
    return [
        i
        for i, call in enumerate(calls)
        if call[:3] == ["build", "-t", LOCAL_EXECUTOR]
        and call[-1] == "futureagi/code-executor"
    ]


def _compose_up(calls: list[list[str]]) -> int:
    return next(
        i for i, call in enumerate(calls) if call[0] == "compose" and "up" in call
    )


@pytest.mark.parametrize("mode", ["--standalone", "--distributed"])
def test_dev_up_builds_a_missing_executor_before_starting(tmp_path, mode) -> None:
    calls = _run_dev(tmp_path, mode, "up", executor_built=False)
    builds = _executor_builds(calls)
    assert len(builds) == 1
    assert builds[0] < _compose_up(calls)


def test_dev_up_keeps_an_executor_already_built(tmp_path) -> None:
    calls = _run_dev(tmp_path, "--standalone", "up", executor_built=True)
    assert _executor_builds(calls) == []


@pytest.mark.parametrize("target", ["executor", None])
def test_dev_rebuild_rebuilds_the_executor(tmp_path, target) -> None:
    args = ["--distributed", "rebuild"] + ([target] if target else [])
    calls = _run_dev(tmp_path, *args, executor_built=True)
    assert len(_executor_builds(calls)) == 1


def test_dev_rebuild_of_another_image_leaves_the_executor(tmp_path) -> None:
    calls = _run_dev(
        tmp_path, "--distributed", "rebuild", "backend", executor_built=True
    )
    assert _executor_builds(calls) == []
