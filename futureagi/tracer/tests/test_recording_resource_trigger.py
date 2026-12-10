"""The evidence trigger of the lists: a run, not a call, starts the read.

A list starts its trace evidence read where a page row names a call or a
simulation mark, or else where the organization has any simulation run (every
call belongs to one). So a mark held only in a span's resource attributes
starts the read in an organization with a run and no call.
"""

from __future__ import annotations

import pytest

from simulate.tests.test_call_recording_read_paths import _voice_run
from simulate.utils.recording_visibility import organization_has_calls
from tracer.services.simulation_recordings import (
    spans_may_link_a_call,
    spans_name_a_link,
)

RUN_ID = "11111111-1111-4111-8111-111111111111"


# --- organization_has_calls -----------------------------------------------------


@pytest.mark.django_db
def test_an_organization_with_a_run_and_no_call_has_calls(organization, workspace):
    _voice_run(organization, workspace, calls=0)

    assert organization_has_calls(organization, {}) is True


@pytest.mark.django_db
def test_an_organization_with_no_run_has_no_calls(organization):
    assert organization_has_calls(organization, {}) is False


def test_an_unknown_organization_may_have_calls():
    assert organization_has_calls(None, {}) is True


@pytest.mark.django_db
def test_the_run_check_is_asked_once_per_memo(
    organization, workspace, django_assert_num_queries
):
    _voice_run(organization, workspace, calls=0)
    memo: dict = {}

    assert organization_has_calls(organization, memo) is True
    with django_assert_num_queries(0):
        assert organization_has_calls(organization, memo) is True
        assert organization_has_calls(organization.id, memo) is True


@pytest.mark.django_db
def test_the_run_check_does_not_read_another_organizations_runs(
    organization, workspace
):
    from accounts.models.organization import Organization

    _voice_run(organization, workspace, calls=0)
    other = Organization.objects.create(name="Trigger Other Org")

    assert organization_has_calls(other, {}) is False


# --- spans_name_a_link ----------------------------------------------------------


def test_a_resource_only_flat_mark_names_a_link():
    triple = ({}, None, {"fi.simulation.origin": "simulation"})

    assert spans_name_a_link([triple]) is True


def test_a_resource_only_nested_mark_names_a_link():
    triple = ({}, None, {"fi": {"simulation": {"origin": "simulation"}}})

    assert spans_name_a_link([triple]) is True


def test_a_resource_only_run_reference_names_a_link():
    triple = (
        {},
        None,
        {"fi.simulation.origin": "simulation", "fi.simulation.run_id": RUN_ID},
    )

    assert spans_name_a_link([triple]) is True


def test_a_triple_with_empty_resources_and_no_marks_names_no_link():
    assert spans_name_a_link([({}, None, {})]) is False
    assert spans_name_a_link([({}, None, None)]) is False


def test_pairs_still_work():
    assert spans_name_a_link([({}, None)]) is False
    assert spans_name_a_link([({"fi.simulation.origin": "simulation"}, None)]) is True


@pytest.mark.django_db
def test_a_resource_only_mark_starts_the_read_without_asking_the_organization(
    organization,
):
    triple = ({}, None, {"fi.simulation.origin": "simulation"})

    # An organization with no run: only the triple's mark can start the read.
    assert spans_may_link_a_call(organization, [triple], {}) is True


@pytest.mark.django_db
def test_an_unmarked_page_reads_only_where_the_organization_has_a_run(
    organization, workspace
):
    page = [({}, None, {})]

    assert spans_may_link_a_call(organization, page, {}) is False
    _voice_run(organization, workspace, calls=0)
    assert spans_may_link_a_call(organization, page, {}) is True
