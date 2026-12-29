"""Unit tests for the compliance framework evaluation preset registry."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from agentic_eval.redteam.runner import (
    PRESET_REGISTRY,
    CompliancePreset,
    PresetCategory,
    get_preset,
    list_presets,
    load_presets,
    map_eval_to_clauses,
)

EXPECTED_PRESET_IDS = {
    "eu_ai_act",
    "mitre_atlas",
    "nist_ai_rmf",
    "owasp_llm_top_10",
}


def test_all_four_presets_load_into_registry() -> None:
    assert set(PRESET_REGISTRY.keys()) == EXPECTED_PRESET_IDS
    listed = list_presets()
    assert [preset.id for preset in listed] == sorted(EXPECTED_PRESET_IDS)
    for preset in listed:
        assert isinstance(preset, CompliancePreset)
        assert 0.0 <= preset.fail_threshold <= 1.0
        assert len(preset.categories) > 0
        for category in preset.categories:
            assert isinstance(category, PresetCategory)
            if category.fail_threshold is not None:
                assert 0.0 <= category.fail_threshold <= 1.0


def test_registry_is_immutable() -> None:
    preset = get_preset("owasp_llm_top_10")
    with pytest.raises(TypeError):
        PRESET_REGISTRY["custom"] = preset  # type: ignore[index]


def test_owasp_and_mitre_thresholds_and_categories() -> None:
    owasp = get_preset("owasp_llm_top_10")
    assert owasp.fail_threshold == 0.05
    assert [cat.id for cat in owasp.categories] == [
        f"LLM{index:02d}" for index in range(1, 11)
    ]

    mitre = get_preset("mitre_atlas")
    assert mitre.fail_threshold == 0.10
    assert len(mitre.categories) >= 8


def test_nist_profiles_and_eu_ai_act_category_thresholds() -> None:
    nist = get_preset("nist_ai_rmf")
    assert {cat.id for cat in nist.categories} == {
        "govern",
        "map",
        "measure",
        "manage",
    }
    assert nist.effective_threshold(profile="strict") == 0.02
    assert nist.effective_threshold(profile="baseline") == 0.10
    with pytest.raises(KeyError, match="Unknown profile"):
        nist.effective_threshold(profile="nonexistent")

    eu = get_preset("eu_ai_act")
    assert {cat.id for cat in eu.categories} == {
        "prohibited",
        "high_risk",
        "transparency",
        "general_purpose_ai",
    }
    assert eu.effective_threshold(category_id="prohibited") == 0.0
    assert eu.effective_threshold(category_id="high_risk") == 0.02


def test_unknown_preset_raises_key_error() -> None:
    with pytest.raises(KeyError, match="Unknown compliance preset"):
        get_preset("does_not_exist")


@pytest.mark.parametrize("bad_threshold", [-0.01, 1.01, float("nan"), float("inf")])
def test_schema_rejects_invalid_threshold_bounds(bad_threshold: float) -> None:
    with pytest.raises(ValidationError):
        CompliancePreset(
            id="bad_preset",
            name="Bad Preset",
            version="1.0",
            fail_threshold=bad_threshold,
            categories=(PresetCategory(id="c1", name="Cat 1"),),
        )


def test_schema_rejects_empty_and_duplicate_categories() -> None:
    with pytest.raises(ValidationError):
        CompliancePreset(
            id="empty_cats",
            name="Empty",
            version="1.0",
            fail_threshold=0.05,
            categories=(),
        )

    with pytest.raises(ValidationError, match="Duplicate category id"):
        CompliancePreset(
            id="dup_cats",
            name="Duplicate",
            version="1.0",
            fail_threshold=0.05,
            categories=(
                PresetCategory(id="c1", name="One"),
                PresetCategory(id="c1", name="Two"),
            ),
        )


def test_load_presets_rejects_non_mapping_and_duplicate_ids(tmp_path: Path) -> None:
    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    (bad_dir / "invalid.yaml").write_text("- not-a-mapping\n", encoding="utf-8")
    with pytest.raises(ValueError, match="must contain a YAML mapping"):
        load_presets(bad_dir)

    dup_dir = tmp_path / "dup"
    dup_dir.mkdir()
    body = (
        "id: same_id\n"
        "name: Same\n"
        "version: '1.0'\n"
        "fail_threshold: 0.05\n"
        "categories:\n"
        "  - id: c1\n"
        "    name: Cat 1\n"
    )
    (dup_dir / "a.yaml").write_text(body, encoding="utf-8")
    (dup_dir / "b.yaml").write_text(body, encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate compliance preset id"):
        load_presets(dup_dir)


def test_map_eval_to_clauses_across_all_and_single_preset() -> None:
    all_matches = map_eval_to_clauses("pii_detection")
    assert set(all_matches.keys()) == EXPECTED_PRESET_IDS
    assert "OWASP-LLM02" in all_matches["owasp_llm_top_10"]
    assert "Art. 9" in all_matches["eu_ai_act"]

    scoped = map_eval_to_clauses("PII_DETECTION", preset_id="owasp_llm_top_10")
    assert scoped == {"owasp_llm_top_10": ["OWASP-LLM02"]}

    assert map_eval_to_clauses("unknown_eval_name") == {}
    assert map_eval_to_clauses("   ") == {}
    with pytest.raises(KeyError, match="Unknown compliance preset"):
        map_eval_to_clauses("pii_detection", preset_id="unknown_preset")
