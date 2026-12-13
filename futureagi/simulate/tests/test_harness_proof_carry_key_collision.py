"""A change names a scenario by folder. A member whose kept key only equals that folder's name (it was renamed away
from it) is not the scenario named, so its proof is carried."""

import pytest

from simulate.tests.test_harness_candidates import (
    _proved_suite_of,
    _reviewed_version,
    _with_world,
)
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True


def test_a_kept_key_that_matches_a_later_scenarios_folder_keeps_its_proof(
    user, workspace, storage
):
    from simulate.models import HarnessSuiteValidation
    from simulate.services.harness_versioning.review_saved import name_saved
    from simulate.services.harness_versioning.run_warnings import _needs_revalidation

    environment = _with_world(user, workspace, "proofs-key-collision", storage)
    parent = environment.environment_version
    suite = _proved_suite_of(
        environment,
        [
            ("late-refund", "refund_old"),
            ("late-refund-2", "late_refund"),
            ("untouched", "untouched"),
        ],
    )
    version = _reviewed_version(parent, ["late_refund"])

    name_saved({"environment": (version, True)}, name="")

    carried = HarnessSuiteValidation.no_workspace_objects.get(
        suite_version=suite, environment_version=version
    )
    assert sorted(carried.proofs) == ["late-refund", "untouched"]
    assert _needs_revalidation(version, suite) == ["late-refund-2"]


def test_a_name_only_a_key_answers_to_still_reaches_that_member(
    user, workspace, storage
):
    from simulate.models import HarnessSuiteValidation
    from simulate.services.harness_versioning.review_saved import name_saved

    environment = _with_world(user, workspace, "proofs-key-fallback", storage)
    parent = environment.environment_version
    suite = _proved_suite_of(
        environment, [("old-name", "new_name"), ("untouched", "untouched")]
    )
    version = _reviewed_version(parent, ["old_name"])

    name_saved({"environment": (version, True)}, name="")

    carried = HarnessSuiteValidation.no_workspace_objects.get(
        suite_version=suite, environment_version=version
    )
    assert sorted(carried.proofs) == ["untouched"]


def test_folders_that_differ_only_by_case_or_dash_are_one_name():
    from simulate.services.harness_versioning.review_saved import touched_members

    members = [
        ("a", {"name": "a", "folder": "scenarios/Late-Refund"}),
        ("b", {"name": "b", "folder": "scenarios/late_refund"}),
        ("c", {"name": "c", "folder": "scenarios/other"}),
    ]

    assert touched_members({"late_refund"}, members) == {"a", "b"}


def test_a_touched_name_answered_by_a_folder_leaves_a_key_match_alone():
    from simulate.services.harness_versioning.review_saved import touched_members

    members = [
        ("late-refund", {"name": "refund_old", "folder": "scenarios/refund_old"}),
        ("late-refund-2", {"name": "late_refund", "folder": "scenarios/late_refund"}),
    ]

    assert touched_members({"late_refund"}, members) == {"late-refund-2"}
