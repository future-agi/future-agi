from types import SimpleNamespace

import pytest

from simulate.services import harness_source_generation as generation
from simulate.services import harness_source_reviews as reviews
from simulate.services import harness_sources

_HIDDEN = {"tested_agent": False, "participant_ids": []}
_VISIBLE = {"tested_agent": True, "participant_ids": []}


def _all_hidden():
    return {
        "record_reviews": [{"audience": _HIDDEN}],
        "policy_reviews": [{"audience": _HIDDEN, "rules": []}],
        "reference_reviews": [{"audience": _HIDDEN}],
    }


def _accepted(*visibility):
    """An accepted review whose sources carry the visibility its acceptance recorded;
    ``None`` is a source recorded without one."""
    sources = [{"visibility": one} if one else {} for one in visibility]
    return SimpleNamespace(
        owner=None, accepted_artifact_digest="", preview={"sources": sources}
    )


class _Reserved(Exception):
    pass


def _reserved(*_):
    raise _Reserved


@pytest.mark.parametrize(
    "visibility", [("evaluator_only",), ("evaluator_only", "evaluator_only")]
)
def test_reserve_queues_nothing_when_the_agent_sees_no_source(monkeypatch, visibility):
    monkeypatch.setattr(harness_sources, "read_accepted_snapshot", _reserved)
    row = _accepted(*visibility)

    assert generation.reserve(row, None) is None
    assert generation.reserve(row, None, refuse_unsaved_edits=True) is None


@pytest.mark.parametrize(
    "visibility",
    [("agent_visible",), ("evaluator_only", "agent_visible"), (None,), ()],
)
def test_reserve_goes_on_when_the_agent_sees_a_source(monkeypatch, visibility):
    monkeypatch.setattr(harness_sources, "read_accepted_snapshot", _reserved)

    with pytest.raises(_Reserved):
        generation.reserve(_accepted(*visibility), None)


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


def test_environment_accept_of_an_all_hidden_import_queues_the_acceptance(started):
    row = _row(reviews.Owner.ENVIRONMENT)

    _accept(row, _all_hidden())

    # Not refused: the import goes on, and only its scenario generation is skipped.
    assert row.state == reviews.State.ACCEPTING
    assert row.acceptance["decisions"] == _all_hidden()
    assert len(started) == 1


def test_environment_accept_with_a_visible_source_queues_the_acceptance(started):
    row = _row(reviews.Owner.ENVIRONMENT)

    _accept(row, {**_all_hidden(), "reference_reviews": [{"audience": _VISIBLE}]})

    assert row.state == reviews.State.ACCEPTING
    assert len(started) == 1
