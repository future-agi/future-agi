"""Unit tests for server-side corpus episode replay sanitization in browser_surface."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from simulate.services.browser_surface import (
    VISUAL_EVIDENCE_WITHHOLD_KEYS,
    build_visual_evidence,
    sanitize_corpus_episode_evidence,
)


def _sample_episode(*, split: str | None) -> dict:
    payload = {
        "media_kind": "audio",
        "media_url": "https://cdn.futureagi.com/corpus/ep-42.wav",
        "prediction": "confirm my appointment for tuesday nine thirty",
        "reference": "please confirm my appointment for tuesday at nine thirty",
        "written_form": "Please confirm my appointment for Tuesday at 9:30.",
        "ground_truth": "SECRET_GROUND_TRUTH",
        "expected": "SECRET_EXPECTED_VALUE",
        "verifier_id": "asr_error_rate.v1",
        "score": 0.88,
        "passed": True,
        "error_rate": 0.12,
        "error_unit": "wer",
        "field_matches": [
            {
                "field": "appointment_time",
                "predicted": "9:30",
                "expected": "09:30",
                "reference": "09:30",
                "ground_truth": "09:30",
                "matched": True,
                "score": 1.0,
            }
        ],
        "tts_backend": "vertex",
        "license_spdx": "LicenseRef-FutureAGI-Synthetic",
        "evaluation_only": True,
    }
    if split is not None:
        payload["split"] = split
    return payload


@pytest.mark.parametrize(
    "held_out_split",
    ["test", "TEST", "blind", "BLIND", "held_out", "unknown", "", None],
)
def test_sanitize_corpus_episode_strips_reference_on_held_out_and_missing_splits(
    held_out_split: str | None,
) -> None:
    sanitized = sanitize_corpus_episode_evidence(_sample_episode(split=held_out_split))
    assert sanitized is not None
    assert sanitized["reference_redacted"] is True
    for forbidden in ("reference", "written_form", "ground_truth", "expected"):
        assert forbidden not in sanitized

    # Field match rows must also strip expected/reference/ground_truth values
    assert len(sanitized["field_matches"]) == 1
    row = sanitized["field_matches"][0]
    assert row["field"] == "appointment_time"
    assert row["predicted"] == "9:30"
    assert row["matched"] is True
    for forbidden in ("expected", "reference", "ground_truth", "written_form"):
        assert forbidden not in row

    # Score, metric, media, and provenance remain available for score-only UI
    assert sanitized["media_kind"] == "audio"
    assert sanitized["media_url"] == "https://cdn.futureagi.com/corpus/ep-42.wav"
    assert sanitized["verifier_id"] == "asr_error_rate.v1"
    assert sanitized["score"] == pytest.approx(0.88)
    assert sanitized["passed"] is True
    assert sanitized["error_rate"] == pytest.approx(0.12)
    assert sanitized["error_unit"] == "wer"
    assert sanitized["tts_backend"] == "vertex"
    assert sanitized["license_spdx"] == "LicenseRef-FutureAGI-Synthetic"
    assert sanitized["evaluation_only"] is True


@pytest.mark.parametrize("reveal_split", ["train", "TRAIN", "validation", "Validation"])
def test_sanitize_corpus_episode_preserves_reference_on_train_and_validation(
    reveal_split: str,
) -> None:
    sanitized = sanitize_corpus_episode_evidence(_sample_episode(split=reveal_split))
    assert sanitized is not None
    assert sanitized["reference_redacted"] is False
    assert sanitized["split"] == reveal_split.lower()
    assert (
        sanitized["reference"]
        == "please confirm my appointment for tuesday at nine thirty"
    )
    # Extra internal keys like written_form / ground_truth are still not echoed
    assert "written_form" not in sanitized
    assert "ground_truth" not in sanitized
    assert "expected" not in sanitized
    # Per-field expected values are preserved for train/validation debugging
    assert sanitized["field_matches"][0]["expected"] == "09:30"
    assert sanitized["field_matches"][0]["predicted"] == "9:30"


def test_sanitize_corpus_episode_rejects_unsafe_media_url() -> None:
    sanitized = sanitize_corpus_episode_evidence(
        {
            "media_kind": "image",
            "media_url": "javascript:alert(1)",
            "split": "train",
            "prediction": "INV-1001",
            "reference": "INV-1001",
            "score": 1.0,
            "passed": True,
        }
    )
    assert sanitized is not None
    assert sanitized["media_url"] is None
    assert sanitized["reference"] == "INV-1001"


def test_build_visual_evidence_projects_and_sanitizes_corpus_episode() -> None:
    test_call = SimpleNamespace(
        call_metadata={
            "world_state": {
                "episode": {
                    "corpus_episode": _sample_episode(split="test"),
                }
            }
        }
    )
    evidence = build_visual_evidence(test_call)
    assert evidence is not None
    corpus = evidence["corpus_episode"]
    assert corpus is not None
    assert corpus["reference_redacted"] is True
    assert "reference" not in corpus
    assert "written_form" not in corpus
    assert "ground_truth" not in corpus
    assert "expected" not in corpus
    assert corpus["score"] == pytest.approx(0.88)

    train_call = SimpleNamespace(
        call_metadata={
            "alk_visual_artifacts": {
                "corpus_episode": {
                    "media_kind": "image",
                    "media_url": "https://cdn.futureagi.com/corpus/invoice-7.png",
                    "split": "train",
                    "prediction": "Total: $142.50",
                    "reference": "Total: $142.00",
                    "verifier_id": "ocr_cer.v1",
                    "score": 0.93,
                    "passed": True,
                    "error_rate": 0.07,
                    "error_unit": "cer",
                    "license_spdx": "LicenseRef-FutureAGI-Synthetic",
                    "evaluation_only": False,
                }
            }
        }
    )
    train_ev = build_visual_evidence(train_call)
    assert train_ev is not None
    train_corpus = train_ev["corpus_episode"]
    assert train_corpus["reference_redacted"] is False
    assert train_corpus["reference"] == "Total: $142.00"
    assert train_corpus["media_kind"] == "image"
    assert train_corpus["media_url"] == "https://cdn.futureagi.com/corpus/invoice-7.png"
    assert "corpus_episode" in VISUAL_EVIDENCE_WITHHOLD_KEYS


def test_sanitize_corpus_episode_returns_none_for_invalid_or_empty_payload() -> None:
    assert sanitize_corpus_episode_evidence(None) is None
    assert sanitize_corpus_episode_evidence("not-a-dict") is None
    assert sanitize_corpus_episode_evidence({}) is None
