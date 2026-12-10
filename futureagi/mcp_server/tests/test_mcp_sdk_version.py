"""The MCP tests run against the MCP SDK range the server ships with."""

import tomllib
from importlib.metadata import version
from pathlib import Path

from packaging.requirements import Requirement

PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"


def _shipped_mcp_requirement():
    with PYPROJECT.open("rb") as handle:
        dependencies = tomllib.load(handle)["project"]["dependencies"]
    requirements = [Requirement(item) for item in dependencies]
    return next(item for item in requirements if item.name == "mcp")


def test_installed_mcp_is_inside_the_pyproject_range():
    requirement = _shipped_mcp_requirement()

    installed = version("mcp")

    assert requirement.specifier.contains(installed), (
        f"mcp {installed} is outside the shipped range {requirement.specifier}"
    )
