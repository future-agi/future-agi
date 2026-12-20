"""The seeded Demo-dataset's Groundedness column maps every input it needs.

Its template (system eval 47) requires output, input and context. The seed
mapped only output and input, so every re-run of the seeded column failed on
every row before scoring (OME-2648). Reads the shipped template definition and
the shipped demo table; no database.
"""

from pathlib import Path

import yaml

from accounts.base_data import dataset_data
from accounts.user_onboard import DEMO_GROUNDEDNESS_MAPPING

GROUNDEDNESS_YAML = (
    Path(__file__).resolve().parents[2]
    / "model_hub"
    / "system_evals"
    / "agent"
    / "groundedness.yaml"
)


def groundedness_required_keys():
    definition = yaml.safe_load(GROUNDEDNESS_YAML.read_text())
    # The seed looks the template up by this id.
    assert definition["eval_id"] == 47
    return definition["config"]["required_keys"]


def test_the_seed_maps_every_required_key_of_the_groundedness_template():
    required = groundedness_required_keys()

    assert "context" in required
    assert set(required) <= set(DEMO_GROUNDEDNESS_MAPPING)


def test_each_mapped_input_is_a_demo_source_column_with_a_value_on_every_row():
    columns = {column["id"]: column for column in dataset_data["column_config"]}

    for key, column_id in DEMO_GROUNDEDNESS_MAPPING.items():
        # A source column, created before the seed builds its eval columns.
        assert columns[column_id]["origin_type"] in {"OTHERS", "run_prompt"}, key
        for row in dataset_data["table"]:
            assert str(row[column_id]["cell_value"]).strip(), (key, row["row_id"])


def test_the_context_key_reads_the_demo_context_column():
    columns = {column["id"]: column for column in dataset_data["column_config"]}

    assert columns[DEMO_GROUNDEDNESS_MAPPING["context"]]["name"] == "context"
