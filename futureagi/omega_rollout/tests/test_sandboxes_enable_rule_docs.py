"""INSTALLATION.md and readiness.py state Omega EE's rule for turning Sandboxes on.

Admitting an organization to `sandboxes` in Future AGI is not enough: Omega EE must run its
sandbox runtime too. A single node turns it on with EE's `selfhost` profile or a local container
binding; a two-machine setup must declare `hosted_sandboxes` on both the Console daemon and the
sandbox-host daemon (EE `release-switches.ts`, `docs/sandboxes/SECOND-MACHINE.md`). The old
readiness text said self-hosted installs ignore `hosted_sandboxes`, and the install guide said
nothing, so an operator following them got a Sandboxes page that refuses every sandbox.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from omega_rollout import readiness

INSTALLATION = Path(__file__).resolve().parents[3] / "INSTALLATION.md"
SECTION_HEADING = "## Sandboxes on Omega EE (optional)"
SECTION_ANCHOR = "#sandboxes-on-omega-ee-optional"

SINGLE_NODE_SWITCHES = (
    "selfhost",
    "OMEGA_CONTAINER_SANDBOX=1",
    "OMEGA_WORKSPACE_SANDBOX_ALLOW_LOCAL=1",
)
TWO_MACHINE_SETTINGS = (
    "OMEGA_WORKSPACE_SANDBOX_REMOTE_HOST",
    "OMEGA_WORKSPACE_SANDBOX_REMOTE_CA_FILE",
    "OMEGA_WORKSPACE_SANDBOX_REMOTE_KEY_FILE",
)


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("*", ""))


def _install_section() -> str:
    text = INSTALLATION.read_text(encoding="utf-8")
    assert SECTION_HEADING in text, (
        f"INSTALLATION.md has no {SECTION_HEADING!r} section"
    )
    start = text.index(SECTION_HEADING)
    end = text.find("\n## ", start + len(SECTION_HEADING))
    return text[start : end if end != -1 else len(text)]


@pytest.mark.unit
def test_readiness_no_longer_says_self_hosted_installs_ignore_hosted_sandboxes():
    doc = _flat(readiness.__doc__)

    assert "Self-hosted installs ignore these two." not in doc


@pytest.mark.unit
def test_readiness_states_the_ee_single_node_and_two_machine_rule():
    doc = _flat(readiness.__doc__)

    for switch in SINGLE_NODE_SWITCHES:
        assert switch in doc, switch
    assert (
        "OMEGA_RELEASED_PARTS=hosted_sandboxes on both the Console daemon and the "
        "sandbox-host daemon" in doc.replace("`", "")
    )
    assert "SECOND-MACHINE.md" in doc


@pytest.mark.unit
def test_install_guide_lists_the_sandboxes_section():
    text = INSTALLATION.read_text(encoding="utf-8")

    assert f"[Sandboxes on Omega EE (optional)]({SECTION_ANCHOR})" in text


@pytest.mark.unit
def test_install_guide_states_the_same_ee_rule_as_readiness():
    section = _flat(_install_section()).replace("`", "")

    assert "OMEGA_SELFHOST_DEFAULT_ADMIT=false" in section
    assert "omega_rollout allow sandboxes" in section
    for switch in SINGLE_NODE_SWITCHES:
        assert switch in section, switch
    assert "OMEGA_WORKSPACE_SANDBOXES=1" in section
    assert (
        "OMEGA_RELEASED_PARTS=hosted_sandboxes on both the Console daemon and the "
        "sandbox-host daemon" in section
    )
    assert "SECOND-MACHINE.md" in section
    for setting in TWO_MACHINE_SETTINGS:
        assert setting in section, setting
