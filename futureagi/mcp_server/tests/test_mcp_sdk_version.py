"""The MCP tests run against the MCP SDK range the server ships with."""

import tomllib
from importlib.metadata import version
from pathlib import Path

from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[2]
PYPROJECT = ROOT / "pyproject.toml"
UV_LOCK = ROOT / "uv.lock"
REQUIREMENTS_TEST = ROOT / "requirements-test.txt"
MCP_STACK = ("mcp", "httpx-sse", "pydantic-settings")


def _locked_versions():
    with UV_LOCK.open("rb") as handle:
        packages = tomllib.load(handle)["package"]
    return {item["name"]: item["version"] for item in packages}


def _test_requirement_pins():
    pins = {}
    for line in REQUIREMENTS_TEST.read_text().splitlines():
        if line and not line[0].isspace() and "==" in line:
            name, _, pinned = line.partition("==")
            pins[name.strip()] = pinned.strip()
    return pins


def _shipped_mcp_requirement():
    with PYPROJECT.open("rb") as handle:
        dependencies = tomllib.load(handle)["project"]["dependencies"]
    requirements = [Requirement(item) for item in dependencies]
    return next(item for item in requirements if item.name == "mcp")


def test_test_requirements_pin_the_locked_mcp_stack():
    locked = _locked_versions()
    pins = _test_requirement_pins()

    for name in MCP_STACK:
        assert name in pins, f"{name} is not pinned in requirements-test.txt"
        assert pins[name] == locked[name], (
            f"{name} is pinned to {pins[name]} in requirements-test.txt "
            f"but uv.lock ships {locked[name]}"
        )


def test_installed_mcp_is_inside_the_pyproject_range():
    requirement = _shipped_mcp_requirement()

    installed = version("mcp")

    assert requirement.specifier.contains(installed), (
        f"mcp {installed} is outside the shipped range {requirement.specifier}"
    )
