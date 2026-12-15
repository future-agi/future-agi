"""Publication binds reviewed drafts and imported snapshots to their provenance."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import close_old_connections, connection, transaction
from django.test.utils import CaptureQueriesContext

from model_hub.models.skills_hub import (
    HubSkill,
    HubSkillBlob,
    HubSkillLabelEvent,
    HubSkillVersion,
)
from model_hub.selectors.skills_hub import scoped_skill
from model_hub.services.skills_hub import drafts, versions
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.versions import (
    preview_publish_by_name,
    publish_by_name,
)

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


@pytest.mark.parametrize("force", [False, True])
def test_publish_revision_mismatch_retains_draft_and_labels(
    hub_skill, user, make_skill_files, force
):
    saved = drafts.save_draft(
        skill=hub_skill,
        user=user,
        files=make_skill_files(body="Changed in another tab"),
        note="Not reviewed",
        base_version=None,
        revision=1,
    )
    with pytest.raises(SkillsHubError) as error:
        drafts.publish_draft(
            skill=hub_skill,
            user=user,
            revision=1,
            labels=["production"],
            acknowledge_warnings=True,
            force=force,
        )
    assert error.value.code == "draft_conflict" and error.value.status == 409
    assert error.value.detail == {
        "revision": saved.revision,
        "updated_at": saved.updated_at.isoformat(),
    }
    assert drafts.get_draft(skill=hub_skill, user=user).files == saved.files
    assert not hub_skill.versions.exists()
    assert not hub_skill.labels.exists()
    assert not hub_skill.label_events.exists()


@pytest.mark.parametrize("revision", [None, 1])
def test_publish_revision_match_and_omission(hub_skill, user, revision):
    result = drafts.publish_draft(
        skill=hub_skill,
        user=user,
        revision=revision,
        labels=[],
        acknowledge_warnings=True,
    )
    assert result.version.number == 1
    assert not hub_skill.drafts.exists()


@pytest.mark.django_db(transaction=True)
def test_publish_checks_revision_after_waiting_for_concurrent_save(
    hub_skill, user, make_skill_files
):
    """A publisher waiting on the row lock must see the save that commits first."""
    waiting = Event()

    def lock_for_publish(skill, **kwargs):
        waiting.set()
        return scoped_skill(skill, **kwargs)

    def publish():
        close_old_connections()
        try:
            with pytest.raises(SkillsHubError) as error:
                drafts.publish_draft(
                    skill=hub_skill,
                    user=user,
                    revision=1,
                    labels=["production"],
                    acknowledge_warnings=True,
                )
            return error.value.code, error.value.detail["revision"]
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            scoped_skill(hub_skill, lock=True)
            with patch.object(drafts, "scoped_skill", side_effect=lock_for_publish):
                pending = pool.submit(publish)
                assert waiting.wait(timeout=10)
            saved = drafts.save_draft(
                skill=hub_skill,
                user=user,
                files=make_skill_files(body="Concurrent save"),
                note="",
                base_version=None,
                revision=1,
            )
        assert pending.result(timeout=10) == ("draft_conflict", 2)
    assert drafts.get_draft(skill=hub_skill, user=user).files == saved.files
    assert not hub_skill.versions.exists() and not hub_skill.labels.exists()


def test_import_source_on_creation_update_and_unchanged_push(
    organization, workspace, hub_actor, make_skill_files
):
    args = {
        "organization": organization,
        "workspace": workspace,
        "actor": hub_actor,
        "files": make_skill_files(),
        "note": "",
        "labels": [],
        "tags": [],
        "acknowledge_warnings": True,
    }
    original = {"type": "import", "filename": "first.zip", "root": "support"}
    first = publish_by_name(**args, source=original)
    skill = first.version.skill
    assert skill.source == original and first.version.source == original
    next_source = {"type": "import", "filename": "second.zip", "root": "desk"}
    unchanged = publish_by_name(**args, source=next_source)
    assert unchanged.unchanged and unchanged.version.pk == first.version.pk
    assert unchanged.version.source == original
    args["files"] = make_skill_files(body="Updated imported instructions")
    second = publish_by_name(**args, source=next_source)
    assert second.version.number == 2 and second.version.source == next_source
    skill.refresh_from_db()
    assert skill.source == original  # identity origin is immutable provenance
    args["files"] = make_skill_files(body="An API update")
    third = publish_by_name(**args)
    assert third.version.source == {"type": "api"}
    skill.refresh_from_db()
    assert skill.source == original


def test_default_push_source_is_api(
    organization, workspace, hub_actor, make_skill_files
):
    result = publish_by_name(
        organization=organization,
        workspace=workspace,
        actor=hub_actor,
        files=make_skill_files(),
        note="",
        labels=[],
        tags=[],
        acknowledge_warnings=True,
    )
    assert result.version.source == result.version.skill.source == {"type": "api"}


def push_args(organization, workspace, actor, files, **extra):
    return {
        "organization": organization,
        "workspace": workspace,
        "actor": actor,
        "files": files,
        "note": "",
        "labels": [],
        "acknowledge_warnings": True,
        **extra,
    }


def row_counts(workspace):
    return (
        HubSkill.no_workspace_objects.filter(workspace=workspace).count(),
        HubSkillVersion.objects.filter(skill__workspace=workspace).count(),
        HubSkillBlob.objects.filter(organization_id=workspace.organization_id).count(),
        HubSkillLabelEvent.objects.filter(skill__workspace=workspace).count(),
    )


@pytest.mark.django_db(transaction=True)
def test_concurrent_head_checked_pushes_have_exactly_one_winner(
    organization, workspace, hub_actor, make_skill_files
):
    first = publish_by_name(
        **push_args(organization, workspace, hub_actor, make_skill_files())
    )
    start = Barrier(2)

    def worker(index):
        close_old_connections()
        try:
            start.wait(timeout=10)
            return str(
                publish_by_name(
                    **push_args(
                        organization,
                        workspace,
                        hub_actor,
                        make_skill_files(body=f"Writer {index}"),
                        expected_head_version=1,
                        expected_head_digest=first.version.digest,
                    )
                ).version.number
            )
        except SkillsHubError as error:
            return error.code
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(worker, range(2)))
    assert sorted(outcomes) == ["2", "stale_base"]
    assert first.version.skill.versions.count() == 2


@pytest.mark.django_db(transaction=True)
def test_concurrent_first_pushes_with_null_head_create_one_identity(
    organization, workspace, hub_actor, make_skill_files
):
    start = Barrier(2)

    def worker(index):
        close_old_connections()
        try:
            start.wait(timeout=10)
            return str(
                publish_by_name(
                    **push_args(
                        organization,
                        workspace,
                        hub_actor,
                        make_skill_files("race-desk", body=f"Writer {index}"),
                        expected_head_version=None,
                    )
                ).version.number
            )
        except SkillsHubError as error:
            return error.code
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(worker, range(2)))
    assert sorted(outcomes) == ["1", "stale_base"]
    skill = HubSkill.no_workspace_objects.get(workspace=workspace, name="race-desk")
    assert skill.versions.count() == 1


@pytest.mark.django_db(transaction=True)
def test_head_check_runs_after_waiting_for_the_row_lock(
    organization, workspace, hub_actor, make_skill_files
):
    """A writer queued on the row lock compares against the head committed first."""
    first = publish_by_name(
        **push_args(organization, workspace, hub_actor, make_skill_files())
    )
    skill = first.version.skill
    waiting = Event()

    def lock_for_push(target, **kwargs):
        waiting.set()
        return scoped_skill(target, **kwargs)

    def push():
        close_old_connections()
        try:
            with pytest.raises(SkillsHubError) as error:
                publish_by_name(
                    **push_args(
                        organization,
                        workspace,
                        hub_actor,
                        make_skill_files(body="Queued writer"),
                        expected_head_version=1,
                        expected_head_digest=first.version.digest,
                    )
                )
            return error.value.code, error.value.detail["latest_version"]
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            scoped_skill(skill, lock=True)
            with patch.object(versions, "scoped_skill", side_effect=lock_for_push):
                pending = pool.submit(push)
                assert waiting.wait(timeout=10)
            publish_by_name(
                **push_args(
                    organization,
                    workspace,
                    hub_actor,
                    make_skill_files(body="Committed first"),
                )
            )
        assert pending.result(timeout=10) == ("stale_base", 2)
    assert skill.versions.count() == 2


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("replaced", [False, True], ids=["archived", "replaced"])
def test_guarded_push_racing_an_archive_compares_the_current_owner(
    organization, workspace, hub_actor, make_skill_files, replaced
):
    """An archive that commits between name lookup and lock is not a 404.

    The guarded push reads the name again once the old row is gone. It then
    compares against the replacement's head, or against no head when the name
    is free, and writes nothing in either case.
    """
    first = publish_by_name(
        **push_args(organization, workspace, hub_actor, make_skill_files())
    )
    original = versions.scoped_skill
    started = Event()
    replacement = []

    def archive_then_maybe_replace():
        close_old_connections()
        try:
            versions.archive_skill(skill=first.version.skill, actor=hub_actor)
            if replaced:
                replacement.append(
                    publish_by_name(
                        **push_args(
                            organization,
                            workspace,
                            hub_actor,
                            make_skill_files(body="Unrelated replacement."),
                        )
                    )
                )
        finally:
            close_old_connections()

    def archive_before_the_lock(*args, **kwargs):
        # The competitor's own calls to the hooked helper pass straight through.
        if not started.is_set():
            started.set()
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(archive_then_maybe_replace).result(timeout=10)
        return original(*args, **kwargs)

    with patch.object(versions, "scoped_skill", side_effect=archive_before_the_lock):
        with pytest.raises(SkillsHubError) as error:
            publish_by_name(
                **push_args(
                    organization,
                    workspace,
                    hub_actor,
                    make_skill_files(body="Edited from the archived skill."),
                    expected_head_version=1,
                    expected_head_digest=first.version.digest,
                )
            )
    assert started.is_set(), "the competing archive did not run"
    assert error.value.code == "stale_base" and error.value.status == 409
    detail = error.value.detail
    if replaced:
        assert detail["latest_version"] == 1
        assert detail["latest_digest"] == replacement[0].version.digest
    else:
        assert detail["latest_version"] is None and detail["latest_digest"] is None
    live = HubSkill.no_workspace_objects.filter(workspace=workspace, name="help-desk")
    assert live.count() == (1 if replaced else 0)
    assert HubSkillVersion.objects.filter(skill__workspace=workspace).count() == (
        2 if replaced else 1
    )


def _domain_writes(queries) -> list[str]:
    # SELECT ... FOR UPDATE also contains UPDATE, so match the statement start.
    return [
        query["sql"]
        for query in queries.captured_queries
        if query["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
    ]


@pytest.mark.parametrize("existing", [True, False], ids=["existing", "absent"])
def test_stale_guarded_push_issues_no_insert_or_update(
    organization, workspace, hub_actor, make_skill_files, existing
):
    """A stale guarded push is refused before any write, not only rolled back."""
    expected_digest = "sha256:" + "0" * 64
    if existing:
        first = publish_by_name(
            **push_args(
                organization, workspace, hub_actor, make_skill_files(), tags=["help"]
            )
        )
        expected_digest = first.version.digest
        publish_by_name(
            **push_args(
                organization,
                workspace,
                hub_actor,
                make_skill_files(body="A second instruction."),
            )
        )
    name = "help-desk" if existing else "fresh-desk"
    before = row_counts(workspace)
    with CaptureQueriesContext(connection) as queries:
        with pytest.raises(SkillsHubError) as error:
            publish_by_name(
                **push_args(
                    organization,
                    workspace,
                    hub_actor,
                    make_skill_files(name, body="A stale edit."),
                    # Changed tags and a label would each be a write if reached.
                    tags=["billing"],
                    labels=["staging"],
                    expected_head_version=1,
                    expected_head_digest=expected_digest,
                )
            )
    assert error.value.code == "stale_base" and error.value.status == 409
    assert error.value.detail["latest_version"] == (2 if existing else None)
    assert _domain_writes(queries) == []
    assert row_counts(workspace) == before
    if existing:
        skill = HubSkill.no_workspace_objects.get(workspace=workspace, name=name)
        assert skill.tags == ["help"]


def test_preview_writes_nothing_and_mirrors_the_head_check(
    organization, workspace, hub_actor, make_skill_files
):
    first = publish_by_name(
        **push_args(
            organization, workspace, hub_actor, make_skill_files(), tags=["help"]
        )
    )
    skill = first.version.skill
    before = row_counts(workspace)
    changed = make_skill_files(body="Next instructions")
    preview = preview_publish_by_name(
        **push_args(
            organization,
            workspace,
            hub_actor,
            changed,
            tags=["billing"],
            labels=["staging"],
            expected_head_version=1,
            expected_head_digest=first.version.digest,
        )
    )
    assert preview["action"] == "publish" and preview["next_version"] == 2
    assert preview["skill_id"] == skill.pk and preview["tags"] == ["billing"]
    assert row_counts(workspace) == before
    skill.refresh_from_db()
    assert skill.tags == ["help"] and skill.latest_version_number == 1
    assert not skill.labels.exists()
    stale = push_args(
        organization, workspace, hub_actor, changed, expected_head_version=2
    )
    with pytest.raises(SkillsHubError) as previewed:
        preview_publish_by_name(**stale)
    with pytest.raises(SkillsHubError) as pushed:
        publish_by_name(**stale)
    assert previewed.value.code == pushed.value.code == "stale_base"
    assert previewed.value.status == pushed.value.status == 409
    assert previewed.value.detail == pushed.value.detail
    assert previewed.value.detail["latest_version"] == 1
    assert row_counts(workspace) == before


def test_preview_of_new_name_reports_create_and_writes_nothing(
    organization, workspace, hub_actor, make_skill_files
):
    before = row_counts(workspace)
    files = make_skill_files("fresh-desk")
    preview = preview_publish_by_name(
        **push_args(
            organization, workspace, hub_actor, files, expected_head_version=None
        )
    )
    assert preview["action"] == "create" and preview["skill_id"] is None
    assert preview["next_version"] == 1 and preview["head_version"] is None
    assert row_counts(workspace) == before
    with_evidence = push_args(
        organization, workspace, hub_actor, files, evidence_run_id=uuid4()
    )
    with pytest.raises(SkillsHubError) as previewed:
        preview_publish_by_name(**with_evidence)
    with pytest.raises(SkillsHubError) as pushed:
        publish_by_name(**with_evidence)
    # A new identity has no test runs, exactly as a real push finds.
    assert previewed.value.code == pushed.value.code == "evidence_mismatch"
    assert row_counts(workspace) == before


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "hook", ["skills_for_request_scope", "_validate_identity"], ids=["before", "after"]
)
def test_dry_run_racing_a_first_publish_never_reports_name_taken(
    organization, workspace, hub_actor, make_skill_files, hook
):
    """A concurrent first publish of an ordinary skill is never a name collision.

    The competitor commits either before the dry run's name lookup, which then
    sees an ordinary head, or after it, while the dry run validates the new
    identity; that answer is a point-in-time create.
    """
    original = getattr(versions, hook)
    started = Event()
    winner = []

    def publish_first():
        close_old_connections()
        try:
            return publish_by_name(
                **push_args(
                    organization,
                    workspace,
                    hub_actor,
                    make_skill_files("race-desk", body="Committed first"),
                )
            )
        finally:
            close_old_connections()

    def commit_competitor_then_continue(*args, **kwargs):
        # The competitor's own call to the hooked helper passes straight through.
        if not started.is_set():
            started.set()
            with ThreadPoolExecutor(max_workers=1) as pool:
                winner.append(pool.submit(publish_first).result(timeout=10))
        return original(*args, **kwargs)

    args = push_args(
        organization,
        workspace,
        hub_actor,
        make_skill_files("race-desk", body="Dry run"),
        expected_head_version=None,
    )
    outcome: dict | SkillsHubError
    with patch.object(versions, hook, side_effect=commit_competitor_then_continue):
        try:
            outcome = preview_publish_by_name(**args)
        except SkillsHubError as error:
            outcome = error
    assert winner, "the competing first publish did not run"
    if hook == "skills_for_request_scope":
        # Committed before the lookup: an ordinary head, reported as stale.
        assert isinstance(outcome, SkillsHubError)
        assert outcome.code == "stale_base"
        assert outcome.detail["latest_version"] == 1
        assert outcome.detail["latest_digest"] == winner[0].version.digest
    else:
        # Committed after the lookup: the dry run's answer is the create it saw.
        assert not isinstance(outcome, SkillsHubError), outcome
        assert outcome["action"] == "create" and outcome["skill_id"] is None
    skill = HubSkill.no_workspace_objects.get(workspace=workspace, name="race-desk")
    assert skill.versions.count() == 1


def test_preview_reports_a_name_held_by_another_kind_like_the_push(
    organization, workspace, hub_actor, make_skill_files
):
    HubSkill.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        name="context-desk",
        description="Use when an agent needs shared context.",
        kind=HubSkill.Kind.AGENT_CONTEXT,
    )
    args = push_args(
        organization, workspace, hub_actor, make_skill_files("context-desk")
    )
    with pytest.raises(SkillsHubError) as previewed:
        preview_publish_by_name(**args)
    with pytest.raises(SkillsHubError) as pushed:
        publish_by_name(**args)
    assert previewed.value.code == pushed.value.code == "name_taken"
    assert previewed.value.status == pushed.value.status == 409
