import builtins
import re
from pathlib import Path

import yaml

YAML_PATH = Path(__file__).parent.parent / "function/answer_similarity.yaml"
SEED_COMMAND = Path(__file__).parents[2] / "management/commands/seed_system_evals.py"


def _score(response, expected):
    code = yaml.safe_load(YAML_PATH.read_text(encoding="utf-8"))["config"]["code"]
    namespace: dict = {}
    builtins.exec(compile(code, str(YAML_PATH), "exec"), namespace)
    return namespace["evaluate"](
        None, response, expected, None, comparator="PhoneticSimilarity"
    )["score"]


def test_soundex_matches_standard_examples():
    non_matches = (("Tymczak", "Tymcza"), ("Honeyman", "Honey"), ("Baba", "Baa"))
    for pair in non_matches:
        assert _score(*pair) == 0.0
    matches = (("Robert", "Rupert"), ("Ashcraft", "Ashcroft"), ("Pfister", "Phister"))
    for pair in matches:
        assert _score(*pair) == 1.0
    assert _score("", "") == 1.0 and _score("Smith", "") == 0.0
    assert _score("Jackson", "Jone") == 0.0 and _score("foo_bar", "foo-bar") == 0.0
    assert _score("Washington", "Wasington") == 1.0 and _score("Lee", "Lea") == 1.0
    assert _score("Gutierrez", "Gutierres") == 1.0 and _score("José", "Jose") == 1.0
    assert _score("A", "AE") == 1.0 and _score("123", "456") == 1.0
    assert _score("a", "A") == 1.0
    source = SEED_COMMAND.read_text(encoding="utf-8")
    match = re.search(r"^SYSTEM_EVALS_VERSION\s*=\s*(\d+)", source, re.M)
    assert match and int(match.group(1)) > 62
