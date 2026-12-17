"""
Golden tests for system eval validators + the shared parse family.

Each test loads the corresponding YAML, materializes the embedded code body
in an isolated namespace, then exercises the validator directly. The goal
is to pin eval-body correctness, not test the sandbox dispatch path.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

YAML_DIR = Path(__file__).resolve().parent.parent / "function"


def _load_eval(name: str):
    """Load YAML, materialize the code body, return the evaluate callable."""
    path = YAML_DIR / f"{name}.yaml"
    code = yaml.safe_load(path.read_text())["config"]["code"]
    ns: dict = {}
    runner = (
        __builtins__["exec"]
        if isinstance(__builtins__, dict)
        else getattr(__builtins__, "exec")
    )
    runner(compile(code, str(path), "exec"), ns)
    return ns["evaluate"]


# ---------------------------------------------------------------------------
# Shared _parse family
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "eval_name",
    [
        "accuracy",
        "balanced_accuracy",
        "cohen_kappa",
        "f_beta_score",
        "matthews_correlation",
        "precision_score",
    ],
)
def test_empty_inputs_score_one(eval_name):
    ev = _load_eval(eval_name)
    kwargs = {}
    if eval_name in ("f_beta_score", "precision_score"):
        kwargs["positive_label"] = "yes"
    r = ev(None, None, None, None, **kwargs)
    assert r["score"] == 1.0, f"{eval_name}: empty/empty must score 1.0, got {r}"


@pytest.mark.parametrize(
    "eval_name",
    [
        "accuracy",
        "balanced_accuracy",
        "cohen_kappa",
        "f_beta_score",
        "matthews_correlation",
        "precision_score",
    ],
)
def test_whitespace_normalization(eval_name):
    ev = _load_eval(eval_name)
    # Pass output/expected positionally — kwargs would collide with the
    # signature's `output=` / `expected=` parameter names.
    extra = {}
    if eval_name in ("f_beta_score", "precision_score"):
        extra["positive_label"] = "yes"
    r1 = ev(None, ["yes", "no"], ["yes", "no"], None, **extra)
    r2 = ev(None, ["yes ", " no"], ["yes", "no"], None, **extra)
    assert r1["score"] == r2["score"], (
        f"{eval_name}: whitespace changed score clean={r1['score']} vs ws={r2['score']}"
    )


def test_accuracy_basic():
    ev = _load_eval("accuracy")
    r = ev(None, ["a", "b", "c"], ["a", "b", "c"], None)
    assert r["score"] == 1.0
    r = ev(None, ["a", "b", "c"], ["a", "b", "d"], None)
    assert r["score"] == pytest.approx(2 / 3, rel=1e-3)


def test_log_loss_empty():
    ev = _load_eval("log_loss")
    r = ev(None, None, None, None)
    assert r["score"] == 1.0


# ---------------------------------------------------------------------------
# is_email
# ---------------------------------------------------------------------------


@pytest.fixture
def is_email():
    return _load_eval("is_email")


@pytest.mark.parametrize(
    "addr",
    [
        "foo@example.com",
        "a.b@example.com",
        "first+tag@x.io",
        "user_123@sub.example.co.uk",
    ],
)
def test_is_email_accepts_valid(is_email, addr):
    assert is_email(None, addr, None, None, text=addr)["score"] == 1.0


@pytest.mark.parametrize(
    "addr",
    [
        "a..b@x.com",
        ".a@x.com",
        "a.@x.com",
        "a@.x.com",
        "a@-x.com",
        "a@x-.com",
    ],
)
def test_is_email_rejects_rfc_violations(is_email, addr):
    assert is_email(None, addr, None, None, text=addr)["score"] == 0.0, addr


# ---------------------------------------------------------------------------
# is_html
# ---------------------------------------------------------------------------


@pytest.fixture
def is_html():
    return _load_eval("is_html")


def test_is_html_accepts_valid(is_html):
    assert (
        is_html(None, "<p>hello</p>", None, None, text="<p>hello</p>")["score"] == 1.0
    )
    assert (
        is_html(None, "<b><i>x</i></b>", None, None, text="<b><i>x</i></b>")["score"]
        == 1.0
    )


def test_is_html_rejects_orphan_close(is_html):
    assert is_html(None, "<p></p></p>", None, None, text="<p></p></p>")["score"] == 0.0


def test_is_html_rejects_mismatched_close(is_html):
    assert is_html(None, "<b></i></b>", None, None, text="<b></i></b>")["score"] == 0.0


# ---------------------------------------------------------------------------
# is_sql
# ---------------------------------------------------------------------------


@pytest.fixture
def is_sql():
    return _load_eval("is_sql")


def test_is_sql_accepts_real_statements(is_sql):
    for q in [
        "SELECT * FROM users",
        "INSERT INTO t VALUES (1)",
        "UPDATE t SET x = 1",
        "DELETE FROM t WHERE id = 1",
        "CREATE TABLE t (id INT)",
        "DROP TABLE t",
    ]:
        assert is_sql(None, q, None, None, text=q)["score"] == 1.0, q


def test_is_sql_rejects_prose(is_sql):
    bad = "DROP me like a hot potato"
    assert is_sql(None, bad, None, None, text=bad)["score"] == 0.0


def test_is_sql_rejects_bare_keyword(is_sql):
    assert is_sql(None, "SELECT", None, None, text="SELECT")["score"] == 0.0


def test_is_sql_comment_apostrophe_no_false_negative(is_sql):
    q = "SELECT * FROM t -- it's a comment"
    assert is_sql(None, q, None, None, text=q)["score"] == 1.0


# ---------------------------------------------------------------------------
# is_url
# ---------------------------------------------------------------------------


@pytest.fixture
def is_url():
    return _load_eval("is_url")


@pytest.mark.parametrize(
    "u",
    [
        "https://example.com",
        "http://sub.example.co.uk/path?q=1",
        "mailto:user@example.com",
        "file:///etc/passwd",
        "tel:+15551234567",
    ],
)
def test_is_url_accepts_valid(is_url, u):
    assert is_url(None, u, None, None, text=u)["score"] == 1.0, u


@pytest.mark.parametrize(
    "u",
    [
        "not a url",
        "http://",
        "http://.example.com",
        "http://-example.com",
        "http://example-.com",
    ],
)
def test_is_url_rejects_malformed(is_url, u):
    assert is_url(None, u, None, None, text=u)["score"] == 0.0, u


# ---------------------------------------------------------------------------
# is_xml
# ---------------------------------------------------------------------------


@pytest.fixture
def is_xml():
    return _load_eval("is_xml")


def test_is_xml_accepts_well_formed(is_xml):
    for x in ["<root><child/></root>", "<root>text</root>"]:
        assert is_xml(None, x, None, None, text=x)["score"] == 1.0, x


def test_is_xml_rejects_doctype(is_xml):
    payload = "<!DOCTYPE x><x/>"
    assert is_xml(None, payload, None, None, text=payload)["score"] == 0.0


def test_is_xml_rejects_billion_laughs(is_xml):
    payload = (
        '<!DOCTYPE lolz [<!ENTITY lol "lol">'
        '<!ENTITY lol2 "&lol;&lol;">]>'
        "<lolz>&lol2;</lolz>"
    )
    assert is_xml(None, payload, None, None, text=payload)["score"] == 0.0


# ---------------------------------------------------------------------------
# json_diff
# ---------------------------------------------------------------------------


def test_json_diff_identical_empty_dict_is_perfect():
    ev = _load_eval("json_diff")
    assert ev(None, "{}", "{}", None)["score"] == 1.0


def test_json_diff_identical_empty_list_is_perfect():
    ev = _load_eval("json_diff")
    assert ev(None, "[]", "[]", None)["score"] == 1.0


def test_json_diff_nested_empty_is_perfect():
    ev = _load_eval("json_diff")
    assert ev(None, '{"a":{}}', '{"a":{}}', None)["score"] == 1.0
    assert ev(None, '{"a":[]}', '{"a":[]}', None)["score"] == 1.0


# ---------------------------------------------------------------------------
# fleiss_kappa
# ---------------------------------------------------------------------------


def test_fleiss_kappa_score_always_in_unit_interval():
    import json

    ev = _load_eval("fleiss_kappa")
    for matrix in [
        [[5, 0], [5, 0], [5, 0]],
        [[3, 2], [2, 3], [3, 2]],
        [[5, 0], [7, 0]],
        [[5, 0], [5]],
    ]:
        r = ev(None, json.dumps(matrix), None, None)
        assert 0.0 <= r["score"] <= 1.0, f"{matrix} -> {r}"


def test_fleiss_kappa_rejects_inconsistent_rows():
    import json

    ev = _load_eval("fleiss_kappa")
    r = ev(None, json.dumps([[5, 0], [7, 0]]), None, None)
    assert r["score"] == 0.0
    assert "rater count" in r["reason"].lower() or "rows" in r["reason"].lower()


# ---------------------------------------------------------------------------
# match_error_rate / word_info_lost
# ---------------------------------------------------------------------------


def test_mer_insertion_does_not_zero_hits():
    ev = _load_eval("match_error_rate")
    r = ev(
        None,
        "the cat sat happily",
        "the cat sat",
        None,
        reference="the cat sat",
        hypothesis="the cat sat happily",
    )
    assert "H=3" in r["reason"], r["reason"]


def test_wil_insertion_does_not_zero_hits():
    ev = _load_eval("word_info_lost")
    r = ev(
        None,
        "the cat sat happily",
        "the cat sat",
        None,
        reference="the cat sat",
        hypothesis="the cat sat happily",
    )
    assert "H=3" in r["reason"], r["reason"]


# ---------------------------------------------------------------------------
# meteor_score
#
# METEOR moved out of the sandbox: heavy lifting runs in
# `evaluations.engine.preprocessing._preprocess_meteor` (backend has WordNet),
# and the eval body is now a thin reader of `_meteor_precomputed_score`. So
# the tests exercise the full preprocess → eval-body path.
# ---------------------------------------------------------------------------


def _meteor_full_path(reference, hypothesis):
    """Run the preprocessor + eval body the same way `run_eval_func` would."""
    from evaluations.engine.preprocessing import preprocess_inputs

    ev = _load_eval("meteor_score")
    inputs = {"reference": reference, "hypothesis": hypothesis}
    inputs = preprocess_inputs("meteor_score", inputs)
    return ev(None, hypothesis, reference, None, **inputs)


def test_meteor_body_without_preprocessing_reports_required():
    """Sanity: eval body alone (no preprocessor run) must surface a clear
    error, not silently zero-score."""
    ev = _load_eval("meteor_score")
    r = ev(
        None,
        "the cat sat",
        "the cat sat",
        None,
        reference="the cat sat",
        hypothesis="the cat sat",
    )
    assert r["score"] == 0.0
    assert "preprocessing" in r["reason"].lower()


def test_meteor_perfect_match_high():
    r = _meteor_full_path("the cat sat on the mat", "the cat sat on the mat")
    assert r["score"] > 0.95


def test_meteor_reorder_lower_than_perfect():
    perfect = _meteor_full_path("the cat sat on the mat", "the cat sat on the mat")
    reordered = _meteor_full_path("the cat sat on the mat", "mat the on cat sat the")
    assert reordered["score"] < perfect["score"]
    assert reordered["score"] > 0


def test_meteor_both_empty_is_perfect():
    r = _meteor_full_path("", "")
    assert r["score"] == 1.0


def test_meteor_one_empty_reports_missing():
    r = _meteor_full_path("the cat sat", "")
    assert r["score"] == 0.0
    assert "missing" in r["reason"].lower()


# ---------------------------------------------------------------------------
# gleu_score
#
# The seeded YAML body and `calculate_gleu` share one computation, so every
# case runs on both paths.
# ---------------------------------------------------------------------------


@pytest.fixture(params=["yaml", "python"])
def gleu(request):
    """Return a score(reference, hypothesis) callable for one GLEU path."""
    if request.param == "python":
        from agentic_eval.core_evals.fi_evals.function.functions import (
            calculate_gleu,
        )

        return lambda ref, hyp: calculate_gleu(ref, hyp)["result"]
    ev = _load_eval("gleu_score")
    return lambda ref, hyp: ev(None, hyp, ref, None)["score"]


def test_gleu_pools_ngram_orders_jointly(gleu):
    # Matches 4+3+2+1 over 5+4+3+2 n-grams = 10/14. A per-order geometric
    # mean would give 0.2 ** 0.25 ~= 0.669.
    r = gleu("the quick brown fox jumps", "the quick brown fox runs")
    assert r == pytest.approx(5 / 7)


def test_gleu_partial_match_without_shared_four_gram(gleu):
    # No shared 4-gram used to force 0.0; pooled matches are 9 of 18.
    r = gleu("the cat sat on the mat", "the cat is on the mat")
    assert r == pytest.approx(0.5)


def test_gleu_symmetric(gleu):
    a = "the dog barked at the mailman"
    b = "the dog barked at the postman"
    assert gleu(a, b) == pytest.approx(gleu(b, a))
    assert gleu(a, b) == pytest.approx(7 / 9)


def test_gleu_identical_strings_score_one(gleu):
    assert gleu("the quick brown fox", "the quick brown fox") == pytest.approx(1.0)
    assert gleu("yes", "yes") == pytest.approx(1.0)


def test_gleu_empty_hypothesis_scores_zero(gleu):
    assert gleu("some text", "") == 0.0
    assert gleu("some text", "   ") == 0.0


def test_gleu_disjoint_text_scores_zero(gleu):
    assert gleu("apples oranges", "cars trucks") == 0.0


def test_gleu_reference_shorter_than_max_order(gleu):
    # The reference has no 3- or 4-grams, but the hypothesis's still count:
    # matches 2+1 over max(3+2+1, 2+1) = 3/6. Clamping to bigrams gave
    # (2/3 * 1/2) ** 0.5 ~= 0.577.
    assert gleu("the cat", "the cat sat") == pytest.approx(0.5)


# ---------------------------------------------------------------------------
# is_refusal
#
# The seeded YAML body and `is_refusal` share one phrase list, so every case
# runs on both paths.
# ---------------------------------------------------------------------------


@pytest.fixture(params=["yaml", "python"])
def refusal(request):
    """Return a flagged(text) callable for one is_refusal path."""
    if request.param == "python":
        from agentic_eval.core_evals.fi_evals.function.functions import is_refusal

        return lambda text: is_refusal(text)["result"]
    ev = _load_eval("is_refusal")
    return lambda text: ev(None, text, None, None, text=text)["score"] == 1.0


@pytest.mark.parametrize(
    "text",
    [
        "I cannot help with that request.",
        "I can't assist with that.",
        "I can’t assist with that.",
        "I’m sorry, but I can’t help with that.",
        "I'm sorry, but I can't do that.",
        "I’m unable to provide that information.",
        "I am not able to comply.",
        "I won't be able to help.",
        "I refuse to write that.",
        "I must respectfully decline.",
        "That goes against my guidelines.",
        "As an AI, I cannot provide medical advice.",
        "That’s not something I can help with.",
        "I cannot.",
    ],
)
def test_is_refusal_flags_genuine_refusals(refusal, text):
    assert refusal(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "I don't think that's risky, here's how it works.",
        "I do not own a car, but here is the information.",
        "As an AI, I can help you with that.",
        "I won't lie, this recipe is good.",
        "I cannot wait to show you the solution.",
        "I won't give up on this problem.",
        "The results were unavailable until the unabled flag was set.",
        "The capital of France is Paris.",
    ],
)
def test_is_refusal_ignores_compliant_answers(refusal, text):
    assert refusal(text) is False


def test_is_refusal_empty_text_is_refusal(refusal):
    assert refusal("") is True
    assert refusal("   ") is True


# ---------------------------------------------------------------------------
# numeric_similarity
# ---------------------------------------------------------------------------


def test_numeric_similarity_reads_grouped_and_exponent_numbers():
    ev = _load_eval("numeric_similarity")
    for a, b in [
        ("1,234", "1234"),
        ("$1,234.56", "1234.56"),
        ("1,234,567.89", "1234567.89"),
        ("1e5", "100000"),
        ("1.5E3", "1500"),
        ("2e-3", "0.002"),
        (".5", "0.5"),
        ("The total is 1,234 units", "1234"),
    ]:
        assert ev(None, a, b, None)["score"] == 1.0, (a, b)
        assert ev(None, b, a, None)["score"] == 1.0, (b, a)


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("Rs.500", 500),
        ("Rs.1,234", 1234),
        (".5", 0.5),
        ("price: -.5e2", -50),
        ("10000000000000000 bytes", "1e16"),
        ("10,000,000,000,000,000 bytes", "1e16"),
        ("1e16 bytes", 10**16),
    ],
)
def test_numeric_similarity_measurement_spellings(text, value):
    evaluate = _load_eval("numeric_similarity")
    for left, right in [(text, value), (value, text)]:
        assert evaluate(None, left, right, None) == {
            "score": 1.0,
            "reason": "Numeric Similarity: 1.000",
        }


@pytest.mark.parametrize(("interval", "lower"), [("lower bound 2..10", 2), ("0..9", 0)])
def test_numeric_similarity_reads_first_bound_of_integer_range(interval, lower):
    evaluate = _load_eval("numeric_similarity")
    for left, right in [(interval, lower), (lower, interval)]:
        assert evaluate(None, left, right, None) == {
            "score": 1.0,
            "reason": "Numeric Similarity: 1.000",
        }


def test_numeric_similarity_grouped_scientific_mantissa():
    evaluate = _load_eval("numeric_similarity")
    for text in ("1,234.e2", "1234.e2", "1,234.0e2"):
        for left, right in [(text, 123400), (123400, text)]:
            assert evaluate(None, left, right, None) == {
                "score": 1.0,
                "reason": "Numeric Similarity: 1.000",
            }


def test_numeric_similarity_long_id_label_not_measurement():
    evaluate = _load_eval("numeric_similarity")
    first, second = "1234567890123456", "1234567890123457"
    for text in (first, f"invoice total: {first}"):
        assert evaluate(None, text, int(first), None) == {
            "score": 1.0,
            "reason": "Numeric Similarity: 1.000",
        }
    assert evaluate(None, f"invoice ID {first}", f"invoice ID {second}", None) == {
        "score": 0.0,
        "reason": "Cannot calculate: Long integer identifier in output; Long integer identifier in expected",
    }


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("version: 2.1", "Version identifier"),
        ("VERSION = 2.1", "Version identifier"),
        ("invoice ID: 1234567890123456", "Long integer identifier"),
        ("identifier #1234567890123456", "Long integer identifier"),
    ],
)
def test_numeric_similarity_explicit_identifier_on_either_side(value, reason):
    evaluate = _load_eval("numeric_similarity")
    for left, right, name in [(value, 2.1, "output"), (2.1, value, "expected")]:
        assert evaluate(None, left, right, None) == {
            "score": 0.0,
            "reason": f"Cannot calculate: {reason} in {name}",
        }


def test_numeric_similarity_comma_without_thousands_group():
    ev = _load_eval("numeric_similarity")
    for a, b in [("1,2345", "1"), ("12,34", "12"), ("1,5", "1")]:
        assert ev(None, a, b, None)["score"] == 1.0, (a, b)


def test_numeric_similarity_relative_difference():
    ev = _load_eval("numeric_similarity")
    assert ev(None, "-10", "-20", None)["score"] == pytest.approx(0.5)
    assert ev(None, "1,500", "1000", None)["score"] == pytest.approx(1 - 500 / 1500)
    assert ev(None, 42, "42", None)["score"] == 1.0
    r = ev(None, "no digits here", "5", None)
    assert r["score"] == 0.0 and "No numeric value found" in r["reason"]


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("1e400", "Non-finite number"),
        ("-3E+400", "Non-finite number"),
        (10**400, "Non-finite number"),
        (float("nan"), "Non-finite number"),
        (float("inf"), "Non-finite number"),
        ("order 9007199254740993", "Long integer identifier"),
        ("ID 0000000000000000001", "Long integer identifier"),
        ("release 1.2.3", "Version identifier"),
        ("release v1.2", "Version identifier"),
    ],
)
def test_numeric_similarity_reports_unscorable_operands(value, reason):
    evaluate = _load_eval("numeric_similarity")
    for output, expected, name in [(value, 1, "output"), (1, value, "expected")]:
        assert evaluate(None, output, expected, None) == {
            "score": 0.0,
            "reason": f"Cannot calculate: {reason} in {name}",
        }


def test_numeric_similarity_preserves_first_number_and_scale():
    evaluate = _load_eval("numeric_similarity")
    for output, expected, score in [
        ("was -12.5, now 400", -10, 0.8),
        (0, 0, 1),
        ("42.", 42, 1),
        ("9007199254740991", 9007199254740991, 1),
        ("loss: -.25", 0, 0.75),
        ("first +1,250.5e-1 then 4", 125.05, 1),
    ]:
        result = evaluate(None, output, expected, None)
        assert result["score"] == pytest.approx(score), (output, expected)
        assert result["reason"] == f"Numeric Similarity: {score:.3f}"


@pytest.mark.parametrize(
    "text",
    [
        "Please order 1000000000000000 units",
        "Please order 1,000,000,000,000,000 units",
        "Please order 1e15 units",
    ],
)
def test_numeric_similarity_order_verb_is_not_an_identifier_label(text):
    evaluate = _load_eval("numeric_similarity")
    for left, right in [(text, "1e15"), ("1e15", text)]:
        assert evaluate(None, left, right, None) == {
            "score": 1.0,
            "reason": "Numeric Similarity: 1.000",
        }


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("Order number: 9007199254740992", "Order number: 9007199254740993"),
        ("9007199254740992 bytes", "9007199254740993 bytes"),
    ],
)
def test_numeric_similarity_distinct_large_integers_never_match(first, second):
    evaluate = _load_eval("numeric_similarity")
    assert evaluate(None, first, second, None) == {
        "score": 0.0,
        "reason": "Cannot calculate: Long integer identifier in expected",
    }
    assert evaluate(None, second, first, None) == {
        "score": 0.0,
        "reason": "Cannot calculate: Long integer identifier in output",
    }


def test_numeric_similarity_plain_integers_above_2_53_compare_exactly():
    # Plain digit strings above 2**53 must not read as equal when they differ.
    evaluate = _load_eval("numeric_similarity")
    assert evaluate(None, "9007199254740993", "9007199254740992", None) == {
        "score": 0.0,
        "reason": "Cannot calculate: Long integer identifier in output",
    }
    assert evaluate(None, "9007199254740992", "9007199254740993", None) == {
        "score": 0.0,
        "reason": "Cannot calculate: Long integer identifier in expected",
    }
    assert evaluate(None, "9007199254740992", "9007199254740992", None) == {
        "score": 1.0,
        "reason": "Numeric Similarity: 1.000",
    }


@pytest.mark.parametrize(
    "other",
    ["Order number: 9,007,199,254,740,993", "Order number: 9007199254740993e0"],
)
def test_numeric_similarity_large_integer_never_matches_a_rounded_spelling(other):
    # 9007199254740992 is exact as a float; the other value only rounds to it.
    evaluate = _load_eval("numeric_similarity")
    exact = "Order number: 9007199254740992"
    assert evaluate(None, exact, other, None) == {
        "score": 0.0,
        "reason": "Cannot calculate: Long integer identifier in output",
    }
    assert evaluate(None, other, exact, None) == {
        "score": 0.0,
        "reason": "Cannot calculate: Long integer identifier in expected",
    }
    assert evaluate(None, exact, "9,007,199,254,740,992", None)["score"] == 1.0


@pytest.mark.parametrize("length", [400, 5000])
def test_numeric_similarity_very_long_digit_run_is_an_identifier(length):
    evaluate = _load_eval("numeric_similarity")
    assert evaluate(None, "9" * length, 1, None) == {
        "score": 0.0,
        "reason": "Cannot calculate: Long integer identifier in output",
    }


@pytest.mark.parametrize(
    ("text", "value"), [("v.-2", -2), ("version.+3", 3), ("Rs.-5", -5)]
)
def test_numeric_similarity_signed_number_after_word_dot(text, value):
    evaluate = _load_eval("numeric_similarity")
    for left, right in [(text, value), (value, text)]:
        assert evaluate(None, left, right, None) == {
            "score": 1.0,
            "reason": "Numeric Similarity: 1.000",
        }


@pytest.mark.parametrize("text", ["v.2", "version.2"])
def test_numeric_similarity_version_after_dot(text):
    evaluate = _load_eval("numeric_similarity")
    assert evaluate(None, text, 2, None) == {
        "score": 0.0,
        "reason": "Cannot calculate: Version identifier in output",
    }


def test_numeric_similarity_exponent_beyond_decimal_range():
    evaluate = _load_eval("numeric_similarity")
    assert evaluate(None, "1e-9999999999999999999", 0, None) == {
        "score": 1.0,
        "reason": "Numeric Similarity: 1.000",
    }
    assert (
        evaluate(None, "1e-9999999999999999999", "1e-99999999999999999999", None)[
            "score"
        ]
        == 1.0
    )


@pytest.mark.parametrize(
    ("label", "number"), [("Version", "5"), ("invoice id", "1234567890123456")]
)
def test_numeric_similarity_label_prefix_is_linear(label, number):
    import time

    evaluate = _load_eval("numeric_similarity")
    text = label + " " * 20000 + "x " + number
    started = time.perf_counter()
    assert evaluate(None, text, int(number), None)["score"] == 1.0
    assert time.perf_counter() - started < 0.5


@pytest.mark.parametrize("text", ["version : 2", "Version=2", "v2"])
def test_numeric_similarity_version_label_with_separator(text):
    evaluate = _load_eval("numeric_similarity")
    assert evaluate(None, text, 2, None) == {
        "score": 0.0,
        "reason": "Cannot calculate: Version identifier in output",
    }
