"""Contract tests pinning PLAT-2 static blockers to ALK (D7, D8)."""

from __future__ import annotations

import json
from pathlib import Path

from simulate.services.harness_source_inspection import (
    ALK_SENSITIVE_FILENAMES,
    ALK_SENSITIVE_SUFFIXES,
    ALK_SUPPORTED_LANGUAGES,
    SECRET_CONTENT_PATTERNS,
    SECRET_CONTENT_STR_PATTERNS,
)

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


def test_secret_content_patterns_match_alk_public_material_fixture():
    fixture_path = FIXTURES_DIR / "alk_secret_patterns.v1.json"
    expected = json.loads(fixture_path.read_text(encoding="utf-8"))

    actual_bytes = [
        pattern.pattern.decode("ascii") for pattern in SECRET_CONTENT_PATTERNS
    ]
    actual_str = [pattern.pattern for pattern in SECRET_CONTENT_STR_PATTERNS]

    assert actual_bytes == expected
    assert actual_str == expected


def test_supported_languages_match_alk_bundle_author_fixture():
    fixture_path = FIXTURES_DIR / "alk_supported_languages.v1.json"
    expected = json.loads(fixture_path.read_text(encoding="utf-8"))

    assert sorted(ALK_SUPPORTED_LANGUAGES) == expected


def test_sensitive_file_skips_match_alk_generated_runtime_fixture():
    fixture_path = FIXTURES_DIR / "alk_sensitive_files.v1.json"
    expected = json.loads(fixture_path.read_text(encoding="utf-8"))

    assert sorted(ALK_SENSITIVE_FILENAMES) == expected["names"]
    assert sorted(ALK_SENSITIVE_SUFFIXES) == expected["suffixes"]
