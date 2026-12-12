"""A chat's run detail grades cancelled and skipped calls as the run tallies do."""

import pytest

from simulate.services.hosted_harness_conversation import conversation_runs
from simulate.services.run_outcome import receipt_outcome_counts
from simulate.tests.test_hosted_harness_conversation import (
    _chat_run,
    _detail_matching_the_list,
    _shown,
)
from simulate.tests.test_run_failure_attribution import _call, _seal

pytestmark = pytest.mark.django_db


def _stopped(call):
    call.status = "cancelled"
    call.save(update_fields=["status"])


@pytest.mark.parametrize("allocated", [False, True], ids=["registration", "trial"])
def test_detail_shows_a_stopped_call_as_cancelled(organization, workspace, allocated):
    run, hosted, conversation = _chat_run(organization, workspace)
    job, _ = hosted
    call, _ = _seal(run, hosted, "stopped", None, allocated=allocated)
    _stopped(call)

    calls = _detail_matching_the_list(conversation, job)

    # The raw receipt status stays as sealed; the stopped call is its own outcome.
    assert _shown(calls) == [(1, "errored", "cancelled")]
    assert receipt_outcome_counts([job.pk])[job.pk]["by_status"] == {"cancelled": 1}


@pytest.mark.parametrize("stopped", [False, True], ids=["ran", "stopped"])
def test_detail_shows_a_skipped_receipt_as_skipped(organization, workspace, stopped):
    run, hosted, conversation = _chat_run(organization, workspace)
    job, _ = hosted
    call, _ = _seal(run, hosted, "skipped", None, sealed="skipped")
    if stopped:
        _stopped(call)

    calls = _detail_matching_the_list(conversation, job)

    assert _shown(calls) == [(1, "skipped", "skipped")]


def test_detail_adds_up_to_the_tally_with_passed_cancelled_and_skipped_calls(
    organization, workspace
):
    run, hosted, conversation = _chat_run(organization, workspace)
    job, _ = hosted
    _seal(run, hosted, "kept", None, sealed="passed")
    stopped, _ = _seal(run, hosted, "stopped", None)
    _stopped(stopped)
    _seal(run, hosted, "skipped", None, sealed="skipped")

    calls = _detail_matching_the_list(conversation, job)

    assert _shown(calls) == [
        (1, "errored", "cancelled"),
        (1, "passed", "passed"),
        (1, "skipped", "skipped"),
    ]


def test_a_stopped_call_with_no_receipt_is_tallied_but_has_no_detail_row(
    organization, workspace
):
    run, hosted, conversation = _chat_run(organization, workspace)
    job, _ = hosted
    _seal(run, hosted, "kept", None, sealed="passed")
    # Stopped before its receipt arrived: no registration, no receipt.
    _call(run, status="cancelled")

    calls = conversation_runs(conversation, run_id=str(job.pk))["calls"]

    # Pins the documented gap: the tally counts the call, the detail has no row.
    assert [(call["status"], call["outcome"]) for call in calls] == [
        ("passed", "passed")
    ]
    assert receipt_outcome_counts([job.pk])[job.pk]["by_status"] == {
        "passed": 1,
        "cancelled": 1,
    }
