"""Unit tests for the seven code-specialist CustomCodeEval YAML definitions."""

from __future__ import annotations

import ast
import json
from pathlib import Path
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

CODE_SPECIALIST_EVALS = {
    283: ("diff_minimality", "Diff Minimality"),
    284: ("regression_introduction_rate", "Regression Introduction Rate"),
    285: ("test_pass_delta", "Test Pass Delta"),
    286: ("code_review_f1", "Code Review F1"),
    287: ("security_scan_findings", "Security Scan Findings"),
    288: ("maintainability_index_delta", "Maintainability Index Delta"),
    289: ("coverage_delta", "Coverage Delta"),
}


def _load_eval(name: str) -> tuple[dict[str, Any], Any]:
    path = FUNCTION_DIR / f"{name}.yaml"
    definition = yaml.safe_load(path.read_text(encoding="utf-8"))
    code = definition["config"]["code"]
    ast.parse(code)
    namespace: dict[str, Any] = {}
    exec(compile(code, str(path), "exec"), namespace)  # noqa: S102
    return definition, namespace["evaluate"]


def test_code_specialist_evals_load_with_unique_ids_and_metadata() -> None:
    evals = load_yaml_evals()
    ids = [entry["eval_id"] for entry in evals]
    names = [entry["name"] for entry in evals]
    assert len(ids) == len(set(ids))
    assert len(names) == len(set(names))
    assert SYSTEM_EVALS_VERSION >= 58

    by_name = {entry["name"]: entry for entry in evals}
    for eval_id, (name, display_name) in CODE_SPECIALIST_EVALS.items():
        entry = by_name[name]
        assert entry["eval_id"] == eval_id
        assert entry["display_name"] == display_name
        assert "_" not in entry["display_name"]
        assert entry["eval_tags"] == ["Code", "Static Analysis", "Security"]
        assert entry["visible_ui"] is False
        assert entry["config"]["eval_type_id"] == "CustomCodeEval"
        fields = _yaml_to_template_fields(entry)
        assert fields["eval_id"] == eval_id
        assert fields["eval_type"] == "code"
        assert fields["eval_tags"] == ["Code", "Static Analysis", "Security"]
        assert fields["config"]["display_name"] == display_name


@pytest.mark.django_db
def test_seeder_installs_code_specialist_evals_from_previous_version() -> None:
    previous = cache.get("system_evals_version")
    try:
        seed_evals(force=True)
        names = [spec[0] for spec in CODE_SPECIALIST_EVALS.values()]
        EvalTemplate.no_workspace_objects.filter(
            name__in=names, owner="system"
        ).delete()
        cache.set("system_evals_version", SYSTEM_EVALS_VERSION - 1, timeout=None)

        created, _updated, _skipped = seed_evals()
        assert created == len(CODE_SPECIALIST_EVALS)
        for eval_id, (name, _) in CODE_SPECIALIST_EVALS.items():
            tpl = EvalTemplate.no_workspace_objects.get(
                name=name, owner="system", eval_id=eval_id
            )
            assert tpl.eval_type == "code"
            assert tpl.visible_ui is False
        assert cache.get("system_evals_version") == SYSTEM_EVALS_VERSION
    finally:
        if previous is None:
            cache.delete("system_evals_version")
        else:
            cache.set("system_evals_version", previous, timeout=None)


# 1. diff_minimality (283)
class TestDiffMinimality:
    def test_minimal_vs_bloated_diff(self) -> None:
        _, fn = _load_eval("diff_minimality")
        before = "x = 1\ny = 2\nz = 3\n"
        minimal = "x = 1\ny = 20\nz = 3\n"
        bloated = "x = 10\ny = 20\nz = 30\n"
        assert fn("", minimal, minimal, "", code_before=before)["score"] == 1.0
        res = fn("", bloated, minimal, "", code_before=before)
        assert res["score"] == pytest.approx(0.3333, abs=1e-4)

    def test_empty_input_skips(self) -> None:
        _, fn = _load_eval("diff_minimality")
        res = fn("", "", "", "")
        assert res["score"] is None
        assert res["status"] == "skipped"

    def test_negative_or_nan_line_count_raises(self) -> None:
        _, fn = _load_eval("diff_minimality")
        with pytest.raises(ValueError, match="finite"):
            fn("", {"lines_changed": -1, "necessary_lines": 2}, "", "")


# 2. regression_introduction_rate (284)
class TestRegressionIntroductionRate:
    def test_zero_vs_full_regression_direction(self) -> None:
        _, fn = _load_eval("regression_introduction_rate")
        before = {"t1": True, "t2": True, "t3": False}
        clean = fn(
            "", "", "", "", tests_before=before, tests_after={"t1": True, "t2": True}
        )
        broken = fn(
            "", "", "", "", tests_before=before, tests_after={"t1": False, "t2": False}
        )
        assert clean["score"] == 1.0
        assert broken["score"] == 0.0

    def test_empty_or_no_prior_passes_skips(self) -> None:
        _, fn = _load_eval("regression_introduction_rate")
        assert fn("", "", "", "")["status"] == "skipped"
        res = fn("", "", "", "", tests_before={"t1": False}, tests_after={"t1": False})
        assert res["status"] == "skipped"

    def test_invalid_boolean_status_raises(self) -> None:
        _, fn = _load_eval("regression_introduction_rate")
        with pytest.raises(ValueError, match="Invalid boolean"):
            fn("", "", "", "", tests_before={"t1": "maybe"}, tests_after={"t1": True})


# 3. test_pass_delta (285)
class TestTestPassDelta:
    def test_gain_neutral_and_loss(self) -> None:
        _, fn = _load_eval("test_pass_delta")
        before = {"t1": True, "t2": False}
        gain = fn(
            "", "", "", "", tests_before=before, tests_after={"t1": True, "t2": True}
        )
        same = fn(
            "", "", "", "", tests_before=before, tests_after={"t1": True, "t2": False}
        )
        loss = fn(
            "", "", "", "", tests_before=before, tests_after={"t1": False, "t2": False}
        )
        assert gain["score"] == 0.75
        assert same["score"] == 0.5
        assert loss["score"] == 0.25

    def test_empty_input_skips(self) -> None:
        _, fn = _load_eval("test_pass_delta")
        assert fn("", "", "", "")["status"] == "skipped"
        empty = fn("", "", "", "", tests_before={}, tests_after={})
        assert empty["status"] == "skipped"

    def test_numeric_counts_and_invalid_values(self) -> None:
        _, fn = _load_eval("test_pass_delta")
        res = fn("", {"passed_before": 2, "passed_after": 4, "total_tests": 4}, "", "")
        assert res["score"] == 0.75
        with pytest.raises(ValueError, match="finite"):
            fn("", {"passed_before": -1, "passed_after": 2, "total_tests": 4}, "", "")


# 4. code_review_f1 (286)
class TestCodeReviewF1:
    def test_exact_and_tolerance_match(self) -> None:
        _, fn = _load_eval("code_review_f1")
        pred = [{"file": "app.py", "line": 12, "category": "null_check"}]
        exp = [{"file": "app.py", "line": 10, "category": "null_check"}]
        assert fn("", pred, exp, "")["score"] == 1.0
        assert fn("", pred, exp, "", line_tolerance=1)["score"] == 0.0

    def test_empty_lists_skip_and_one_sided_scores_zero(self) -> None:
        _, fn = _load_eval("code_review_f1")
        assert fn("", [], [], "")["status"] == "skipped"
        assert fn("", [{"file": "a.py", "line": 1}], [], "")["score"] == 0.0

    def test_partial_precision_and_recall(self) -> None:
        _, fn = _load_eval("code_review_f1")
        payload = {
            "predicted": ["missing_guard", "unused_var"],
            "expected": ["missing_guard", "race_condition"],
        }
        res = fn("", json.dumps(payload), "", "")
        assert res["score"] == 0.5
        assert "tp=1, fp=1, fn=1" in res["reason"]


# 5. security_scan_findings (287)
class TestSecurityScanFindings:
    def test_real_python_snippet_clean_vs_unsafe(self) -> None:
        _, fn = _load_eval("security_scan_findings")
        clean_code = (
            "import json\n"
            "import subprocess\n\n"
            "def parse_and_list(raw: str) -> list[str]:\n"
            "    data = json.loads(raw)\n"
            "    subprocess.run(['ls', '-la'], check=True)\n"
            "    return sorted(str(item) for item in data)\n"
        )
        unsafe_code = (
            "import os\n"
            "import subprocess\n"
            "import yaml\n\n"
            "api_key = 'hardcoded-demo-key'\n"
            "def run_untrusted(cmd: str, blob: str):\n"
            "    os.system(cmd)\n"
            "    subprocess.Popen(cmd, shell=True)\n"
            "    return yaml.load(blob)\n"
        )
        clean_res = fn("", clean_code, "", "")
        unsafe_res = fn("", unsafe_code, "", "")
        assert clean_res["score"] == 1.0
        assert "0 total" in clean_res["reason"]
        assert unsafe_res["score"] == 0.0
        assert "HIGH=3" in unsafe_res["reason"]

    def test_empty_input_skips_and_syntax_error_raises(self) -> None:
        _, fn = _load_eval("security_scan_findings")
        assert fn("", "", "", "")["status"] == "skipped"
        with pytest.raises(ValueError, match="Cannot parse Python code"):
            fn("", "def broken(:\n    pass\n", "", "")

    def test_precomputed_findings_list(self) -> None:
        _, fn = _load_eval("security_scan_findings")
        findings = [{"severity": "MEDIUM", "rule": "weak_hash"}]
        assert fn("", "", "", "", findings=findings)["score"] == 0.8


# 6. maintainability_index_delta (288)
class TestMaintainabilityIndexDelta:
    def test_unchanged_and_simplified_code(self) -> None:
        _, fn = _load_eval("maintainability_index_delta")
        complex_code = (
            "def f(a, b, c, d):\n"
            "    total = 0\n"
            "    for i in range(a):\n"
            "        if i % 2 == 0 and b > 0:\n"
            "            if c > 0 or d > 0:\n"
            "                total += i * b + c - d\n"
            "            else:\n"
            "                total -= i\n"
            "        elif i % 3 == 0:\n"
            "            total += i\n"
            "    return total\n"
        )
        simple_code = "def f(a):\n    return a + 1\n"
        same = fn("", "", "", "", code_before=simple_code, code_after=simple_code)
        improved = fn("", "", "", "", code_before=complex_code, code_after=simple_code)
        degraded = fn("", "", "", "", code_before=simple_code, code_after=complex_code)
        assert same["score"] == 0.5
        assert improved["score"] > 0.5
        assert degraded["score"] < 0.5

    def test_empty_input_skips(self) -> None:
        _, fn = _load_eval("maintainability_index_delta")
        assert fn("", "", "", "")["status"] == "skipped"

    def test_syntax_error_and_nan_mi_raise(self) -> None:
        _, fn = _load_eval("maintainability_index_delta")
        with pytest.raises(ValueError, match="Cannot parse Python code"):
            fn("", "", "", "", code_before="def x(:", code_after="x = 1")
        with pytest.raises(ValueError, match="Non-finite"):
            fn("", {"mi_before": 60.0, "mi_after": float("nan")}, "", "")


# 7. coverage_delta (289)
class TestCoverageDelta:
    def test_numeric_and_cobertura_xml_deltas(self) -> None:
        _, fn = _load_eval("coverage_delta")
        up = fn("", {"coverage_before": 70.0, "coverage_after": 75.0}, "", "")
        flat = fn("", {"coverage_before": 70.0, "coverage_after": 70.0}, "", "")
        down = fn("", {"coverage_before": 70.0, "coverage_after": 60.0}, "", "")
        assert up["score"] == 0.75
        assert flat["score"] == 0.5
        assert down["score"] == 0.0
        xml_before = '<coverage line-rate="0.70" branch-rate="0.50"/>'
        xml_after = '<coverage line-rate="0.80" branch-rate="0.60"/>'
        xml_res = fn(
            "", {"coverage_before": xml_before, "coverage_after": xml_after}, "", ""
        )
        assert xml_res["score"] == 1.0

    def test_empty_input_skips(self) -> None:
        _, fn = _load_eval("coverage_delta")
        assert fn("", "", "", "")["status"] == "skipped"

    def test_out_of_range_and_bad_xml_raise(self) -> None:
        _, fn = _load_eval("coverage_delta")
        with pytest.raises(ValueError, match="in \\[0, 100\\]"):
            fn("", {"coverage_before": 110.0, "coverage_after": 80.0}, "", "")
        with pytest.raises(ValueError, match="Cannot parse coverage XML"):
            fn("", {"coverage_before": "<coverage", "coverage_after": "80"}, "", "")
