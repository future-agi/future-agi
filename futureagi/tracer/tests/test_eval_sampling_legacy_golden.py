"""Legacy SQL is a compatibility contract; missing independent evidence fails CI."""

from pathlib import Path

import pytest

from tracer.tests._eval_sampling_legacy_golden import check_golden


@pytest.mark.django_db
def test_unmarked_policy_sql_and_versions_match_clean_dev():
    reference = (
        Path(__file__).with_name("fixtures") / "eval_sampling_legacy_757330c.json"
    )
    assert reference.is_file(), (
        "Missing 500×9 reference from clean dev 757330c; do not bless the candidate."
    )
    check_golden(reference)
