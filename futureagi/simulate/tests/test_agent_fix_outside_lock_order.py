"""Tests keeping outside-attempt archive and patch work outside the DB lock."""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from simulate.pydantic_schemas.agent_fix import OutsideCandidate
from simulate.services import agent_fix_outside
from simulate.services.agent_fix_engine import ChangedFile, pack_tree
from simulate.services.hosted_harness import HostedHarnessError


@pytest.mark.unit
def test_submit_outside_attempt_computes_patch_and_checks_prior_archives_before_lock():
    events: list[str] = []
    base = {"agent.py": b"PROMPT = ''\n"}
    fixed = {"agent.py": b"PROMPT = 'fixed'\n"}
    prior = SimpleNamespace(
        id=uuid.uuid4(),
        request={"outside_candidate": {"number": 1}},
        base_agent_version_id=uuid.uuid4(),
        suite_version_id=uuid.uuid4(),
    )
    other_tree = {"agent.py": b"PROMPT = 'other'\n"}
    source_run = SimpleNamespace(
        id=uuid.uuid4(),
        environment=SimpleNamespace(organization_id=uuid.uuid4()),
    )
    fake_request = SimpleNamespace(
        locked_paths=[],
        allowed_models=[],
        outside_candidate=OutsideCandidate(number=2, summary="fix"),
        model_dump=lambda mode="json": {"outside_candidate": {"number": 2}},
    )
    fake_fix_run = SimpleNamespace(id=uuid.uuid4())

    def _record_lock(*_args, **_kwargs):
        events.append("lock")
        qs = MagicMock()
        qs.get.return_value = source_run
        return qs

    def _record_patch(b, f, locked):
        events.append("candidate_patch")
        return b"diff --git a/agent.py b/agent.py\n"

    def _record_patch_files(patch):
        events.append("patch_files")
        return [ChangedFile("agent.py", 1, 1)]

    def _record_submitted_archive(attempt):
        events.append("submitted_archive")
        return pack_tree(other_tree)

    class _FakeAtomic:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    with (
        patch.object(agent_fix_outside, "launch_blocker", return_value=None),
        patch.object(agent_fix_outside, "used_attempts_count", return_value=1),
        patch.object(agent_fix_outside, "used_attempts", return_value=[prior]),
        patch.object(agent_fix_outside, "attempts_used", return_value=None),
        patch.object(agent_fix_outside, "base_commit", return_value=""),
        patch.object(
            agent_fix_outside, "run_source_archive", return_value=pack_tree(base)
        ),
        patch.object(
            agent_fix_outside,
            "submitted_archive",
            side_effect=_record_submitted_archive,
        ),
        patch.object(agent_fix_outside, "candidate_patch", side_effect=_record_patch),
        patch.object(agent_fix_outside, "patch_files", side_effect=_record_patch_files),
        patch.object(agent_fix_outside, "require_agent_fix_usage"),
        patch.object(agent_fix_outside, "store_outside_trees"),
        patch.object(
            agent_fix_outside.transaction, "atomic", return_value=_FakeAtomic()
        ),
        patch.object(agent_fix_outside.transaction, "on_commit"),
        patch.object(
            agent_fix_outside.HostedHarnessJob.no_workspace_objects,
            "select_for_update",
            side_effect=_record_lock,
        ),
        patch.object(agent_fix_outside, "active_fix_blocker", return_value=None),
        patch.object(agent_fix_outside, "outside_attempts", return_value=[prior]),
        patch.object(
            agent_fix_outside, "outside_attempt_request", return_value=fake_request
        ),
        patch.object(agent_fix_outside, "create_fix_run", return_value=fake_fix_run),
        patch.object(agent_fix_outside, "agent_kind"),
    ):
        result = agent_fix_outside.submit_outside_attempt(
            source_run,
            change=pack_tree(fixed),
            summary="fix",
            sent_base_commit="",
            locked_paths=[],
            budget_credits=None,
            user=SimpleNamespace(),
            reader=None,
        )

    assert result is fake_fix_run
    assert events == ["submitted_archive", "candidate_patch", "patch_files", "lock"]
    assert len(fake_request.outside_candidate.changed_files) == 1
    assert fake_request.outside_candidate.changed_files[0].path == "agent.py"


@pytest.mark.unit
def test_submit_outside_attempt_still_refuses_inherited_locked_paths_under_lock():
    base = {"agent.py": b"PROMPT = ''\n", "locked.py": b"LOCKED = 1\n"}
    fixed = {"agent.py": b"PROMPT = ''\n", "locked.py": b"LOCKED = 2\n"}
    source_run = SimpleNamespace(
        id=uuid.uuid4(),
        environment=SimpleNamespace(organization_id=uuid.uuid4()),
    )
    fake_request = SimpleNamespace(
        locked_paths=["locked.py"],
        allowed_models=[],
        outside_candidate=OutsideCandidate(number=2, summary="fix"),
        model_dump=lambda mode="json": {},
    )

    class _FakeAtomic:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    cleanup = MagicMock()
    with (
        patch.object(agent_fix_outside, "launch_blocker", return_value=None),
        patch.object(agent_fix_outside, "used_attempts_count", return_value=0),
        patch.object(agent_fix_outside, "used_attempts", return_value=[]),
        patch.object(agent_fix_outside, "attempts_used", return_value=None),
        patch.object(agent_fix_outside, "base_commit", return_value=""),
        patch.object(
            agent_fix_outside, "run_source_archive", return_value=pack_tree(base)
        ),
        patch.object(
            agent_fix_outside,
            "candidate_patch",
            return_value=b"diff --git a/locked.py b/locked.py\n",
        ),
        patch.object(
            agent_fix_outside,
            "patch_files",
            return_value=[ChangedFile("locked.py", 1, 1)],
        ),
        patch.object(agent_fix_outside, "require_agent_fix_usage"),
        patch.object(agent_fix_outside, "store_outside_trees"),
        patch.object(agent_fix_outside, "delete_outside_trees", cleanup),
        patch.object(
            agent_fix_outside.transaction, "atomic", return_value=_FakeAtomic()
        ),
        patch.object(agent_fix_outside.transaction, "on_commit"),
        patch.object(
            agent_fix_outside.HostedHarnessJob.no_workspace_objects,
            "select_for_update",
        ),
        patch.object(agent_fix_outside, "active_fix_blocker", return_value=None),
        patch.object(agent_fix_outside, "outside_attempts", return_value=[]),
        patch.object(
            agent_fix_outside, "outside_attempt_request", return_value=fake_request
        ),
    ):
        with pytest.raises(HostedHarnessError) as exc_info:
            agent_fix_outside.submit_outside_attempt(
                source_run,
                change=pack_tree(fixed),
                summary="fix",
                sent_base_commit="",
                locked_paths=[],
                budget_credits=None,
                user=SimpleNamespace(),
                reader=None,
            )

    assert exc_info.value.code == "fix_locked_path_changed"
    cleanup.assert_called_once()
