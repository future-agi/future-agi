"""Regression tests for the BLEU code embedded in the system eval YAMLs."""

import ast
import builtins
import math
from pathlib import Path

import pytest
import yaml

YAML_DIR = Path(__file__).resolve().parent.parent / "function"
SEED_COMMAND = (
    YAML_DIR.parent.parent / "management" / "commands" / "seed_system_evals.py"
)


@pytest.fixture(params=["bleu_score", "code_bleu"])
def metric(request):
    path = YAML_DIR / f"{request.param}.yaml"
    definition = yaml.safe_load(path.read_text())
    ns: dict = {}
    vars(builtins)["exec"](compile(definition["config"]["code"], str(path), "exec"), ns)
    return request.param, ns["evaluate"], definition["pass_threshold"]


def _expected_score(name, bleu, kw_score=None):
    # code_bleu is 0.7 * BLEU + 0.3 * keyword recall. With no reference keywords
    # (kw_score None) it is BLEU alone, so plain text earns no keyword credit.
    if name == "code_bleu" and kw_score is not None:
        return 0.7 * bleu + 0.3 * kw_score
    return bleu


@pytest.mark.parametrize(
    "text",
    ["Paris", "return x", "the cat sat", "the cat sat here", "the cat sat here today"],
)
def test_exact_matches_score_one_at_any_length(metric, text):
    _, evaluate, threshold = metric
    result = evaluate(None, text, text, None)
    assert result["score"] == pytest.approx(1.0)
    assert result["score"] >= threshold
    assert isinstance(result["reason"], str)


@pytest.mark.parametrize(
    "hypothesis,reference",
    [
        ("London", "Paris"),
        ("London Berlin", "Paris Rome"),
        ("London Berlin Madrid", "Paris Rome Tokyo"),
        ("London Berlin Madrid Oslo", "Paris Rome Tokyo Dublin"),
    ],
)
def test_disjoint_answer_scores(metric, hypothesis, reference):
    _, evaluate, threshold = metric
    score = evaluate(None, hypothesis, reference, None)["score"]
    assert 0 <= score < threshold


def test_keyword_free_reference_gets_no_keyword_credit(metric):
    _, evaluate, threshold = metric
    result = evaluate(
        None, "London Berlin Madrid Oslo", "Paris Rome Tokyo Dublin", None
    )
    # Add-one smoothing over orders 1-4: p = 1/5, 1/4, 1/3, 1/2 -> (1/120) ** 0.25.
    assert result["score"] == pytest.approx((1 / 120) ** 0.25)
    assert result["score"] < threshold
    assert isinstance(result["reason"], str)


def test_keyword_reference_still_weights_keyword_recall():
    definition = yaml.safe_load((YAML_DIR / "code_bleu.yaml").read_text())
    ns: dict = {}
    vars(builtins)["exec"](
        compile(definition["config"]["code"], "code_bleu", "exec"), ns
    )
    # The reference keyword "return" is matched, so recall is 1 and the score is
    # 0.7 * BLEU + 0.3. Unigram p = 2/5; orders 2-4 are unmatched: 1/4, 1/3, 1/2.
    score = ns["evaluate"](None, "return a b c", "return d e f", None)["score"]
    bleu = (2 / 5 * 1 / 4 * 1 / 3 * 1 / 2) ** 0.25
    assert score == pytest.approx(0.7 * bleu + 0.3)


def test_library_code_bleu_follows_the_same_keyword_rule():
    from agentic_eval.core_evals.fi_evals.function.functions import (
        calculate_code_bleu,
    )

    # Same inputs as the seeded-template tests above, so both paths agree.
    plain = calculate_code_bleu("Paris Rome Tokyo Dublin", "London Berlin Madrid Oslo")
    assert plain["result"] == pytest.approx((1 / 120) ** 0.25)
    assert "no reference keywords" in plain["reason"]

    code = calculate_code_bleu("return d e f", "return a b c")
    bleu = (2 / 5 * 1 / 4 * 1 / 3 * 1 / 2) ** 0.25
    assert code["result"] == pytest.approx(0.7 * bleu + 0.3)

    # Six tokens still average orders 1-4 only, with add-one for the unmatched 4-grams.
    longer = calculate_code_bleu(
        "return the cat sleeps over there", "return the cat sat near here"
    )
    bleu = (4 / 7 * 1 / 2 * 2 / 5 * 1 / 4) ** 0.25
    assert longer["result"] == pytest.approx(0.7 * bleu + 0.3)


@pytest.mark.parametrize("text", ["Paris", "return x", "the cat sat"])
def test_library_code_bleu_scores_short_exact_matches_as_one(text):
    from agentic_eval.core_evals.fi_evals.function.functions import (
        calculate_code_bleu,
    )

    # One, two and three tokens; "return x" also takes the keyword branch.
    assert calculate_code_bleu(text, text)["result"] == pytest.approx(1.0)


@pytest.mark.parametrize(
    "hypothesis,reference,bleu",
    [
        ("London", "Paris", 0.1),
        ("London Berlin", "Paris Rome", math.sqrt(0.1 / 2 * 0.1)),
        (
            "London Berlin Madrid",
            "Paris Rome Tokyo",
            (0.1 / 3 * 0.1 / 2 * 0.1) ** (1 / 3),
        ),
    ],
)
def test_library_code_bleu_keeps_short_disjoint_pairs_low(hypothesis, reference, bleu):
    from agentic_eval.core_evals.fi_evals.function.functions import (
        calculate_code_bleu,
    )

    # Unmatched orders of a short hypothesis use 0.1 / count, as the template does.
    score = calculate_code_bleu(reference, hypothesis)["result"]
    assert score == pytest.approx(bleu)
    assert score < 0.5


@pytest.mark.parametrize(
    "hypothesis,reference",
    [
        ("return x", "return y"),
        ("Paris extra tokens", "Paris"),
        ("Paris", "Paris is beautiful"),
        ("Paris Paris", "Paris"),
    ],
)
def test_library_code_bleu_matches_the_template_on_short_hypotheses(
    hypothesis, reference
):
    from agentic_eval.core_evals.fi_evals.function.functions import (
        calculate_code_bleu,
    )

    definition = yaml.safe_load((YAML_DIR / "code_bleu.yaml").read_text())
    ns: dict = {}
    vars(builtins)["exec"](
        compile(definition["config"]["code"], "code_bleu", "exec"), ns
    )
    # Keyword, longer-hypothesis, brevity-penalty and clipped-count cases.
    expected = ns["evaluate"](None, hypothesis, reference, None)["score"]
    score = calculate_code_bleu(reference, hypothesis)["result"]
    assert score == pytest.approx(expected)


def test_shorter_hypothesis_keeps_brevity_penalty(metric):
    name, evaluate, _ = metric
    score = evaluate(None, "Paris", "Paris is beautiful", None)["score"]
    # The reference keyword "is" is missing from the hypothesis, so kw_score is 0.
    assert score == pytest.approx(_expected_score(name, math.exp(-2), kw_score=0.0))


def test_orders_are_limited_by_hypothesis_not_reference(metric):
    name, evaluate, threshold = metric
    score = evaluate(None, "Paris extra tokens", "Paris", None)["score"]
    # Unigram overlap is 1/3 (+1 smoothing); higher orders have no matches.
    bleu = (0.5 * (0.1 / 2) * 0.1) ** (1 / 3)
    assert score == pytest.approx(_expected_score(name, bleu))
    assert score < threshold


def test_repeated_tokens_still_use_clipped_counts(metric):
    name, evaluate, _ = metric
    score = evaluate(None, "Paris Paris", "Paris", None)["score"]
    assert score == pytest.approx(_expected_score(name, math.sqrt((2 / 3) * 0.1)))


def test_longer_partial_matches_preserve_existing_nonzero_smoothing(metric):
    name, evaluate, _ = metric
    score = evaluate(None, "a b c d e x", "a b c d e f", None)["score"]
    assert score == pytest.approx(_expected_score(name, (3 / 7) ** 0.25))


@pytest.mark.parametrize(
    "hypothesis,reference,bleu,kw_score",
    [
        ("the cat x y", "the cat sat on", 0.47287080450158786, None),
        (
            "return the cat sat near here",
            "return the cat sleeps over there",
            0.4111336169005197,
            1.0,
        ),
    ],
)
def test_long_partial_matches_keep_add_one_for_missing_orders(
    metric, hypothesis, reference, bleu, kw_score
):
    name, evaluate, _ = metric
    # Historical BLEU scores; the second pair's reference keyword is matched.
    assert evaluate(None, hypothesis, reference, None)["score"] == pytest.approx(
        _expected_score(name, bleu, kw_score)
    )


@pytest.mark.parametrize(
    "hypothesis,reference",
    [("", "Paris"), ("Paris", ""), (None, None), ("  ", "Paris")],
)
def test_missing_or_empty_hypothesis_still_scores_zero(metric, hypothesis, reference):
    _, evaluate, _ = metric
    assert evaluate(None, hypothesis, reference, None)["score"] == 0.0


def test_explicit_reference_and_hypothesis_overrides(metric):
    _, evaluate, _ = metric
    result = evaluate(
        None, "London", "Berlin", None, hypothesis="Paris", reference="Paris"
    )
    assert result["score"] == pytest.approx(1.0)


def test_seed_version_advances_past_the_broken_templates():
    tree = ast.parse(SEED_COMMAND.read_text())
    version = next(
        ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "SYSTEM_EVALS_VERSION"
            for target in node.targets
        )
    )
    assert version > 28
