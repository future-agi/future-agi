from types import SimpleNamespace

import pytest

from simulate.services import harness_source_reviews as reviews
from simulate.services import harness_sources
from simulate.services.hosted_harness import HostedHarnessError

_HIDDEN = {"tested_agent": False, "participant_ids": []}
_VISIBLE = {"tested_agent": True, "participant_ids": []}


def _all_hidden():
    return {
        "record_reviews": [{"audience": _HIDDEN}],
        "policy_reviews": [{"audience": _HIDDEN, "rules": []}],
        "reference_reviews": [{"audience": _HIDDEN}],
    }


@pytest.mark.parametrize(
    "decisions",
    [
        _all_hidden(),
        {"reference_reviews": [{"audience": {"tested_agent": False}}]},
        {"reference_reviews": [{"audience": {}}]},
    ],
)
def test_all_hidden_import_is_refused(decisions):
    with pytest.raises(HostedHarnessError) as caught:
        reviews._require_agent_visible_source(decisions)

    assert caught.value.code == "source_agent_visible_required"
    assert caught.value.status_code == 422


@pytest.mark.parametrize(
    "decisions",
    [
        {},
        {"record_reviews": [], "policy_reviews": [], "reference_reviews": []},
        {**_all_hidden(), "reference_reviews": [{"audience": _VISIBLE}]},
        {"record_reviews": [{"audience": _HIDDEN}, {}]},
        {"record_reviews": [{"audience": None}]},
    ],
)
def test_import_with_a_visible_or_unmarked_source_is_allowed(decisions):
    reviews._require_agent_visible_source(decisions)


def _row(owner_kind):
    saved = []
    row = SimpleNamespace(
        id="review-id",
        state=reviews.State.READY,
        owner=object(),
        owner_kind=owner_kind,
        revision=3,
        draft_digest="draft",
        staged_digest="staged",
        acceptance=None,
        acceptance_key=None,
        acceptance_digest=None,
        saved=saved,
    )
    row.save = lambda **kwargs: saved.append(kwargs)
    row.refresh_from_db = lambda: None
    return row


@pytest.fixture
def started(monkeypatch):
    started = []
    monkeypatch.setattr(reviews, "_require_no_unsaved_scenario_edits", lambda _: None)
    monkeypatch.setattr(reviews, "_required_basis", lambda *_: None)
    monkeypatch.setattr(reviews, "_build_selection", lambda *_: False)
    monkeypatch.setattr(reviews, "_read_staging", lambda _row: {})
    monkeypatch.setattr(harness_sources, "_checked_review", lambda *_: {})
    monkeypatch.setattr(
        reviews, "_start_after_commit", lambda *args: started.append(args)
    )
    return started


def _accept(row, decisions):
    request = SimpleNamespace(user=SimpleNamespace(id="user-id"))
    return reviews._accept(
        request,
        row,
        expected_revision=3,
        expected_draft_digest="draft",
        decisions=decisions,
        idempotency_key="key",
    )


def test_environment_accept_refuses_all_hidden_before_recording(started):
    row = _row(reviews.Owner.ENVIRONMENT)

    with pytest.raises(HostedHarnessError) as caught:
        _accept(row, _all_hidden())

    assert caught.value.code == "source_agent_visible_required"
    assert row.state == reviews.State.READY
    assert row.saved == []
    assert started == []


def test_environment_accept_with_a_visible_source_queues_the_acceptance(started):
    row = _row(reviews.Owner.ENVIRONMENT)

    _accept(row, {**_all_hidden(), "reference_reviews": [{"audience": _VISIBLE}]})

    assert row.state == reviews.State.ACCEPTING
    assert len(started) == 1
