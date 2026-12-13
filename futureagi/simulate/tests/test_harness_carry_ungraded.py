"""A change no check reads (graded false) touches no scenario, so a reviewed save carries every proof it does not
name; the warnings already read it that way."""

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


def _pair(user, workspace, storage, name):
    environment = _with_world(user, workspace, name, storage)
    parent = environment.environment_version
    suite = _proved_suite_of(environment, [("x", "x"), ("y", "y")])
    return parent, _reviewed_version(parent, ["x"]), suite


def _carry(parent, version, suite, reviewed):
    from simulate.models import HarnessSuiteValidation
    from simulate.services.harness_versioning.review_saved import carry_untouched_proofs

    carry_untouched_proofs(parent, version, suite, reviewed)
    return HarnessSuiteValidation.no_workspace_objects.filter(
        suite_version=suite, environment_version=version
    ).first()


def _actors_file(*, graded):
    return {
        "decision": "accepted",
        "kind": "file",
        "key": "actors.json",
        "affects": "all",
        "graded": graded,
        "revalidate": [],
    }


def test_an_ungraded_whole_file_change_carries_every_proof(user, workspace, storage):
    from simulate.models import HarnessSuiteValidation

    parent, version, suite = _pair(user, workspace, storage, "carry-ungraded-file")

    carried = _carry(parent, version, suite, [_actors_file(graded=False)])

    assert carried is not None
    assert sorted(carried.proofs) == ["x", "y"]
    assert carried.status == HarnessSuiteValidation.Status.PASSED


def test_an_ungraded_rename_keeps_the_proof_of_the_scenario_it_names(
    user, workspace, storage
):
    parent, version, suite = _pair(user, workspace, storage, "carry-ungraded-rename")
    rename = {
        "decision": "accepted",
        "kind": "scenario",
        "key": "x",
        "affects": ["x"],
        "graded": False,
        "revalidate": [],
    }

    carried = _carry(parent, version, suite, [rename])

    assert sorted(carried.proofs) == ["x", "y"]


def test_a_graded_whole_file_change_still_carries_nothing(user, workspace, storage):
    parent, version, suite = _pair(user, workspace, storage, "carry-graded-file")

    assert _carry(parent, version, suite, [_actors_file(graded=True)]) is None


def test_an_ungraded_change_beside_a_graded_one_drops_only_the_graded_scenario(
    user, workspace, storage
):
    parent, version, suite = _pair(user, workspace, storage, "carry-mixed")
    narrow = {
        "decision": "accepted",
        "kind": "tool",
        "key": "issue_refund",
        "affects": ["x"],
        "graded": True,
        "revalidate": ["x"],
    }

    carried = _carry(parent, version, suite, [_actors_file(graded=False), narrow])

    assert sorted(carried.proofs) == ["y"]
