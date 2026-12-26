"""Behavioral tests for Simulate and Hosted Harness reliability fixes."""

import asyncio
import uuid
from contextlib import ExitStack, contextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.test import override_settings
from minio.error import S3Error

from simulate.services.agent_fix_engine import (
    BASE_SOURCE,
    SUBMITTED_SOURCE,
    ArchiveTree,
    delete_outside_trees,
    fix_object_key,
    pack_tree,
)
from simulate.services.agent_fix_outside import submit_outside_attempt
from simulate.services.harness_versioning.locked_versions import (
    Task,
    _plan_lock,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.run_results_v3_scoring import resolve_eval_scoring_spec
from simulate.views.livekit_api import LiveKitWebhookView, _livekit_webhook_key_pairs


class TestLiveKitWebhookKeyRotation:
    @override_settings(
        LIVEKIT_API_KEY="key-active",
        LIVEKIT_API_SECRET="secret-active",
        LIVEKIT_NEXT_API_KEY="key-next",
        LIVEKIT_NEXT_API_SECRET="secret-next",
    )
    def test_key_pairs_returns_active_and_next(self):
        assert _livekit_webhook_key_pairs() == [
            ("key-active", "secret-active"),
            ("key-next", "secret-next"),
        ]

    @override_settings(
        LIVEKIT_API_KEY="key-active",
        LIVEKIT_API_SECRET="secret-active",
        LIVEKIT_NEXT_API_KEY="key-active",
        LIVEKIT_NEXT_API_SECRET="secret-active",
    )
    def test_key_pairs_deduplicates_identical_active_and_next(self):
        assert _livekit_webhook_key_pairs() == [("key-active", "secret-active")]

    @override_settings(
        LIVEKIT_API_KEY="key-active",
        LIVEKIT_API_SECRET="secret-active",
        LIVEKIT_NEXT_API_KEY="key-next",
        LIVEKIT_NEXT_API_SECRET="",
    )
    def test_key_pairs_ignores_incomplete_next_pair(self):
        assert _livekit_webhook_key_pairs() == [("key-active", "secret-active")]

    @override_settings(
        LIVEKIT_API_KEY="key-active",
        LIVEKIT_API_SECRET="secret-active",
        LIVEKIT_NEXT_API_KEY="key-next",
        LIVEKIT_NEXT_API_SECRET="secret-next",
    )
    def test_webhook_accepts_next_key_pair_when_active_fails(self):
        seen_keys: list[tuple[str, str]] = []

        class _Verifier:
            def __init__(self, *, api_key: str, api_secret: str):
                self.pair = (api_key, api_secret)

        class _Receiver:
            def __init__(self, verifier: _Verifier):
                self.verifier = verifier

            def receive(self, *, body: str, auth_token: str):
                seen_keys.append(self.verifier.pair)
                if self.verifier.pair == ("key-next", "secret-next"):
                    return SimpleNamespace(event="unknown_event", room=None)
                raise ValueError("signature mismatch")

        request = SimpleNamespace(
            META={"HTTP_AUTHORIZATION": "Bearer test-token"},
            body=b'{"event":"unknown_event"}',
        )
        fake_lk = SimpleNamespace(TokenVerifier=_Verifier, WebhookReceiver=_Receiver)

        with (
            patch(
                "tfc.ee_gates.voice_sim_oss_gate_response",
                return_value=None,
            ),
            patch(
                "tfc.utils.lazy_extras.load_extra",
                return_value=fake_lk,
            ),
        ):
            response = asyncio.run(LiveKitWebhookView().post(request))

        assert response.status_code == 200
        assert response.data == {"ok": True}
        assert seen_keys == [
            ("key-active", "secret-active"),
            ("key-next", "secret-next"),
        ]

    @override_settings(
        LIVEKIT_API_KEY="key-active",
        LIVEKIT_API_SECRET="secret-active",
        LIVEKIT_NEXT_API_KEY="key-next",
        LIVEKIT_NEXT_API_SECRET="secret-next",
    )
    def test_webhook_returns_401_when_all_key_pairs_fail(self):
        class _Verifier:
            def __init__(self, *, api_key: str, api_secret: str):
                self.pair = (api_key, api_secret)

        class _Receiver:
            def __init__(self, verifier: _Verifier):
                self.verifier = verifier

            def receive(self, *, body: str, auth_token: str):
                raise ValueError("signature mismatch")

        request = SimpleNamespace(
            META={"HTTP_AUTHORIZATION": "Bearer test-token"},
            body=b'{"event":"unknown_event"}',
        )
        fake_lk = SimpleNamespace(TokenVerifier=_Verifier, WebhookReceiver=_Receiver)

        with (
            patch(
                "tfc.ee_gates.voice_sim_oss_gate_response",
                return_value=None,
            ),
            patch(
                "tfc.utils.lazy_extras.load_extra",
                return_value=fake_lk,
            ),
        ):
            response = asyncio.run(LiveKitWebhookView().post(request))

        assert response.status_code == 401


class TestChoiceScoresOverflowHandling:
    def test_resolve_eval_scoring_spec_skips_overflow_and_non_finite_choice_scores(
        self,
    ):
        template = SimpleNamespace(
            output_type_normalized="categorical",
            choice_scores={
                "huge": 10**400,
                "neg_huge": -(10**400),
                "pos_inf": float("inf"),
                "not_a_number": float("nan"),
                "Pass": 1.0,
                "Partial": 0.5,
            },
            config={"output": "choices"},
            pass_threshold=0.5,
        )
        config = SimpleNamespace(eval_template=template, config={})

        spec = resolve_eval_scoring_spec(config)

        assert spec.choice_scores == {"pass": 1.0, "partial": 0.5}


class TestOutsideAttemptStagedTreeCleanup:
    def test_delete_outside_trees_removes_both_objects_and_handles_missing_and_errors(
        self, settings
    ):
        settings.UPLOAD_BUCKET_NAME = "uploads"
        settings.PRIVATE_STORAGE_BUCKET = "uploads-private"
        settings.PRIVATE_STORAGE_LEGACY_FALLBACK = True
        org_id = uuid.uuid4()
        fix_run_id = uuid.uuid4()
        removed: list[tuple[str, str]] = []

        class _FakeClient:
            def remove_object(self, bucket_name: str, object_name: str):
                removed.append((bucket_name, object_name))
                if object_name.endswith(BASE_SOURCE):
                    raise S3Error(
                        None, "NoSuchKey", "missing", object_name, "req", "host"
                    )
                raise RuntimeError("transient storage failure")

        with patch(
            "simulate.services.agent_fix_engine.get_storage_client",
            return_value=_FakeClient(),
        ):
            delete_outside_trees(org_id, fix_run_id)

        base = fix_object_key(org_id, fix_run_id, BASE_SOURCE)
        submitted = fix_object_key(org_id, fix_run_id, SUBMITTED_SOURCE)
        # A missing object is also removed from the upload bucket, where it may
        # predate the private bucket; a storage error stops that object only.
        assert removed == [
            ("uploads-private", base),
            ("uploads", base),
            ("uploads-private", submitted),
        ]

    def test_submit_outside_attempt_cleans_up_staged_trees_when_refused_in_transaction(
        self,
    ):
        org_id = uuid.uuid4()
        env = SimpleNamespace(organization_id=org_id)
        source_run = SimpleNamespace(id=uuid.uuid4(), environment=env)
        base_files = {"agent.py": b"print('v1')\n"}
        submitted_files = {"agent.py": b"print('v2')\n"}
        base_body = pack_tree(base_files)
        submitted_body = pack_tree(submitted_files)
        refusal = HostedHarnessError(
            "fix_already_running", "Another fix is already running", status_code=409
        )

        mock_store = MagicMock()
        mock_delete = MagicMock()
        mock_qs = MagicMock()
        mock_qs.get.return_value = source_run

        with (
            patch(
                "simulate.services.agent_fix_outside.launch_blocker", return_value=None
            ),
            patch("simulate.services.agent_fix_outside.used_attempts", return_value=[]),
            patch(
                "simulate.services.agent_fix_outside.used_attempts_count",
                return_value=0,
            ),
            patch(
                "simulate.services.agent_fix_outside.attempts_used", return_value=None
            ),
            patch("simulate.services.agent_fix_outside.base_commit", return_value=""),
            patch(
                "simulate.services.agent_fix_outside.run_source_archive",
                return_value=base_body,
            ),
            patch("simulate.services.agent_fix_outside.refuse_unwritable"),
            patch("simulate.services.agent_fix_outside._refuse_unrebuildable"),
            patch("simulate.services.agent_fix_outside.require_agent_fix_usage"),
            patch(
                "simulate.services.agent_fix_outside.store_outside_trees",
                mock_store,
            ),
            patch(
                "simulate.services.agent_fix_outside.delete_outside_trees",
                mock_delete,
            ),
            patch(
                "simulate.services.agent_fix_outside.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch("simulate.services.agent_fix_outside.transaction.on_commit"),
            patch(
                "simulate.services.agent_fix_outside.HostedHarnessJob.no_workspace_objects.select_for_update",
                return_value=mock_qs,
            ),
            patch(
                "simulate.services.agent_fix_outside.active_fix_blocker",
                return_value=refusal,
            ),
            pytest.raises(HostedHarnessError) as exc_info,
        ):
            submit_outside_attempt(
                source_run,
                change=submitted_body,
                summary="try fix",
                sent_base_commit="",
                locked_paths=None,
                budget_credits=None,
                user=None,
                reader=None,
            )

        assert exc_info.value is refusal
        mock_store.assert_called_once()
        stored_org_id, stored_fix_run_id = mock_store.call_args.args[:2]
        assert stored_org_id == org_id
        assert isinstance(mock_store.call_args.kwargs["submitted"], ArchiveTree)
        mock_delete.assert_called_once_with(org_id, stored_fix_run_id)

    def test_submit_outside_attempt_preserves_staged_trees_on_post_commit_hook_failure(
        self,
    ):
        org_id = uuid.uuid4()
        env = SimpleNamespace(organization_id=org_id)
        source_run = SimpleNamespace(id=uuid.uuid4(), environment=env)
        base_files = {"agent.py": b"print('v1')\n"}
        submitted_files = {"agent.py": b"print('v2')\n"}
        base_body = pack_tree(base_files)
        submitted_body = pack_tree(submitted_files)

        callbacks: list[object] = []

        @contextmanager
        def _committing_atomic():
            yield
            for cb in list(callbacks):
                cb()

        def _fake_on_commit(cb):
            callbacks.append(cb)

        def _fake_create_fix_run(*_args, **_kwargs):
            def _post_commit_fail():
                raise RuntimeError("temporal dispatch failed after commit")

            callbacks.append(_post_commit_fail)
            return SimpleNamespace(id=uuid.uuid4())

        mock_store = MagicMock()
        mock_delete = MagicMock()
        mock_qs = MagicMock()
        mock_qs.get.return_value = source_run
        fake_req = SimpleNamespace(
            outside_candidate=SimpleNamespace(changed_files=[]),
            locked_paths=[],
            allowed_models=[],
            model_dump=lambda mode="json": {},
        )

        with ExitStack() as stack:
            for ctx_mgr in (
                patch(
                    "simulate.services.agent_fix_outside.launch_blocker",
                    return_value=None,
                ),
                patch(
                    "simulate.services.agent_fix_outside.outside_attempts",
                    return_value=[],
                ),
                patch(
                    "simulate.services.agent_fix_outside.used_attempts",
                    return_value=[],
                ),
                patch(
                    "simulate.services.agent_fix_outside.used_attempts_count",
                    return_value=0,
                ),
                patch(
                    "simulate.services.agent_fix_outside.attempts_used",
                    return_value=None,
                ),
                patch(
                    "simulate.services.agent_fix_outside.base_commit", return_value=""
                ),
                patch(
                    "simulate.services.agent_fix_outside.run_source_archive",
                    return_value=base_body,
                ),
                patch("simulate.services.agent_fix_outside.refuse_unwritable"),
                patch("simulate.services.agent_fix_outside._refuse_unrebuildable"),
                patch("simulate.services.agent_fix_outside.require_agent_fix_usage"),
                patch(
                    "simulate.services.agent_fix_outside.store_outside_trees",
                    mock_store,
                ),
                patch(
                    "simulate.services.agent_fix_outside.delete_outside_trees",
                    mock_delete,
                ),
                patch(
                    "simulate.services.agent_fix_outside.transaction.atomic",
                    side_effect=_committing_atomic,
                ),
                patch(
                    "simulate.services.agent_fix_outside.transaction.on_commit",
                    side_effect=_fake_on_commit,
                ),
                patch(
                    "simulate.services.agent_fix_outside.HostedHarnessJob",
                    SimpleNamespace(
                        no_workspace_objects=SimpleNamespace(
                            select_for_update=lambda: mock_qs
                        )
                    ),
                ),
                patch(
                    "simulate.services.agent_fix_outside.active_fix_blocker",
                    return_value=None,
                ),
                patch(
                    "simulate.services.agent_fix_outside._refuse_checked_already",
                ),
                patch(
                    "simulate.services.agent_fix_outside.outside_attempt_request",
                    return_value=fake_req,
                ),
                patch(
                    "simulate.services.agent_fix_outside.candidate_patch",
                    return_value="",
                ),
                patch(
                    "simulate.services.agent_fix_outside.patch_files",
                    return_value=[],
                ),
                patch(
                    "simulate.services.agent_fix_outside.agent_kind",
                    return_value=SimpleNamespace(
                        base_version_id=lambda _r: uuid.uuid4()
                    ),
                ),
                patch(
                    "simulate.services.agent_fix_outside.create_fix_run",
                    side_effect=_fake_create_fix_run,
                ),
            ):
                stack.enter_context(ctx_mgr)
            with pytest.raises(
                RuntimeError, match="temporal dispatch failed after commit"
            ):
                submit_outside_attempt(
                    source_run,
                    change=submitted_body,
                    summary="try fix",
                    sent_base_commit="",
                    locked_paths=[],
                    budget_credits=None,
                    user=SimpleNamespace(id=uuid.uuid4()),
                    reader=None,
                )

        mock_store.assert_called_once()
        mock_delete.assert_not_called()


class TestLockedVersionUnscorableBindingRefusal:
    def test_plan_lock_names_agent_binding_when_all_copy_scenarios_are_unscorable(self):
        job = SimpleNamespace(id=uuid.uuid4())
        pair = SimpleNamespace(
            suite=SimpleNamespace(id=uuid.uuid4()),
            environment=SimpleNamespace(id=uuid.uuid4()),
        )
        unscorable_task = Task(uuid.uuid4(), "s1", "support")

        def fake_scorable_tasks(suite_id, *, environment_version_id, blocked=()):
            if "s1" in blocked:
                return []
            return [unscorable_task]

        with (
            patch(
                "simulate.services.harness_versioning.read.require_versioning",
            ),
            patch(
                "simulate.services.harness_versioning.locked_versions._ready_pair",
                return_value=pair,
            ),
            patch(
                "simulate.services.harness_agent_versions._busy",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_versioning.locked_versions.require_no_rebuild",
            ),
            patch(
                "simulate.services.harness_versioning.locked_versions._locked_version",
                return_value=None,
            ),
            patch(
                "simulate.services.harness_versioning.locked_versions.default_run_pins",
                return_value=None,
            ),
            patch(
                "simulate.services.harness_versioning.locked_versions.composition_of",
                return_value={"alignment": {"unscorable": [{"scenario_key": "s1"}]}},
            ),
            patch(
                "simulate.services.harness_versioning.locked_versions.actors_enabled",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_versioning.locked_versions.unservable",
                return_value=frozenset(),
            ),
            patch(
                "simulate.services.harness_versioning.locked_versions.scorable_tasks",
                side_effect=fake_scorable_tasks,
            ),
            patch(
                "simulate.services.harness_versioning.locked_versions.ready_line",
                return_value=None,
            ),
            patch(
                "simulate.services.harness_versioning.locked_versions._assigned",
                return_value={},
            ),
            patch(
                "simulate.services.harness_versioning.locked_versions._chosen",
                return_value={},
            ),
            pytest.raises(HostedHarnessError) as exc_info,
        ):
            _plan_lock(job, pair)

        assert exc_info.value.code == "lock_too_few_test"
        assert exc_info.value.status_code == 422
        assert "agent binding" in exc_info.value.message.lower()
        assert "add scenarios" not in exc_info.value.message.lower()

    def test_plan_lock_keeps_add_scenarios_message_for_genuinely_empty_suite(self):
        job = SimpleNamespace(id=uuid.uuid4())
        pair = SimpleNamespace(
            suite=SimpleNamespace(id=uuid.uuid4()),
            environment=SimpleNamespace(id=uuid.uuid4()),
        )

        with (
            patch(
                "simulate.services.harness_versioning.read.require_versioning",
            ),
            patch(
                "simulate.services.harness_versioning.locked_versions._ready_pair",
                return_value=pair,
            ),
            patch(
                "simulate.services.harness_agent_versions._busy",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_versioning.locked_versions.require_no_rebuild",
            ),
            patch(
                "simulate.services.harness_versioning.locked_versions._locked_version",
                return_value=None,
            ),
            patch(
                "simulate.services.harness_versioning.locked_versions.default_run_pins",
                return_value=None,
            ),
            patch(
                "simulate.services.harness_versioning.locked_versions.composition_of",
                return_value={},
            ),
            patch(
                "simulate.services.harness_versioning.locked_versions.actors_enabled",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_versioning.locked_versions.unservable",
                return_value=frozenset(),
            ),
            patch(
                "simulate.services.harness_versioning.locked_versions.scorable_tasks",
                return_value=[],
            ),
            patch(
                "simulate.services.harness_versioning.locked_versions.ready_line",
                return_value=None,
            ),
            patch(
                "simulate.services.harness_versioning.locked_versions._assigned",
                return_value={},
            ),
            patch(
                "simulate.services.harness_versioning.locked_versions._chosen",
                return_value={},
            ),
            pytest.raises(HostedHarnessError) as exc_info,
        ):
            _plan_lock(job, pair)

        assert exc_info.value.code == "lock_too_few_test"
        assert "add scenarios to lock" in exc_info.value.message.lower()


class TestExhaustedBriefSkipsSourceArchive:
    """coding_agent_brief skips source archive reads once attempts are exhausted."""

    def test_exhausted_brief_skips_source_archive_file_paths(self):
        from simulate.selectors.agent_fix_outside import coding_agent_brief

        org_id = uuid.uuid4()
        env = SimpleNamespace(
            id=uuid.uuid4(),
            organization_id=org_id,
            agent_version_id=None,
            environment_version=None,
        )
        source_run = SimpleNamespace(
            id=uuid.uuid4(),
            test_execution_id=uuid.uuid4(),
            organization_id=org_id,
            environment=env,
            environment_version=None,
            agent_version_id=None,
            state="COMPLETED",
            terminal_at=None,
        )
        counted = [
            SimpleNamespace(
                id=uuid.uuid4(),
                request={"outside_candidate": {"number": idx}},
                candidates=MagicMock(),
            )
            for idx in range(1, 5)
        ]

        mock_job_filter = MagicMock()
        mock_job_filter.return_value.annotate.return_value.values_list.return_value.first.return_value = 1

        mock_fix_filter = MagicMock()
        mock_fix_filter.return_value.order_by.return_value.prefetch_related.return_value = counted

        patches = [
            patch(
                "simulate.selectors.agent_fix_outside._agent_kind_or_none",
                return_value=None,
            ),
            patch(
                "simulate.selectors.agent_fix_outside.scenario_results",
                return_value=[],
            ),
            patch(
                "simulate.selectors.agent_fix_outside.HostedHarnessJob.no_workspace_objects.filter",
                mock_job_filter,
            ),
            patch(
                "simulate.selectors.agent_fix_outside.run_number",
                return_value=MagicMock(),
            ),
            patch(
                "simulate.selectors.agent_fix_outside.launch_blocker",
                return_value=None,
            ),
            patch(
                "simulate.selectors.agent_fix_outside.usage_blocker",
                return_value=None,
            ),
            patch(
                "simulate.selectors.agent_fix_outside.epoch_org_limits",
                return_value=MagicMock(),
            ),
            patch(
                "simulate.selectors.agent_fix_outside._org_epoch_quota_usage_fast",
                return_value=MagicMock(),
            ),
            patch(
                "simulate.selectors.agent_fix_outside.org_epoch_admission_blocker",
                return_value=None,
            ),
            patch(
                "simulate.selectors.agent_fix_outside.tree_blocker",
                return_value=None,
            ),
            patch(
                "simulate.selectors.agent_fix_outside.AgentFixRun.no_workspace_objects.filter",
                mock_fix_filter,
            ),
            patch(
                "simulate.selectors.agent_fix_outside.counts_as_attempt",
                return_value=True,
            ),
            patch(
                "simulate.selectors.agent_fix_outside.source_run_usage",
                return_value={},
            ),
            patch(
                "simulate.selectors.agent_fix_outside._source_run_result_blocker",
                return_value=None,
            ),
            patch(
                "simulate.selectors.agent_fix_outside.readable_cases",
                return_value=set(),
            ),
            patch(
                "simulate.selectors.agent_fix_outside._attempt_scope",
                return_value=SimpleNamespace(
                    held_back_scenario_keys=[],
                    target_scenario_keys=[],
                    protected_scenario_keys=[],
                    locked_paths=[],
                ),
            ),
            patch(
                "simulate.selectors.agent_fix_outside.attempt_budget_credits",
                return_value=None,
            ),
            patch(
                "simulate.selectors.agent_fix_outside.source_failures",
                return_value=[],
            ),
            patch(
                "simulate.selectors.agent_fix_outside.base_commit",
                return_value="abc1234",
            ),
            patch(
                "simulate.selectors.agent_fix_outside.environment_name",
                return_value="demo-env",
            ),
        ]

        with ExitStack() as stack:
            for ctx in patches:
                stack.enter_context(ctx)
            mock_archive_paths = stack.enter_context(
                patch(
                    "simulate.selectors.agent_fix_outside._source_archive_file_paths",
                )
            )
            brief = coding_agent_brief(source_run, reader=None)

        mock_archive_paths.assert_not_called()
        assert brief.files == []
        assert brief.blocked is not None
        assert brief.blocked.code == "fix_attempts_used"
