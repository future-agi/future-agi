"""Public-repo hygiene gate for committed certification suites.

Committed certification manifests live in a public repository and must never
embed deployment-specific Cloud Run URLs, LiveKit Cloud hostnames, 12-digit
cloud project/account numbers, or personal approval handles.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from simulate.certification.manifest import SUITE_DIR

FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Cloud Run service URL", re.compile(r"\.run\.app\b", re.IGNORECASE)),
    (
        "LiveKit Cloud hostname",
        re.compile(r"[a-z0-9-]+\.livekit\.cloud\b", re.IGNORECASE),
    ),
    ("12-digit cloud project/account number", re.compile(r"\b\d{12}\b")),
)


def _suite_files() -> list[Path]:
    return sorted(
        path
        for path in SUITE_DIR.rglob("*")
        if path.is_file()
        and not path.name.startswith("._")
        and path.suffix in {".yaml", ".yml", ".json", ".md"}
    )


def test_committed_suites_contain_no_internal_identifiers():
    files = _suite_files()
    assert files, f"no suite files found under {SUITE_DIR}"

    violations: list[str] = []
    for path in files:
        rel = path.relative_to(SUITE_DIR)
        text = path.read_text(encoding="utf-8")
        for label, pattern in FORBIDDEN_PATTERNS:
            for match in pattern.finditer(text):
                violations.append(f"{rel}: {label} ({match.group(0)!r})")

    assert not violations, "internal identifiers found in public suite:\n" + "\n".join(
        violations
    )


def test_committed_suite_approvals_use_team_identity_and_no_livekit_preset():
    suite_yamls = sorted(SUITE_DIR.glob("*/suite.yaml"))
    assert suite_yamls, f"no suite.yaml files found under {SUITE_DIR}"

    for suite_yaml in suite_yamls:
        doc = yaml.safe_load(suite_yaml.read_text(encoding="utf-8"))
        assert isinstance(doc, dict)
        presets = doc.get("env_presets") or {}
        assert "livekit-cloud" not in presets, (
            f"{suite_yaml}: livekit-cloud preset must not be committed"
        )
        auth = doc.get("authorization") or {}
        assert auth, f"{suite_yaml}: missing authorization table"
        for name, entry in auth.items():
            assert entry.get("approved_by") == "futureagi-simulations", (
                f"{suite_yaml}: authorization.{name}.approved_by must be "
                f"'futureagi-simulations', got {entry.get('approved_by')!r}"
            )
