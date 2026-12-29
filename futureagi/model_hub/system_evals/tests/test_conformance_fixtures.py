"""Exercise the shipped function YAML bodies against named input/output examples."""

import json
from pathlib import Path

import pytest

from .test_validators import _load_eval

FIXTURES = Path(__file__).parent / "fixtures" / "conformance.json"


@pytest.mark.parametrize(
    ("name", "case"),
    [
        pytest.param(name, case, id=f"{name}-{case['id']}")
        for name, cases in json.loads(FIXTURES.read_text()).items()
        for case in cases
    ],
)
def test_yaml_conformance(name, case):
    evaluate = _load_eval(name)
    args = {"input": None, "output": None, "expected": None, "context": None}
    args.update(case["args"])
    assert ("score" in case) != ("raises" in case)
    if "raises" in case:
        with pytest.raises({"ValueError": ValueError}[case["raises"]]):
            evaluate(**args)
        return

    result = evaluate(**args)
    assert result["score"] == pytest.approx(case["score"], abs=case.get("tol", 0))
    if "reason_contains" in case:
        assert case["reason_contains"] in result["reason"]
