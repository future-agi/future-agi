"""Unit tests for the four hybrid voice CustomCodeEval YAML definitions."""

from __future__ import annotations

import ast
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from django.core.cache import cache

from model_hub.management.commands.seed_system_evals import (
    SYSTEM_EVALS_VERSION,
    _yaml_to_template_fields,
    load_yaml_evals,
    seed_evals,
)
from model_hub.models.evals_metric import EvalTemplate

FUNCTION_DIR = Path(__file__).resolve().parent.parent / "function"

HYBRID_VOICE_EVALS = {
    253: ("stt_confidence_score", "STT Confidence Score"),
    254: ("pronunciation_accuracy", "Pronunciation Accuracy"),
    255: ("mean_opinion_score", "Mean Opinion Score"),
    256: ("speaker_similarity", "Speaker Similarity"),
}


def _load_eval(name: str) -> tuple[dict[str, Any], Any]:
    path = FUNCTION_DIR / f"{name}.yaml"
    definition = yaml.safe_load(path.read_text(encoding="utf-8"))
    code = definition["config"]["code"]
    ast.parse(code)
    namespace: dict[str, Any] = {}
    exec(compile(code, str(path), "exec"), namespace)  # noqa: S102
    return definition, namespace["evaluate"]


def test_hybrid_voice_evals_load_with_unique_ids_and_metadata() -> None:
    evals = load_yaml_evals()
    ids = [entry["eval_id"] for entry in evals]
    names = [entry["name"] for entry in evals]
    assert len(ids) == len(set(ids))
    assert len(names) == len(set(names))
    assert SYSTEM_EVALS_VERSION >= 59

    by_name = {entry["name"]: entry for entry in evals}
    for eval_id, (name, display_name) in HYBRID_VOICE_EVALS.items():
        entry = by_name[name]
        assert entry["eval_id"] == eval_id
        assert entry["display_name"] == display_name
        assert "_" not in entry["display_name"]
        assert entry["eval_tags"] == ["Voice", "Audio", "Hybrid"]
        assert entry["visible_ui"] is False
        assert entry["config"]["eval_type_id"] == "CustomCodeEval"
        fields = _yaml_to_template_fields(entry)
        assert fields["eval_id"] == eval_id
        assert fields["eval_type"] == "code"
        assert fields["config"]["display_name"] == display_name


def test_stt_confidence_score_inline_kwonly_and_overflow_guard(monkeypatch) -> None:
    _, evaluate = _load_eval("stt_confidence_score")

    res = evaluate(
        "",
        json.dumps({"words": [{"confidence": 0.9}, {"confidence": 0.7}]}),
        "",
        "",
    )
    assert res["score"] == pytest.approx(0.8, abs=1e-4)

    # Large finite positive avg_logprob must not raise OverflowError.
    huge_lp = evaluate(
        "",
        json.dumps({"segments": [{"avg_logprob": 1000.0}]}),
        "",
        "",
    )
    assert huge_lp["score"] == 1.0

    skipped = evaluate("", "", "", "")
    assert skipped["status"] == "skipped"
    assert skipped["score"] is None

    fake_mod = types.ModuleType("fi.evals.local.voice.stt")

    def _compute_stt_confidence(*, audio_path: str):
        assert audio_path == "/tmp/sample.wav"
        return SimpleNamespace(score=0.9123)

    fake_mod.compute_stt_confidence = _compute_stt_confidence
    monkeypatch.setitem(sys.modules, "fi.evals.local.voice.stt", fake_mod)
    via_model = evaluate("", "/tmp/sample.wav", "", "")
    assert via_model["score"] == pytest.approx(0.9123, abs=1e-4)

    # Non-finite model return must skip cleanly rather than inflating to 1.0.
    fake_mod.compute_stt_confidence = lambda *, audio_path: SimpleNamespace(
        score=float("nan")
    )
    nan_res = evaluate("", "/tmp/sample.wav", "", "")
    assert nan_res["status"] == "skipped"
    assert nan_res["score"] is None


def test_pronunciation_accuracy_phonemes_and_kwonly_model(monkeypatch) -> None:
    _, evaluate = _load_eval("pronunciation_accuracy")

    exact = evaluate(
        "",
        json.dumps(
            {
                "observed_phonemes": ["HH", "AH", "L", "OW"],
                "reference_phonemes": ["HH", "AH", "L", "OW"],
            }
        ),
        "",
        "",
    )
    assert exact["score"] == 1.0

    partial = evaluate(
        "",
        json.dumps(
            {
                "observed_phonemes": ["HH", "AA", "L", "OW"],
                "reference_phonemes": ["HH", "AH", "L", "OW"],
            }
        ),
        "",
        "",
    )
    assert partial["score"] == pytest.approx(0.75, abs=1e-4)

    fake_mod = types.ModuleType("fi.evals.local.voice.pronunciation")

    def _compute_pron(*, reference_text: str, audio_path: str):
        assert reference_text == "hello world"
        assert audio_path == "/tmp/hello.wav"
        return SimpleNamespace(score=0.875)

    fake_mod.compute_pronunciation_accuracy = _compute_pron
    monkeypatch.setitem(sys.modules, "fi.evals.local.voice.pronunciation", fake_mod)
    via_model = evaluate(
        "",
        json.dumps({"audio_path": "/tmp/hello.wav"}),
        "hello world",
        "",
    )
    assert via_model["score"] == pytest.approx(0.875, abs=1e-4)

    skipped = evaluate("", "", "", "")
    assert skipped["status"] == "skipped"


def test_mean_opinion_score_normalization_and_boundary_one(monkeypatch) -> None:
    _, evaluate = _load_eval("mean_opinion_score")

    res = evaluate("", json.dumps({"mos_scores": [4.0, 5.0]}), "", "")
    assert res["score"] == pytest.approx(0.875, abs=1e-4)

    low = evaluate("", json.dumps({"mos": 1.0}), "", "")
    assert low["score"] == 0.0

    fake_mod = types.ModuleType("fi.evals.local.voice.mos")

    def _compute_mos_worst(*, audio_path: str):
        assert audio_path == "/tmp/bad.wav"
        return SimpleNamespace(mos=1.0, normalized_score=0.0)

    fake_mod.compute_mos = _compute_mos_worst
    monkeypatch.setitem(sys.modules, "fi.evals.local.voice.mos", fake_mod)
    worst = evaluate("", "/tmp/bad.wav", "", "")
    assert worst["score"] == 0.0

    # Raw float 1.0 fallback must also map to 0.0 (never invert to 1.0).
    fake_mod.compute_mos = lambda *, audio_path: 1.0
    worst_raw = evaluate("", "/tmp/bad.wav", "", "")
    assert worst_raw["score"] == 0.0

    # Non-finite MOS must skip cleanly.
    fake_mod.compute_mos = lambda *, audio_path: SimpleNamespace(
        mos=float("nan"), normalized_score=float("nan")
    )
    nan_res = evaluate("", "/tmp/bad.wav", "", "")
    assert nan_res["status"] == "skipped"


def test_speaker_similarity_embeddings_kwonly_and_nan_overflow(monkeypatch) -> None:
    _, evaluate = _load_eval("speaker_similarity")

    identical = evaluate(
        "",
        json.dumps({"embedding": [1.0, 0.0], "target_embedding": [1.0, 0.0]}),
        "",
        "",
    )
    assert identical["score"] == 1.0

    opposite = evaluate(
        "",
        json.dumps({"embedding": [1.0, 0.0], "target_embedding": [-1.0, 0.0]}),
        "",
        "",
    )
    assert opposite["score"] == 0.0

    # Very large finite coordinates must not overflow to NaN/Inf.
    huge = evaluate(
        "",
        json.dumps({"embedding": [1e200, 0.0], "target_embedding": [1e200, 0.0]}),
        "",
        "",
    )
    assert huge["score"] == 1.0

    with pytest.raises(ValueError, match="dimensions must match"):
        evaluate(
            "",
            json.dumps({"embedding": [1.0, 0.0], "target_embedding": [1.0]}),
            "",
            "",
        )

    fake_mod = types.ModuleType("fi.evals.local.voice.speaker")

    def _compute_sim(*, reference_audio: str, candidate_audio: str):
        assert reference_audio == "/tmp/ref.wav"
        assert candidate_audio == "/tmp/cand.wav"
        return SimpleNamespace(cosine_similarity=0.5, normalized_score=0.75)

    fake_mod.compute_speaker_similarity = _compute_sim
    monkeypatch.setitem(sys.modules, "fi.evals.local.voice.speaker", fake_mod)
    via_model = evaluate("", "/tmp/cand.wav", "/tmp/ref.wav", "")
    assert via_model["score"] == pytest.approx(0.75, abs=1e-4)

    fake_mod.compute_speaker_similarity = (
        lambda *, reference_audio, candidate_audio: SimpleNamespace(
            cosine_similarity=float("nan"), normalized_score=float("nan")
        )
    )
    nan_res = evaluate("", "/tmp/cand.wav", "/tmp/ref.wav", "")
    assert nan_res["status"] == "skipped"


@pytest.mark.django_db
def test_seeder_installs_hybrid_voice_evals_from_version_58() -> None:
    previous = cache.get("system_evals_version")
    try:
        seed_evals(force=True)
        names = [spec[0] for spec in HYBRID_VOICE_EVALS.values()]
        EvalTemplate.no_workspace_objects.filter(
            name__in=names, owner="system"
        ).delete()
        cache.set("system_evals_version", 58, timeout=None)

        created, _updated, _skipped = seed_evals()
        assert created == len(HYBRID_VOICE_EVALS)
        for eval_id, (name, _) in HYBRID_VOICE_EVALS.items():
            tpl = EvalTemplate.no_workspace_objects.get(
                name=name, owner="system", eval_id=eval_id
            )
            assert tpl.eval_type == "code"
    finally:
        if previous is None:
            cache.delete("system_evals_version")
        else:
            cache.set("system_evals_version", previous, timeout=None)
