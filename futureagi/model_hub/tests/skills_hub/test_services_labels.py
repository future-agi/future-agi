"""Compare-and-swap promotion, limits, history and transactional rollback."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

import pytest
from django.db import connection

from model_hub.models.skills_hub import HubSkillLabelEvent
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.labels import (
    label_history,
    remove_label,
    replace_version_labels,
    set_label,
)

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


def test_label_cas_and_history(hub_skill, publish_skill, hub_actor, make_skill_files):
    publish_skill(hub_skill)
    publish_skill(hub_skill, files=make_skill_files(body="Next procedure"))
    pointer = set_label(
        skill=hub_skill,
        actor=hub_actor,
        name="production",
        version_number=1,
        expected_version=None,
    )
    assert pointer.version.number == 1
    with pytest.raises(SkillsHubError) as exc:
        set_label(
            skill=hub_skill,
            actor=hub_actor,
            name="production",
            version_number=2,
            expected_version=None,
        )
    assert exc.value.code == "label_conflict" and exc.value.detail == {
        "current_version": 1
    }
    with pytest.raises(SkillsHubError) as exc:
        set_label(
            skill=hub_skill,
            actor=hub_actor,
            name="production",
            version_number=2,
            expected_version=9,
        )
    assert exc.value.code == "label_conflict"
    set_label(
        skill=hub_skill,
        actor=hub_actor,
        name="production",
        version_number=2,
        expected_version=1,
        note="Ready for production",
    )
    set_label(
        skill=hub_skill,
        actor=hub_actor,
        name="production",
        version_number=2,
        expected_version=2,
    )
    history = list(label_history(skill=hub_skill, label="production"))
    assert [(event.from_version, event.to_version) for event in history] == [
        (1, 2),
        (None, 1),
    ]
    assert history[0].actor_id == hub_actor.user.pk
    assert history[0].note == "Ready for production"
    with pytest.raises(SkillsHubError) as exc:
        remove_label(
            skill=hub_skill, actor=hub_actor, name="production", expected_version=1
        )
    assert exc.value.detail == {"current_version": 2}
    remove_label(
        skill=hub_skill, actor=hub_actor, name="production", expected_version=2
    )
    assert not hub_skill.labels.exists()
    removed = label_history(skill=hub_skill).first()
    assert removed is not None
    assert (removed.from_version, removed.to_version) == (2, None)


def test_missing_label_cas(hub_skill, publish_skill, hub_actor):
    publish_skill(hub_skill)
    with pytest.raises(SkillsHubError) as exc:
        set_label(
            skill=hub_skill,
            actor=hub_actor,
            name="production",
            version_number=1,
            expected_version=1,
        )
    assert exc.value.code == "label_conflict" and exc.value.detail == {
        "current_version": None
    }
    with pytest.raises(SkillsHubError) as exc:
        remove_label(
            skill=hub_skill, actor=hub_actor, name="production", expected_version=None
        )
    assert exc.value.code == "label_not_found"
    set_label(skill=hub_skill, actor=hub_actor, name="production", version_number=1)
    assert hub_skill.labels.count() == 1


@pytest.mark.parametrize(
    "name", ["latest", "Production", "bad_label", "", "a" * 41, "-first"]
)
def test_invalid_label(hub_skill, publish_skill, hub_actor, name):
    publish_skill(hub_skill)
    with pytest.raises(SkillsHubError) as exc:
        set_label(skill=hub_skill, actor=hub_actor, name=name, version_number=1)
    assert exc.value.code == "invalid_label"
    assert not hub_skill.labels.exists()


def test_label_limit_allows_updates_at_capacity(
    hub_skill, publish_skill, hub_actor, make_skill_files
):
    publish_skill(hub_skill)
    publish_skill(hub_skill, files=make_skill_files(body="Updated"))
    for index in range(20):
        set_label(
            skill=hub_skill, actor=hub_actor, name=f"label-{index}", version_number=1
        )
    with pytest.raises(SkillsHubError) as exc:
        set_label(skill=hub_skill, actor=hub_actor, name="overflow", version_number=1)
    assert exc.value.code == "invalid_label"
    updated = set_label(
        skill=hub_skill, actor=hub_actor, name="label-0", version_number=2
    )
    assert updated.version.number == 2 and hub_skill.labels.count() == 20


def test_history_failure_rolls_back_pointer(
    hub_skill, publish_skill, hub_actor, make_skill_files
):
    publish_skill(hub_skill, labels=["production"])
    publish_skill(hub_skill, files=make_skill_files(body="Updated"))
    with patch.object(
        HubSkillLabelEvent.objects,
        "create",
        side_effect=RuntimeError("event unavailable"),
    ):
        with pytest.raises(RuntimeError, match="event unavailable"):
            set_label(
                skill=hub_skill, actor=hub_actor, name="production", version_number=2
            )
        with pytest.raises(RuntimeError, match="event unavailable"):
            remove_label(skill=hub_skill, actor=hub_actor, name="production")
    assert hub_skill.labels.get(name="production").version.number == 1
    assert hub_skill.label_events.count() == 1


def test_label_target_must_exist_on_same_skill(hub_skill, publish_skill, hub_actor):
    publish_skill(hub_skill)
    with pytest.raises(SkillsHubError) as exc:
        set_label(skill=hub_skill, actor=hub_actor, name="production", version_number=2)
    assert exc.value.code == "version_not_found"
    assert not hub_skill.labels.exists()


def _pointers(skill):
    return {
        row.name: row.version.number for row in skill.labels.select_related("version")
    }


def _revision(skill):
    skill.refresh_from_db()
    return skill.release_revision


def test_replace_adds_moves_and_removes_in_one_call(
    hub_skill, publish_skill, hub_actor, make_skill_files
):
    publish_skill(hub_skill, labels=["staging"])
    publish_skill(
        hub_skill, files=make_skill_files(body="Next procedure"), labels=["canary"]
    )
    before = _revision(hub_skill)
    result = replace_version_labels(
        skill=hub_skill,
        actor=hub_actor,
        version_number=2,
        labels=["staging", "qa"],
        expected_release_revision=before,
        note="Tidy up",
    )
    assert result["version"]["number"] == 2
    assert result["labels"] == ["qa", "staging"]
    assert result["added"] == ["qa"]
    assert result["moved"] == [{"label": "staging", "from_version": 1}]
    assert result["removed"] == ["canary"]
    assert result["unchanged"] == []
    assert result["changed"] is True
    assert result["release_revision"] == before + 3 == _revision(hub_skill)
    assert _pointers(hub_skill) == {"staging": 2, "qa": 2}
    events = hub_skill.label_events.filter(release_revision__gt=before).order_by(
        "release_revision"
    )
    assert [
        (event.label, event.from_version, event.to_version, event.release_revision)
        for event in events
    ] == [
        ("canary", 2, None, before + 1),
        ("qa", None, 2, before + 2),
        ("staging", 1, 2, before + 3),
    ]
    assert {event.note for event in events} == {"Tidy up"}
    assert {event.actor_id for event in events} == {hub_actor.user.pk}


def test_replace_is_all_or_nothing(
    hub_skill, publish_skill, hub_actor, make_skill_files
):
    publish_skill(hub_skill, labels=[f"label-{index:02}" for index in range(19)])
    publish_skill(
        hub_skill, files=make_skill_files(body="Next procedure"), labels=["canary"]
    )
    before = _revision(hub_skill)
    events = hub_skill.label_events.count()
    assert hub_skill.labels.count() == 20
    # Removing canary frees one slot and the first add takes it; the second add
    # hits the 20-label limit, so the removal and the first add must roll back.
    with pytest.raises(SkillsHubError) as exc:
        replace_version_labels(
            skill=hub_skill,
            actor=hub_actor,
            version_number=2,
            labels=["new-a", "new-b"],
            expected_release_revision=before,
        )
    assert exc.value.code == "invalid_label" and exc.value.status == 400
    assert _pointers(hub_skill)["canary"] == 2
    assert not hub_skill.labels.filter(name__startswith="new-").exists()
    assert hub_skill.labels.count() == 20
    assert hub_skill.label_events.count() == events
    assert _revision(hub_skill) == before


def test_replace_noop_writes_nothing(hub_skill, publish_skill, hub_actor):
    publish_skill(hub_skill, labels=["staging"])
    before = _revision(hub_skill)
    events = hub_skill.label_events.count()
    result = replace_version_labels(
        skill=hub_skill,
        actor=hub_actor,
        version_number=1,
        labels=["staging"],
        expected_release_revision=before,
    )
    assert result["changed"] is False
    assert result["unchanged"] == ["staging"]
    assert result["added"] == result["moved"] == result["removed"] == []
    assert result["release_revision"] == before
    assert hub_skill.label_events.count() == events
    assert _revision(hub_skill) == before


def test_replace_requires_revision_on_every_call(
    hub_skill, publish_skill, hub_actor, make_skill_files
):
    publish_skill(hub_skill, labels=["staging"])
    publish_skill(hub_skill, files=make_skill_files(body="Next procedure"))
    revision = _revision(hub_skill)
    events = hub_skill.label_events.count()
    kwargs = {"skill": hub_skill, "actor": hub_actor, "version_number": 2}
    # Even without a protected label, a missing revision is refused.
    with pytest.raises(SkillsHubError) as exc:
        replace_version_labels(labels=["qa"], **kwargs)
    assert exc.value.code == "release_precondition_required"
    assert exc.value.status == 428
    for invalid in (-1, "1", True):
        with pytest.raises(SkillsHubError) as exc:
            replace_version_labels(
                labels=["qa"], expected_release_revision=invalid, **kwargs
            )
        assert exc.value.code == "invalid_selector" and exc.value.status == 400
    with pytest.raises(SkillsHubError) as exc:
        replace_version_labels(
            labels=["qa"], expected_release_revision=revision + 1, **kwargs
        )
    assert exc.value.code == "release_conflict" and exc.value.status == 409
    assert exc.value.detail == {"release_revision": revision}
    assert _pointers(hub_skill) == {"staging": 1}
    assert hub_skill.label_events.count() == events
    # ABA: the pointers look the same again, but the revision has moved on.
    set_label(skill=hub_skill, actor=hub_actor, name="staging", version_number=2)
    set_label(skill=hub_skill, actor=hub_actor, name="staging", version_number=1)
    assert _pointers(hub_skill) == {"staging": 1}
    with pytest.raises(SkillsHubError) as exc:
        replace_version_labels(
            labels=["qa"], expected_release_revision=revision, **kwargs
        )
    assert exc.value.code == "release_conflict"
    assert exc.value.detail == {"release_revision": revision + 2}
    assert not hub_skill.labels.filter(name="qa").exists()
    result = replace_version_labels(
        labels=["qa"], expected_release_revision=revision + 2, **kwargs
    )
    assert result["added"] == ["qa"] and result["release_revision"] == revision + 3


@pytest.mark.django_db(transaction=True)
def test_replace_races_on_one_revision_and_exactly_one_wins(
    hub_skill, publish_skill, hub_actor, make_skill_files
):
    publish_skill(hub_skill)
    publish_skill(hub_skill, files=make_skill_files(body="Next procedure"))
    revision = _revision(hub_skill)
    start = Barrier(2)

    def attempt(label):
        try:
            start.wait(10)
            replace_version_labels(
                skill=hub_skill,
                actor=hub_actor,
                version_number=2,
                labels=[label],
                expected_release_revision=revision,
            )
            return "applied"
        except SkillsHubError as error:
            return error.code
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(attempt, "qa-a"), pool.submit(attempt, "qa-b")]
        outcomes = sorted(future.result(timeout=30) for future in futures)
    # The second writer waits on the skill lock, then sees the advanced revision.
    assert outcomes == ["applied", "release_conflict"]
    assert hub_skill.labels.count() == 1
    assert hub_skill.label_events.filter(release_revision__gt=revision).count() == 1
    assert _revision(hub_skill) == revision + 1


def test_replace_refuses_protected_changes(
    hub_skill, publish_skill, hub_actor, make_skill_files
):
    publish_skill(hub_skill, labels=["production"])
    publish_skill(hub_skill, files=make_skill_files(body="Next procedure"))
    hub_skill.protected_label_names = ["audited", "production"]
    hub_skill.save(update_fields=["protected_label_names"])
    revision = _revision(hub_skill)
    events = hub_skill.label_events.count()
    for version_number, labels, refused in (
        # A protected label on another version would be moved.
        (2, ["production"], ["production"]),
        # Omitting a protected label on this version would remove it.
        (1, [], ["production"]),
        (1, ["staging"], ["production"]),
        # A custom protected label that nobody holds would be added.
        (2, ["audited", "qa"], ["audited"]),
        (2, ["audited", "production"], ["audited", "production"]),
    ):
        with pytest.raises(SkillsHubError) as exc:
            replace_version_labels(
                skill=hub_skill,
                actor=hub_actor,
                version_number=version_number,
                labels=labels,
                expected_release_revision=revision,
            )
        assert exc.value.code == "protected_labels_not_settable"
        assert exc.value.status == 403
        assert exc.value.detail == {
            "protected_labels": refused,
            "release_revision": revision,
        }
        assert _pointers(hub_skill) == {"production": 1}
        assert hub_skill.label_events.count() == events
        assert _revision(hub_skill) == revision
    # Restating the protected label that is already here changes nothing.
    result = replace_version_labels(
        skill=hub_skill,
        actor=hub_actor,
        version_number=1,
        labels=["production", "staging"],
        expected_release_revision=revision,
    )
    assert result["unchanged"] == ["production"]
    assert result["added"] == ["staging"] and result["removed"] == []
    assert _pointers(hub_skill) == {"production": 1, "staging": 1}
    assert result["release_revision"] == revision + 1


@pytest.mark.parametrize(
    "labels",
    [
        ["latest"],
        ["Production"],
        ["bad_label"],
        [""],
        ["a" * 41],
        ["staging", "staging"],
        [f"label-{index:02}" for index in range(21)],
        "staging",
        None,
        [1],
        [["staging"]],
    ],
    ids=[
        "reserved",
        "uppercase",
        "underscore",
        "empty-name",
        "too-long",
        "duplicate",
        "twenty-one",
        "string",
        "none",
        "integer",
        "nested-list",
    ],
)
def test_replace_validation(hub_skill, publish_skill, hub_actor, labels):
    publish_skill(hub_skill, labels=["staging"])
    revision = _revision(hub_skill)
    with pytest.raises(SkillsHubError) as exc:
        replace_version_labels(
            skill=hub_skill,
            actor=hub_actor,
            version_number=1,
            labels=labels,
            expected_release_revision=revision,
        )
    assert exc.value.code == "invalid_label" and exc.value.status == 400
    assert _pointers(hub_skill) == {"staging": 1}
    assert _revision(hub_skill) == revision


def test_replace_with_an_empty_list_removes_unprotected_labels(
    hub_skill, publish_skill, hub_actor
):
    publish_skill(hub_skill, labels=["staging", "qa"])
    result = replace_version_labels(
        skill=hub_skill,
        actor=hub_actor,
        version_number=1,
        labels=[],
        expected_release_revision=_revision(hub_skill),
    )
    assert result["labels"] == [] and result["removed"] == ["qa", "staging"]
    assert result["changed"] is True
    assert not hub_skill.labels.exists()
    assert [
        (event.label, event.from_version, event.to_version)
        for event in hub_skill.label_events.filter(to_version=None).order_by(
            "release_revision"
        )
    ] == [("qa", 1, None), ("staging", 1, None)]


def test_replace_rejects_an_oversized_note(hub_skill, publish_skill, hub_actor):
    publish_skill(hub_skill, labels=["staging"])
    revision = _revision(hub_skill)
    with pytest.raises(SkillsHubError) as exc:
        replace_version_labels(
            skill=hub_skill,
            actor=hub_actor,
            version_number=1,
            labels=[],
            expected_release_revision=revision,
            note="n" * 501,
        )
    assert exc.value.code == "payload_too_large" and exc.value.status == 413
    assert _pointers(hub_skill) == {"staging": 1}


def test_replace_digest_and_missing_version(hub_skill, publish_skill, hub_actor):
    publish_skill(hub_skill)
    revision = _revision(hub_skill)
    digest = hub_skill.versions.get(number=1).digest
    kwargs = {
        "skill": hub_skill,
        "actor": hub_actor,
        "expected_release_revision": revision,
    }
    with pytest.raises(SkillsHubError) as exc:
        replace_version_labels(
            version_number=1,
            labels=["staging"],
            expected_digest="sha256:" + "0" * 64,
            **kwargs,
        )
    assert exc.value.code == "candidate_changed" and exc.value.status == 409
    with pytest.raises(SkillsHubError) as exc:
        replace_version_labels(version_number=9, labels=["staging"], **kwargs)
    assert exc.value.code == "version_not_found" and exc.value.status == 404
    assert not hub_skill.labels.exists()
    assert _revision(hub_skill) == revision
    result = replace_version_labels(
        version_number=1, labels=["staging"], expected_digest=digest, **kwargs
    )
    assert result["added"] == ["staging"]
    assert result["version"]["digest"] == digest
