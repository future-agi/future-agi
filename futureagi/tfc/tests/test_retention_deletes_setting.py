"""``RETENTION_DELETES_DATA`` decides about data that does not come back, so only the one
word turns the deletion on."""

import pytest
from django.core.exceptions import ImproperlyConfigured

from tfc.settings.retention_deletes import read_retention_deletes


@pytest.mark.parametrize("value", ["true", "TRUE", "True", " true "])
def test_true_deletes_in_upper_and_lower_case(value):
    assert read_retention_deletes(value) is True


@pytest.mark.parametrize("value", ["false", "FALSE", "False", " false\n"])
def test_false_never_deletes(value):
    assert read_retention_deletes(value) is False


@pytest.mark.parametrize("value", [None, "", "  "])
def test_without_a_word_the_switch_is_not_set(value):
    assert read_retention_deletes(value) is None


@pytest.mark.parametrize(
    "value",
    ["1", "0", "yes", "no", "on", "off", "y", "t", "ture", "true false", '"true"'],
)
def test_every_other_word_stops_the_start(value):
    with pytest.raises(ImproperlyConfigured, match="must be true or false"):
        read_retention_deletes(value)
