"""The demo "Answer Similarity" column (bleu_score) must score the generated
answer against the expected answer, not the other way round (OME-2650 item 3).
"""

import json
from pathlib import Path

from accounts import user_onboard

DEMO_DIR = Path(user_onboard.__file__).resolve().parent / "demo_dataset"


def _column_names():
    data = json.loads((DEMO_DIR / "table_data.json").read_text())
    return {col["id"]: col["name"] for col in data["column_config"]}


def test_reference_is_expected_answer_and_hypothesis_is_generated_answer():
    rev_col_map = {
        user_onboard.DEMO_EXPECTED_ANSWER_COL: "new-expected",
        user_onboard.DEMO_GENERATED_ANSWER_COL: "new-generated",
    }

    config = user_onboard.demo_answer_similarity_instance_config(rev_col_map)

    assert config["mapping"] == {
        "reference": "new-expected",
        "hypothesis": "new-generated",
    }


def test_demo_column_ids_name_the_expected_and_generated_answers():
    names = _column_names()

    assert names[user_onboard.DEMO_EXPECTED_ANSWER_COL] == "answer"
    assert names[user_onboard.DEMO_GENERATED_ANSWER_COL] == "generated answer"
