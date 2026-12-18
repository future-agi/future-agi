"""Verify Dockerfile.simulation-runner pins an exact agent-learning-kit version."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RUNNER_DOCKERFILE = ROOT / "Dockerfile.simulation-runner"

EXACT_RELEASE_RE = re.compile(r"^[0-9]+(?:\.[0-9]+){1,2}(?:\.post[0-9]+)?$")
ARG_LINE_RE = re.compile(r"^\s*ARG\s+([A-Za-z_][A-Za-z0-9_]*)(?:=(.*))?$")
EXACT_INSTALL_RE = re.compile(r'"\$\{FI_PACKAGE\}\[livekit\]==\$\{FI_VERSION\}"')


def parse_runner_alk_pin(dockerfile_text: str) -> tuple[str, str]:
    """Return ``(package_name, default_version)`` from a runner Dockerfile.

    Raises ``AssertionError`` if ``FI_PACKAGE`` is not ``agent-learning-kit``,
    ``FI_VERSION`` lacks an exact pinned release default, the ``pip install``
    specification does not enforce ``==``, or the build guard does not validate
    ``FI_VERSION`` as an exact release.
    """
    args: dict[str, str] = {}
    for line in dockerfile_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = ARG_LINE_RE.match(stripped)
        if match:
            name, raw_val = match.group(1), match.group(2)
            args[name] = "" if raw_val is None else raw_val.strip().strip("\"'")

    package = args.get("FI_PACKAGE", "")
    version = args.get("FI_VERSION", "")
    assert package == "agent-learning-kit", (
        f"FI_PACKAGE must default to 'agent-learning-kit', got {package!r}"
    )
    assert version, "ARG FI_VERSION must define an exact pinned default version"
    assert EXACT_RELEASE_RE.fullmatch(version), (
        f"ARG FI_VERSION={version!r} must be an exact release version "
        "(e.g. '0.3.9'), not a floating range or tag"
    )
    assert EXACT_INSTALL_RE.search(dockerfile_text), (
        'pip install must pin "${FI_PACKAGE}[livekit]==${FI_VERSION}" with =='
    )
    assert "grep -Eq" in dockerfile_text or "=~" in dockerfile_text, (
        "RUN step must reject non-exact FI_VERSION build-arg overrides"
    )
    return package, version


def test_simulation_runner_dockerfile_pins_exact_agent_learning_kit_version() -> None:
    text = RUNNER_DOCKERFILE.read_text(encoding="utf-8")
    package, version = parse_runner_alk_pin(text)
    assert package == "agent-learning-kit"
    assert EXACT_RELEASE_RE.fullmatch(version)


@pytest.mark.parametrize(
    "bad_arg",
    [
        "ARG FI_VERSION",
        "ARG FI_VERSION=",
        "ARG FI_VERSION=latest",
        "ARG FI_VERSION=>=0.3.0",
        "ARG FI_VERSION=~=0.3.9",
        "ARG FI_VERSION=0.3.*",
        "ARG FI_VERSION=0.3.9rc1",
    ],
)
def test_parser_rejects_unpinned_or_floating_fi_version(bad_arg: str) -> None:
    text = RUNNER_DOCKERFILE.read_text(encoding="utf-8")
    mutated = re.sub(
        r"^ARG FI_VERSION(?:=.*)?$",
        bad_arg,
        text,
        count=1,
        flags=re.MULTILINE,
    )
    with pytest.raises(AssertionError):
        parse_runner_alk_pin(mutated)


def test_parser_rejects_loosened_pip_install_operator() -> None:
    text = RUNNER_DOCKERFILE.read_text(encoding="utf-8")
    loosened = text.replace(
        '"${FI_PACKAGE}[livekit]==${FI_VERSION}"',
        '"${FI_PACKAGE}[livekit]>=${FI_VERSION}"',
        1,
    )
    assert loosened != text
    with pytest.raises(AssertionError):
        parse_runner_alk_pin(loosened)
