"""The scenarios a review reads: a suite draft started from a default that has moved is not the suite a Save carries."""

from types import SimpleNamespace

from simulate.services.harness_versioning import review


def _read_through_stubs(monkeypatch, environment, draft):
    """``review._scenarios`` with its readers replaced by ones that name the version they were asked to read."""
    monkeypatch.setattr(review, "open_draft", lambda env, piece: draft)
    monkeypatch.setattr(
        review,
        "piece_files",
        lambda env, piece, version: {f"saved:{version.name}": b""},
    )
    monkeypatch.setattr(
        review,
        "draft_files",
        lambda env, piece, version: {f"draft:{version.name}": b""},
    )
    monkeypatch.setattr(
        review,
        "item_index",
        lambda files: {
            name: SimpleNamespace(kind="scenario", key=name, value={}) for name in files
        },
    )


def test_a_stale_suite_draft_is_not_read_for_either_side(monkeypatch):
    saved = SimpleNamespace(name="s1")
    environment = SimpleNamespace(suite_version=saved, suite_version_id="s1")
    stale = SimpleNamespace(name="d", parent_id="s2", parent=SimpleNamespace(name="s2"))
    _read_through_stubs(monkeypatch, environment, stale)

    assert set(review._scenarios(environment)) == {"saved:s1"}
    assert set(review._scenarios(environment, base=True)) == {"saved:s1"}


def test_a_fresh_suite_draft_is_still_read_against_its_parent(monkeypatch):
    saved = SimpleNamespace(name="s1")
    environment = SimpleNamespace(suite_version=saved, suite_version_id="s1")
    fresh = SimpleNamespace(name="d", parent_id="s1", parent=saved)
    _read_through_stubs(monkeypatch, environment, fresh)

    assert set(review._scenarios(environment)) == {"draft:d"}
    assert set(review._scenarios(environment, base=True)) == {"saved:s1"}
