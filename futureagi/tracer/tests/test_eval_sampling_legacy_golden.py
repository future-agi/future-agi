"""Legacy SQL is a compatibility contract; missing independent evidence fails CI."""

from pathlib import Path

import pytest

from tracer.tests._eval_sampling_legacy_golden import REFRESH_COMMAND, check_golden


@pytest.mark.django_db
def test_unmarked_policy_sql_and_versions_match_clean_dev():
    reference = Path(__file__).with_name("fixtures") / "eval_sampling_legacy.json"
    assert reference.is_file(), (
        "Missing the legacy sampling SQL reference generated on clean dev; "
        f"never bless the candidate. Generate it with: {REFRESH_COMMAND}"
    )
    check_golden(reference)
