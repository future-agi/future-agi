import pytest

from agentic_eval.core_evals.fi_evals.grounded.similarity import PhoneticSimilarity
from agentic_eval.core_evals.fi_evals.grounded.wrapper import AnswerSimilarity
from agentic_eval.core_evals.fi_metrics.metric_type import MetricType
from agentic_eval.core_evals.fi_utils.fi_logging_helper import FiLoggingHelper
from agentic_eval.core_evals.llm_services.fi_api_service import FiApiService

p = PhoneticSimilarity()


def test_identical_sound():
    assert p.compare("Smith", "Smyth") == 1.0


def test_totally_different():
    assert p.compare("Smith", "Johnson") == 0.0


def test_empty_strings():
    assert p.compare("", "") == 1.0


def test_one_empty():
    assert p.compare("Smith", "") == 0.0


def test_mixed_case():
    assert p.compare("SMITH", "smith") == 1.0


def test_multi_word():
    assert p.compare("Robert Smith", "Rupert Smyth") == 1.0


@pytest.mark.parametrize(
    ("word", "expected"),
    [
        ("Robert", "R163"),
        ("Rupert", "R163"),
        ("Rubin", "R150"),
        # A vowel or Y separates equal codes.
        ("Tymczak", "T522"),
        ("Honeyman", "H555"),
        # The first letter's code follows the same rule.
        ("Baba", "B100"),
        ("Jackson", "J250"),
        ("Pfister", "P236"),
        ("Lloyd", "L300"),
        ("Schmidt", "S530"),
        # H and W do not separate equal codes.
        ("Ashcraft", "A261"),
        ("Ashcroft", "A261"),
        ("BoothDavis", "B312"),
        ("Arwra", "A600"),
        # Codes are padded or cut to four characters.
        ("Lee", "L000"),
        ("Washington", "W252"),
        # The code does not depend on case.
        ("tymczak", "T522"),
        ("TYMCZAK", "T522"),
        # A word that does not start with a letter has the empty code.
        ("", "0000"),
        ("123", "0000"),
        ("1st", "0000"),
        ("_name", "0000"),
        ("!?", "0000"),
    ],
)
def test_soundex_code(word, expected):
    assert p._get_soundex_code(word) == expected


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ("Tymczak", "Tymcza", 0.0),
        ("Honeyman", "Honey", 0.0),
        ("Baba", "Baa", 0.0),
        ("Ashcraft", "Ashcroft", 1.0),
        ("Pfister", "Phister", 1.0),
        ("Robert Tymczak", "Rupert Tymcza", 1 / 3),
        ("Robert, Tymczak!", "Tymczak Rupert", 1.0),
        ("!?", "...", 1.0),
        ("!?", "Smith", 0.0),
    ],
)
def test_phonetic_similarity_score(left, right, expected):
    assert p.compare(left, right) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("response", "expected_response", "score", "failure"),
    [
        ("Ashcraft", "Ashcroft", 1.0, False),
        ("Tymczak", "Tymcza", 0.0, True),
    ],
)
def test_phonetic_answer_similarity(
    monkeypatch, response, expected_response, score, failure
):
    monkeypatch.setattr(FiApiService, "log_usage", lambda **kwargs: None)
    monkeypatch.setattr(FiLoggingHelper, "create_eval_request", lambda **kwargs: None)
    evaluator = AnswerSimilarity(
        comparator={"default": "PhoneticSimilarity"},
        failure_threshold={"default": 0.5},
    )
    (result,) = evaluator.run(
        response=response, expected_response=expected_response
    ).eval_results
    assert result["metrics"] == [
        {"id": MetricType.SIMILARITY_SCORE.value, "value": score}
    ]
    assert result["failure"] is failure
