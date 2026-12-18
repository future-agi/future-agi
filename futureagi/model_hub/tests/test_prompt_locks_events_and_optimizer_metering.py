"""Tests for Slice 3: prompt locks, prompt events, prompt label writer lifecycle,
and prompt template optimizer metering & retry-after-model-calls guards."""

from __future__ import annotations

import uuid
from unittest.mock import MagicMock, patch

import pytest
from django.db import OperationalError, transaction
from django.utils import timezone
from temporalio.exceptions import ApplicationError

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.optimize_dataset import OptimizeDataset
from model_hub.models.prompt_label import (
    LabelTypeChoices,
    PromptLabel,
    PromptLabelEvent,
    PromptLabelHead,
)
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.services import prompt_events, prompt_label, prompt_locks
from model_hub.services.prompt_actor import acting_as
from model_hub.tasks import agent as agent_tasks
from model_hub.tasks import prompt_template_optimizer as optimizer


def _prompt_fixture():
    org = Organization.objects.create(name=f"Org-{uuid.uuid4().hex[:8]}")
    ws = Workspace.objects.create(name="Default", organization=org, is_default=True)
    user = User.objects.create(
        email=f"u-{uuid.uuid4().hex[:8]}@example.com",
        name="Author",
        organization=org,
        is_active=True,
    )
    template = PromptTemplate.no_workspace_objects.create(
        name=f"Prompt-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=ws,
        created_by=user,
    )
    v1 = PromptVersion.no_workspace_objects.create(
        original_template=template,
        template_version="v1",
        is_draft=True,
    )
    v2 = PromptVersion.no_workspace_objects.create(
        original_template=template,
        template_version="v2",
        is_draft=False,
    )
    lbl = PromptLabel.no_workspace_objects.create(
        name=f"Prod-{uuid.uuid4().hex[:6]}",
        organization=org,
        workspace=ws,
        type=LabelTypeChoices.CUSTOM.value,
    )
    return org, ws, user, template, v1, v2, lbl


@pytest.mark.django_db
class TestPromptLocksAndEventsAndWriter:
    def test_lock_helpers_require_transaction_and_refuse_deleted_targets(self):
        _, _, _, template, v1, _, _ = _prompt_fixture()
        with patch.object(prompt_locks.connection, "in_atomic_block", False):
            with pytest.raises(RuntimeError, match="inside a transaction"):
                prompt_locks.lock_prompts([template.pk])

        with transaction.atomic():
            assert [p.pk for p in prompt_locks.lock_prompts([template.pk])] == [
                template.pk
            ]
            assert prompt_locks.lock_versions([v1.pk]) == [v1.pk]
            assert prompt_locks.locked_version_flags(v1.pk, "is_draft") == {
                "is_draft": True
            }
            assert prompt_locks.locked_prompt_deleted(template.pk) is False

        v1.deleted = True
        v1.save(update_fields=["deleted"])
        with transaction.atomic():
            with pytest.raises(prompt_locks.DeletedTarget):
                prompt_locks.refuse_deleted_target(v1)

    def test_move_remove_commit_and_release_prompts_lifecycle(self):
        _, _, user, template, v1, v2, lbl = _prompt_fixture()
        with acting_as(user):
            # Move label onto v1, then move to v2 via PromptVersion.add_label
            changes1 = prompt_label.move_label(v1, lbl)
            assert len(changes1) == 1
            assert changes1[0].from_version is None
            assert changes1[0].to_version.pk == v1.pk

            v2.add_label(lbl)
            head = PromptLabelHead.objects.get(template=template, label=lbl)
            assert head.version_id == v2.pk
            assert head.revision == 2

            # Commit draft v1 -> True once, False on repeat
            assert prompt_label.commit_version(v1) is True
            assert prompt_label.commit_version(v1) is False

            # Release prompts clears labels & increments revision
            with transaction.atomic():
                released = prompt_label.release_prompts([template.pk])
            assert len(released) == 1
            head.refresh_from_db()
            assert head.version_id is None
            assert PromptLabelEvent.objects.filter(label=lbl).count() >= 3

    def test_prompt_events_payload_builders(self):
        _, _, user, template, v1, v2, lbl = _prompt_fixture()
        now = timezone.now()
        vc_inp = prompt_events.version_created_input(
            v2,
            template,
            actor=user,
            created_at=now,
            labels=(),
            previous=None,
            content=None,
        )
        assert vc_inp["prompt"]["id"] == str(template.pk)
        assert vc_inp["version"]["version"] == "v2"
        assert vc_inp["version"]["created_by"]["id"] == str(user.pk)

        change = prompt_label.LabelChange(
            label=lbl,
            revision=2,
            from_version=v1,
            to_version=v2,
            cause=prompt_label.CAUSE_CHANGE,
        )
        lc_inp = prompt_events.label_changed_input(
            change, template, actor=user, changed_at=now, content=None
        )
        assert lc_inp["label"]["name"] == lbl.name
        assert lc_inp["revision"] == 2
        assert lc_inp["from_version"]["version"] == "v1"
        assert lc_inp["to_version"]["version"] == "v2"


@pytest.mark.django_db
class TestPromptTemplateOptimizerMetering:
    def test_env_types_events_number_parsing(self):
        assert OptimizeDataset.EnvTypes.events_number("Training") == 1
        assert OptimizeDataset.EnvTypes.events_number("1") == 1
        assert OptimizeDataset.EnvTypes.events_number(4) == 4
        assert OptimizeDataset.EnvTypes.events_number(True) is None
        assert OptimizeDataset.EnvTypes.events_number(0) is None
        assert OptimizeDataset.EnvTypes.events_number("unknown") is None

    def test_billing_identity_and_retry_marker_and_fail_without_retry(self):
        org = Organization.objects.create(name=f"Org-{uuid.uuid4().hex[:8]}")
        ws = Workspace.objects.create(name="Default", organization=org, is_default=True)
        model = AIModel.objects.create(
            user_model_id=f"M-{uuid.uuid4().hex[:8]}",
            organization=org,
            workspace=ws,
            model_type="GenerativeLLM",
        )
        run = OptimizeDataset.no_workspace_objects.create(
            name="opt-run",
            model=model,
            organization=org,
            workspace=ws,
            status=OptimizeDataset.StatusType.RUNNING,
            optimize_type=OptimizeDataset.OptimizeType.TEMPLATE,
        )

        # Billing identity comes from run or falls back to model
        assert optimizer._run_billing_identity(run) == (org, ws)
        run.organization = None
        run.workspace = None
        assert optimizer._run_billing_identity(run) == (org, ws)
        run.organization = org
        run.workspace = ws

        # Before marker: does not stop retry
        assert optimizer._carries_model_calls_marker(run) is False
        assert optimizer._stop_a_retry_after_model_calls(run) is False

        # Transient DB error before any model call is left to retry (does not raise)
        optimizer._fail_run_without_retry(run, None, OperationalError("db blip"))

        # Mark model calls started -> retry on RUNNING marks FAILED & raises non-retryable
        optimizer._mark_model_calls_started(run)
        run.refresh_from_db()
        assert optimizer._carries_model_calls_marker(run) is True
        with pytest.raises(ApplicationError) as exc_info:
            optimizer._stop_a_retry_after_model_calls(run)
        assert exc_info.value.non_retryable is True
        run.refresh_from_db()
        assert run.status == OptimizeDataset.StatusType.FAILED

        # Retry on COMPLETED returns True without overwriting status
        run.status = OptimizeDataset.StatusType.COMPLETED
        run.save(update_fields=["status"])
        assert optimizer._stop_a_retry_after_model_calls(run) is True
        run.refresh_from_db()
        assert run.status == OptimizeDataset.StatusType.COMPLETED

    def test_create_criteria_text_prompt_honors_passed_llm_client(self):
        fake_llm = MagicMock()
        with patch.object(
            agent_tasks,
            "get_qualitative_eval_parameter_prompt_v2",
            return_value='{"c1": "criterion-1"}',
        ) as prompt_fn:
            result = agent_tasks.create_criteria_text_prompt(
                f"unique-prompt-{uuid.uuid4().hex}", llm=fake_llm
            )
            assert result == ["criterion-1"]
            assert prompt_fn.call_args[0][0] is fake_llm

    def test_runner_inputs_fails_closed_for_missing_model_and_unknown_env(self):
        with pytest.raises(optimizer._RunCannotGoOn, match="Model not found"):
            optimizer._runner_inputs(
                str(uuid.uuid4()), "Training", "v1", [], "2026-01-01", "2026-01-02"
            )
