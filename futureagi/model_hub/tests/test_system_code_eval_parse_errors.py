"""What the built-in code evals do with input they cannot parse.

Graded text that cannot be parsed scores 0 with the reason: an error would stop
an SDK batch at that item and drop the row from a CI/CD average. Settings that
cannot be parsed raise."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest
import yaml

EVALS_DIR = Path(__file__).resolve().parents[1] / "system_evals" / "function"


def _load_eval_fn(name: str):
    path = EVALS_DIR / f"{name}.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    code = data["config"]["code"]
    ns: dict[str, Any] = {}
    exec(code, ns)  # noqa: S102
    return ns["evaluate"]


def test_latency_check_scores_zero_on_unparseable_input() -> None:
    evaluate = _load_eval_fn("latency_check")
    assert evaluate(
        input="",
        output="https://example.com/not-a-number",
        expected="",
        context="",
        text="https://example.com/not-a-number",
        max_latency_ms=500,
    ) == {"score": 0.0, "reason": "Cannot parse latency value"}
    assert evaluate("", "120", "", "", text="120", max_latency_ms=500)["score"] == 1.0
    assert evaluate("", "850", "", "", text="850", max_latency_ms=500)["score"] == 0.0


def test_audio_signal_metrics_raises_value_error_on_unparseable_thresholds() -> None:
    evaluate = _load_eval_fn("audio_signal_metrics")
    with pytest.raises(ValueError, match="Invalid audio-metrics thresholds"):
        evaluate(
            input="",
            output="",
            expected="",
            context="",
            _audio_average_pitch_hz=150.0,
            _audio_estimated_snr_db=20.0,
            min_pitch_hz="not-a-float",
        )
    assert (
        evaluate(
            "",
            "",
            "",
            "",
            _audio_average_pitch_hz=150.0,
            _audio_estimated_snr_db=20.0,
            min_pitch_hz=80.0,
            max_pitch_hz=400.0,
            min_snr_db=6.0,
        )["score"]
        == 1.0
    )


def test_fleiss_kappa_scores_zero_on_unparseable_matrix() -> None:
    evaluate = _load_eval_fn("fleiss_kappa")
    assert evaluate("", "{not valid json", "", "") == {
        "score": 0.0,
        "reason": "Cannot parse matrix",
    }


def test_code_complexity_scores_zero_on_unparseable_code() -> None:
    evaluate = _load_eval_fn("code_complexity")
    broken = evaluate("", "def broken(:\n", "", "")
    assert broken["score"] == 0.0
    assert broken["reason"].startswith("Cannot parse: ")
    assert evaluate("", "def ok(x):\n    return x + 1\n", "", "")["score"] == 1.0


def test_seed_system_evals_version_bumped_past_50() -> None:
    seed_cmd_path = (
        Path(__file__).resolve().parents[1]
        / "management"
        / "commands"
        / "seed_system_evals.py"
    )
    tree = ast.parse(seed_cmd_path.read_text(encoding="utf-8"))
    version: int | None = None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Name)
                    and target.id == "SYSTEM_EVALS_VERSION"
                    and isinstance(node.value, ast.Constant)
                    and isinstance(node.value.value, int)
                ):
                    version = node.value.value
    # Installs seeded at 49 or 50 hold the code that raised on graded text.
    assert version is not None and version >= 51
