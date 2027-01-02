import pytest

from agentic_eval.core_evals.fi_utils.exceptions import EvalConfigError
from model_hub.views.utils.evals import failed_evaluation_reason

from .test_builtin_errors import run_body


@pytest.mark.parametrize(
    "name,params,required",
    [
        ("contains_all", {"keywords": ["Hel", "lo"]}, "keywords"),
        ("contains_none", {"keywords": ["Good"]}, "keywords"),
        ("ends_with", {"substring": "lo"}, "substring"),
        ("length_greater_than", {"min_length": 4}, "min_length"),
        ("length_less_than", {"max_length": 6}, "max_length"),
        ("contains", {"keyword": "hello", "case_sensitive": False}, "keyword"),
        ("contains_any", {"keywords": ["hello"], "case_sensitive": False}, "keywords"),
        ("regex", {"pattern": "^Hell"}, "pattern"),
        ("starts_with", {"substring": "hello", "case_sensitive": False}, "substring"),
        ("length_between", {"min_length": 0, "max_length": 5}, "min_length"),
        ("length_between", {"min_length": 0, "max_length": 5}, "max_length"),
    ],
)
def test_required_settings(name, params, required):
    missing = {k: v for k, v in params.items() if k != required}
    with pytest.raises(EvalConfigError) as exc:
        run_body(name, {"text": "Hello", **missing})
    assert failed_evaluation_reason(exc.value) == f"{required} is required"
    assert run_body(name, {"text": "Hello", **params})["result"] == 1
    mismatch = "Good" if name == "length_greater_than" else "Goodbye"
    assert run_body(name, {"text": mismatch, **params})["result"] == 0
