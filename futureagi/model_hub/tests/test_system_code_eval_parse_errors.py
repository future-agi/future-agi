"""Unit tests verifying system code evals raise ValueError on unparseable inputs."""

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


def test_latency_check_raises_value_error_on_unparseable_input() -> None:
    evaluate = _load_eval_fn("latency_check")
    with pytest.raises(ValueError, match="Cannot parse latency value"):
        evaluate(
            input="",
            output="https://example.com/not-a-number",
            expected="",
            context="",
            text="https://example.com/not-a-number",
            max_latency_ms=500,
        )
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


def test_fleiss_kappa_raises_value_error_on_unparseable_matrix() -> None:
    evaluate = _load_eval_fn("fleiss_kappa")
    with pytest.raises(ValueError, match="Cannot parse matrix"):
        evaluate("", "{not valid json", "", "")


def test_code_complexity_raises_value_error_on_unparseable_code() -> None:
    evaluate = _load_eval_fn("code_complexity")
    with pytest.raises(ValueError, match="Cannot parse code"):
        evaluate("", "def broken(:\n", "", "")
    assert evaluate("", "def ok(x):\n    return x + 1\n", "", "")["score"] == 1.0


def test_seed_system_evals_version_bumped_past_48() -> None:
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
    assert version is not None and version >= 49
