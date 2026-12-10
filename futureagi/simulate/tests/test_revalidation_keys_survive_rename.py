"""A reviewed Save keeps the member keys its touched folders reached, so a later suite rename cannot drop them from
the run warning."""

import pytest

from simulate.models import HarnessSuiteMember, HostedHarnessScenario
from simulate.tests.test_harness_candidates import _proved_suite_of, _reviewed_version
from simulate.tests.test_harness_review_api import _with_world
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True


def _renamed_suite(environment, suite, key, name):
    """A suite version after ``suite`` whose one member keeps its key under a new name and folder."""
    from simulate.tests.test_harness_readiness import _copy_version

    renamed = _copy_version(suite)
    HarnessSuiteMember.no_workspace_objects.create(
        suite_version=renamed,
        scenario=HostedHarnessScenario.all_objects.get(
            job=environment, scenario_key=key
        ),
        scenario_key=key,
        number=1,
        content={"name": name, "folder": f"scenarios/{name}"},
    )
    return renamed


def test_a_member_renamed_after_a_reviewed_save_is_still_listed_for_revalidation(
    user, workspace, storage
):
    from simulate.services.harness_versioning.review_items import saved_changes
    from simulate.services.harness_versioning.review_saved import name_saved
    from simulate.services.harness_versioning.run_warnings import _needs_revalidation

    environment = _with_world(user, workspace, "revalidate-keys-renamed", storage)
    parent = environment.environment_version
    suite = _proved_suite_of(environment, [("late-refund-2", "late_refund")])
    version = _reviewed_version(parent, ["late_refund"])

    name_saved({"environment": (version, True)}, name="")

    version.refresh_from_db()
    assert saved_changes(version.documents)[0]["revalidate_keys"] == ["late-refund-2"]
    renamed = _renamed_suite(environment, suite, "late-refund-2", "refund_delay")
    assert _needs_revalidation(version, renamed) == ["late-refund-2"]


def test_a_version_without_stored_keys_still_reads_its_folder_names(
    user, workspace, storage
):
    from simulate.services.harness_versioning.run_warnings import _needs_revalidation

    environment = _with_world(user, workspace, "revalidate-keys-legacy", storage)
    parent = environment.environment_version
    suite = _proved_suite_of(environment, [("late-refund-2", "late_refund")])
    version = _reviewed_version(parent, ["late_refund"])

    assert _needs_revalidation(version, suite) == ["late-refund-2"]
