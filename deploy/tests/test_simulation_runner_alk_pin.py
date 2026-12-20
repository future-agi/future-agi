"""Build-pin checks for the hosted simulation-runner Dockerfile."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
RUNNER_DOCKERFILE = REPO_ROOT / "Dockerfile.simulation-runner"

EXACT_VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:\.post[0-9]+)?$")
ARG_LINE_RE = re.compile(r"^ARG\s+([A-Z0-9_]+)(?:=(.*))?$")


def parse_runner_alk_pin(dockerfile_text: str) -> tuple[str, str]:
    """Validate that a simulation-runner Dockerfile pins agent-learning-kit exactly.

    Returns ``(package_name, exact_version)`` or raises ``AssertionError`` if
    the pin is missing, loosened, or not installed with ``==``.
    """
    args: dict[str, str | None] = {}
    for raw_line in dockerfile_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = ARG_LINE_RE.match(line)
        if match:
            name, value = match.group(1), match.group(2)
            args[name] = value.strip() if value is not None else None

    package = args.get("FI_PACKAGE")
    assert package == "agent-learning-kit", (
        f"FI_PACKAGE must default to 'agent-learning-kit', got {package!r}"
    )

    version = args.get("FI_VERSION")
    assert version and EXACT_VERSION_RE.match(version), (
        f"FI_VERSION must have an exact pinned default release version, got {version!r}"
    )

    exact_install_re = re.compile(
        r'"\$\{FI_PACKAGE\}(?:\[[^\]]+\])?==\$\{FI_VERSION\}"'
    )
    assert exact_install_re.search(dockerfile_text), (
        'pip install must pin "${FI_PACKAGE}[livekit]==${FI_VERSION}" with exact =='
    )

    floating_re = re.compile(r"\$\{FI_PACKAGE\}(?:\[[^\]]+\])?(?:>=|<=|~=|>|<|!=|\*)")
    assert not floating_re.search(dockerfile_text), (
        "Dockerfile must not install FI_PACKAGE with a floating version specifier"
    )

    return package, version


def test_simulation_runner_dockerfile_pins_exact_alk_version() -> None:
    text = RUNNER_DOCKERFILE.read_text(encoding="utf-8")
    package, version = parse_runner_alk_pin(text)
    assert package == "agent-learning-kit"
    assert EXACT_VERSION_RE.match(version)


def test_simulation_runner_dockerfile_validates_fi_version_format() -> None:
    text = RUNNER_DOCKERFILE.read_text(encoding="utf-8")
    assert r"grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+(\.post[0-9]+)?$'" in text


@pytest.mark.parametrize(
    "bad_dockerfile",
    [
        # Unpinned ARG FI_VERSION (no default)
        'ARG FI_VERSION\nARG FI_PACKAGE=agent-learning-kit\nRUN pip install "${FI_PACKAGE}[livekit]==${FI_VERSION}"\n',
        # Floating range in default value
        'ARG FI_VERSION=>=0.3.9\nARG FI_PACKAGE=agent-learning-kit\nRUN pip install "${FI_PACKAGE}[livekit]==${FI_VERSION}"\n',
        # Wildcard version
        'ARG FI_VERSION=0.3.*\nARG FI_PACKAGE=agent-learning-kit\nRUN pip install "${FI_PACKAGE}[livekit]==${FI_VERSION}"\n',
        # Loosened operator in pip install
        'ARG FI_VERSION=0.3.9\nARG FI_PACKAGE=agent-learning-kit\nRUN pip install "${FI_PACKAGE}[livekit]>=${FI_VERSION}"\n',
        # Unpinned pip install without ==
        'ARG FI_VERSION=0.3.9\nARG FI_PACKAGE=agent-learning-kit\nRUN pip install "${FI_PACKAGE}[livekit]"\n',
    ],
)
def test_parse_runner_alk_pin_rejects_unpinned_or_loosened_specs(
    bad_dockerfile: str,
) -> None:
    with pytest.raises(AssertionError):
        parse_runner_alk_pin(bad_dockerfile)
