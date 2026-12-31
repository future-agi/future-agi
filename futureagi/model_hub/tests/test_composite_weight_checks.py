"""What composite weights, choice scores and file cells accept, without a database."""

from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from model_hub.models.choices import DataTypeChoices
from model_hub.serializers.eval_runner import UserEvalSerializer
from model_hub.utils import composite_weight_checks
from model_hub.utils.composite_weight_checks import (
    WEIGHTS_KEY,
    check_binding_weights,
    check_child_weights,
)
from model_hub.utils.scoring import choice_label_error
from model_hub.views.develop_dataset import AddRowsFromFile
from model_hub.views.separate_evals import _is_choices_output

CHILDREN = {"a": 1.0, "b": 1.0}
NOT_WEIGHTS = [
    True,
    False,
    -0.1,
    float("nan"),
    float("inf"),
    "heavy",
    None,
    [1],
    10**400,
]


@pytest.mark.parametrize("weight", NOT_WEIGHTS)
def test_a_value_that_is_no_weight_is_refused(weight):
    with pytest.raises(ValueError, match="Weight for 'a' must"):
        check_child_weights({"a": weight, "b": 1}, CHILDREN)


@pytest.mark.parametrize(
    "weights",
    [None, {}, {"a": 3, "b": 0.5}, {"a": "0.5"}, {"a": 0, "b": 2}, {"a": 0}],
)
def test_weights_that_leave_a_child_counting_are_accepted(weights):
    # {"a": 0} alone is fine: b keeps its own weight.
    check_child_weights(weights, CHILDREN)


def test_weights_that_leave_no_child_counting_are_refused():
    for weights, children in (
        ({"a": 0, "b": 0}, CHILDREN),
        ({"a": 0}, {"a": 1.0, "b": 0.0}),
    ):
        with pytest.raises(ValueError, match="greater than 0"):
            check_child_weights(weights, children)


def test_an_id_that_is_no_child_is_refused_by_name():
    with pytest.raises(ValueError, match="not children of this composite: other"):
        check_child_weights({"a": 1, "other": 1}, CHILDREN)
    check_child_weights({"a": 1, "other": 1}, CHILDREN, also_known={"other"})


@pytest.mark.parametrize("weight", [True, -1, "nan"])
def test_the_dataset_eval_serializer_refuses_the_same_values(weight):
    serializer = UserEvalSerializer(
        data={
            "name": "weighted",
            "template_id": "t",
            "config": {},
            WEIGHTS_KEY: {"a": weight},
        }
    )
    assert not serializer.is_valid()
    assert WEIGHTS_KEY in serializer.errors


@pytest.fixture
def composite():
    template = SimpleNamespace(id="t", template_type="composite", config={})
    with patch.object(composite_weight_checks, "CompositeEvalChild") as model:
        links = model.no_workspace_objects.filter.return_value
        links.values_list.return_value = list(CHILDREN.items())
        yield template


# Every place a caller states a binding's weights.
PLACES = [
    lambda weights: {WEIGHTS_KEY: weights},
    lambda weights: {"config": {WEIGHTS_KEY: weights}},
    lambda weights: {"config": {"config": {WEIGHTS_KEY: weights}}},
    lambda weights: {"config": {"run_config": {WEIGHTS_KEY: weights}}},
]


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize(
    "weights", [["a", 1], {"a": True}, {"a": -1}, {"a": 0, "b": 0}, {"other": 1}]
)
def test_a_binding_is_checked_wherever_it_states_weights(composite, place, weights):
    check_binding_weights(place({"a": 2}), composite)
    with pytest.raises(ValueError):
        check_binding_weights(place(weights), composite)


def test_only_a_composite_reads_weights():
    single = SimpleNamespace(id="t", template_type="single", config={})
    check_binding_weights({WEIGHTS_KEY: {"irrelevant": -1}}, single)


def _metric(template_id="t"):
    return SimpleNamespace(
        template_id=template_id,
        composite_weight_overrides={"a": 1, "removed": 2},
        config={},
        pinned_version=None,
    )


def test_an_edit_may_send_back_the_weight_of_a_removed_child(composite):
    entry = {WEIGHTS_KEY: {"a": 3, "removed": 2}}
    check_binding_weights(entry, composite, metric=_metric())
    for metric in (None, _metric("another template")):
        with pytest.raises(ValueError, match="removed"):
            check_binding_weights(entry, composite, metric=metric)


def test_a_jury_may_weigh_the_children_saved_with_its_version(composite):
    saved = SimpleNamespace(config_snapshot={"jury": {"seats": []}})
    check_binding_weights({WEIGHTS_KEY: {"saved": 1}}, composite, version=saved)
    with pytest.raises(ValueError, match="negative"):
        check_binding_weights({WEIGHTS_KEY: {"saved": -1}}, composite, version=saved)


@pytest.mark.parametrize("scores", [None, {}])
def test_missing_choices_are_an_error_only_when_required(scores):
    assert choice_label_error(scores) is None
    assert choice_label_error(scores, required=True)
    assert choice_label_error({"Yes": 1, "No": 0}, required=True) is None


@pytest.mark.parametrize(
    ("output_type", "config", "expected"),
    [
        ("deterministic", {}, True),
        (None, {"output": "choices"}, True),
        ("pass_fail", {"output": "choices"}, False),
        ("percentage", None, False),
        (None, None, False),
    ],
)
def test_choices_output_is_read_from_the_config_of_older_rows(
    output_type, config, expected
):
    assert _is_choices_output(output_type, config) is expected


@pytest.mark.parametrize(
    "data_type", [DataTypeChoices.TEXT, DataTypeChoices.JSON, DataTypeChoices.IMAGE]
)
@pytest.mark.parametrize("blank", [None, float("nan"), np.nan, pd.NA, pd.NaT])
def test_a_blank_file_value_is_an_empty_cell(data_type, blank):
    resolve = AddRowsFromFile._media_resolver("dataset")
    column = SimpleNamespace(name="checks", data_type=data_type.value)
    assert resolve(0, column, blank) == ""


@pytest.mark.parametrize(
    ("value", "cell"),
    [
        (0, "0"),
        (0.0, "0.0"),
        (False, "False"),
        ("", ""),
        ("None", "None"),
        ([], "[]"),
        ([None, 1], "[None, 1]"),
        ({"a": None}, "{'a': None}"),
    ],
)
def test_a_value_that_is_not_blank_is_kept(value, cell):
    resolve = AddRowsFromFile._media_resolver("dataset")
    column = SimpleNamespace(name="checks", data_type=DataTypeChoices.TEXT.value)
    assert resolve(0, column, value) == cell
