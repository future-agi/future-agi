"""A change that may touch every scenario lists, to prove again, the scenarios of the saved suite as well as the
draft's, so one the suite draft renames or removes is not left out."""

from types import SimpleNamespace

from simulate.services.harness_versioning import review
from simulate.services.harness_versioning.references import ALL


def _review_of_one_change(monkeypatch, *, affected, graded, draft_keys, saved_keys):
    """``draft_review`` over one environment draft whose one change affects ``affected``, with the suite as the
    drafts would leave it (``draft_keys``) and as it is saved (``saved_keys``)."""
    draft = SimpleNamespace(
        id="d1",
        revision=1,
        parent_id="p1",
        parent=SimpleNamespace(hash="h"),
        documents={},
    )
    change = {
        "id": "rule:one",
        "kind": "rule",
        "key": "one",
        "action": "added",
        "summary": "Add rule",
        "draft_digest": "x",
        "decision": "accepted",
    }
    monkeypatch.setattr(
        review,
        "open_draft",
        lambda env, piece: draft if piece == "environment" else None,
    )
    monkeypatch.setattr(
        review, "_piece_changes", lambda env, piece, one: [dict(change)]
    )

    def scenarios(env, base=False):
        return {key: {} for key in (saved_keys if base else draft_keys)}

    monkeypatch.setattr(review, "_scenarios", scenarios)
    monkeypatch.setattr(review, "affects", lambda *args: affected)
    monkeypatch.setattr(review, "depends_on", lambda *args, **kwargs: [])
    monkeypatch.setattr(review, "graded", lambda one: graded)
    monkeypatch.setattr(review, "_restore_summary", lambda env, one: None)
    monkeypatch.setattr(review, "review_digest", lambda *args: "digest")
    return review.draft_review(SimpleNamespace())["changes"][0]


def test_a_change_to_every_scenario_lists_a_scenario_the_suite_draft_removed(
    monkeypatch,
):
    result = _review_of_one_change(
        monkeypatch,
        affected=ALL,
        graded=True,
        draft_keys=["a", "renamed-k"],
        saved_keys=["a", "k"],
    )

    assert result["revalidate"] == ["a", "k", "renamed-k"]


def test_a_change_naming_scenarios_lists_only_those(monkeypatch):
    result = _review_of_one_change(
        monkeypatch,
        affected=["a"],
        graded=True,
        draft_keys=["a", "renamed-k"],
        saved_keys=["a", "k"],
    )

    assert result["revalidate"] == ["a"]


def test_an_ungraded_change_lists_nothing(monkeypatch):
    result = _review_of_one_change(
        monkeypatch,
        affected=ALL,
        graded=False,
        draft_keys=["a"],
        saved_keys=["a", "k"],
    )

    assert result["revalidate"] == []
