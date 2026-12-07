"""Tests for the standalone backfill_eval_usage_version management command.

This command is the "run once, on a single pod, after deploy" replacement
for the expensive part of migration 0115 — it must produce the same
stamping result without being wired into any migration.
"""

import json
import uuid

import pytest

from model_hub.management.commands.backfill_eval_usage_version import (
    backfill_usage_logs,
)

pytestmark = pytest.mark.requires_ee


@pytest.mark.django_db(databases=["default", "default_direct"])
class TestBackfillUsageLogsCommand:
    def test_stamps_version_id_on_logs_without_it(self, organization, workspace):
        from ee.usage.models.usage import APICallLog, APICallStatusChoices
        from model_hub.models.choices import OwnerChoices, SourceChoices
        from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion

        template = EvalTemplate.no_workspace_objects.create(
            name=f"cmd-backfill-{uuid.uuid4().hex[:6]}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={},
            criteria="test",
        )
        version = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            criteria="test",
            model="turing_large",
        )
        version.is_default = True
        version.save(update_fields=["is_default"])

        log = APICallLog.objects.create(
            organization=organization,
            workspace=workspace,
            status=APICallStatusChoices.SUCCESS.value,
            cost=0,
            source=SourceChoices.EVAL_PLAYGROUND.value,
            source_id=str(template.id),
            config={"output": {"output": 1.0}},
        )

        result = backfill_usage_logs(only_template=str(template.id), database="default")

        log.refresh_from_db()
        assert log.config.get("version_id") == str(version.id)
        assert log.config.get("version_number") == version.version_number
        assert result["updated"] == 1

    def test_skips_logs_that_already_have_version_id(self, organization, workspace):
        from ee.usage.models.usage import APICallLog, APICallStatusChoices
        from model_hub.models.choices import OwnerChoices, SourceChoices
        from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion

        template = EvalTemplate.no_workspace_objects.create(
            name=f"cmd-skip-{uuid.uuid4().hex[:6]}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={},
            criteria="test",
        )
        EvalTemplateVersion.objects.create_version(
            eval_template=template,
            criteria="test",
            model="turing_large",
        )
        existing_version_id = str(uuid.uuid4())
        log = APICallLog.objects.create(
            organization=organization,
            workspace=workspace,
            status=APICallStatusChoices.SUCCESS.value,
            cost=0,
            source=SourceChoices.EVAL_PLAYGROUND.value,
            source_id=str(template.id),
            config={"output": {"output": 1.0}, "version_id": existing_version_id},
        )

        backfill_usage_logs(only_template=str(template.id), database="default")

        log.refresh_from_db()
        assert log.config["version_id"] == existing_version_id

    def test_unwraps_double_encoded_config(self, organization, workspace):
        from ee.usage.models.usage import APICallLog, APICallStatusChoices
        from model_hub.models.choices import OwnerChoices, SourceChoices
        from model_hub.models.evals_metric import EvalTemplate

        template = EvalTemplate.no_workspace_objects.create(
            name=f"cmd-unwrap-{uuid.uuid4().hex[:6]}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={},
            criteria="test",
        )
        log = APICallLog.objects.create(
            organization=organization,
            workspace=workspace,
            status=APICallStatusChoices.SUCCESS.value,
            cost=0,
            source=SourceChoices.EVAL_PLAYGROUND.value,
            source_id=str(template.id),
            config=json.dumps({"output": {"output": 0.9}}),
        )
        log.refresh_from_db()
        assert isinstance(log.config, str), "Precondition: config should be a string"

        backfill_usage_logs(only_template=str(template.id), database="default")

        log.refresh_from_db()
        assert isinstance(log.config, dict)
        assert log.config.get("output", {}).get("output") == 0.9

    def test_creates_v1_for_versionless_template(self, organization, workspace):
        from ee.usage.models.usage import APICallLog, APICallStatusChoices
        from model_hub.models.choices import OwnerChoices, SourceChoices
        from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion

        template = EvalTemplate.no_workspace_objects.create(
            name=f"cmd-v1-{uuid.uuid4().hex[:6]}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail"},
            criteria="test",
        )
        EvalTemplateVersion.objects.filter(eval_template=template).delete()

        log = APICallLog.objects.create(
            organization=organization,
            workspace=workspace,
            status=APICallStatusChoices.SUCCESS.value,
            cost=0,
            source=SourceChoices.EVAL_PLAYGROUND.value,
            source_id=str(template.id),
            config={"output": {"output": 1.0}},
        )

        backfill_usage_logs(only_template=str(template.id), database="default")

        created = EvalTemplateVersion.objects.filter(
            eval_template=template, deleted=False
        )
        assert created.count() == 1
        v1 = created.first()
        assert v1.version_number == 1
        assert v1.is_default is True

        log.refresh_from_db()
        assert log.config.get("version_id") == str(v1.id)
        assert log.config.get("version_number") == 1

    def test_single_pass_stamps_multiple_templates(self, organization, workspace):
        """One table pass stamps logs of several templates with their own versions."""
        from ee.usage.models.usage import APICallLog, APICallStatusChoices
        from model_hub.models.choices import OwnerChoices, SourceChoices
        from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion

        expected = {}
        logs = []
        for n in range(3):
            template = EvalTemplate.no_workspace_objects.create(
                name=f"cmd-multi-{n}-{uuid.uuid4().hex[:6]}",
                organization=organization,
                workspace=workspace,
                owner=OwnerChoices.USER.value,
                config={},
                criteria="test",
            )
            version = EvalTemplateVersion.objects.create_version(
                eval_template=template,
                criteria="test",
                model="turing_large",
            )
            version.is_default = True
            version.save(update_fields=["is_default"])
            expected[str(template.id)] = (str(version.id), version.version_number)
            logs.append(
                APICallLog.objects.create(
                    organization=organization,
                    workspace=workspace,
                    status=APICallStatusChoices.SUCCESS.value,
                    cost=0,
                    source=SourceChoices.EVAL_PLAYGROUND.value,
                    source_id=str(template.id),
                    config={"output": {"output": 1.0}},
                )
            )

        result = backfill_usage_logs(database="default")

        assert result["updated"] >= 3
        for log in logs:
            log.refresh_from_db()
            version_id, version_number = expected[log.source_id]
            assert log.config["version_id"] == version_id
            assert log.config["version_number"] == version_number

    def test_unwraps_and_stamps_in_single_pass(self, organization, workspace):
        """A double-encoded config is unwrapped AND stamped in the same run,
        while a string config from an unmapped source is only unwrapped."""
        from ee.usage.models.usage import APICallLog, APICallStatusChoices
        from model_hub.models.choices import OwnerChoices, SourceChoices
        from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion

        template = EvalTemplate.no_workspace_objects.create(
            name=f"cmd-onepass-{uuid.uuid4().hex[:6]}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={},
            criteria="test",
        )
        version = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            criteria="test",
            model="turing_large",
        )
        version.is_default = True
        version.save(update_fields=["is_default"])

        stamped_log = APICallLog.objects.create(
            organization=organization,
            workspace=workspace,
            status=APICallStatusChoices.SUCCESS.value,
            cost=0,
            source=SourceChoices.EVAL_PLAYGROUND.value,
            source_id=str(template.id),
            config=json.dumps({"output": {"output": 0.5}}),  # double-encoded
        )
        # String config whose source is not a user eval template — must be
        # unwrapped but never stamped.
        unmapped_log = APICallLog.objects.create(
            organization=organization,
            workspace=workspace,
            status=APICallStatusChoices.SUCCESS.value,
            cost=0,
            source=SourceChoices.EVAL_PLAYGROUND.value,
            source_id=str(uuid.uuid4()),
            config=json.dumps({"output": {"output": 0.7}}),  # double-encoded
        )

        backfill_usage_logs(database="default")

        stamped_log.refresh_from_db()
        assert isinstance(stamped_log.config, dict)
        assert stamped_log.config["output"] == {"output": 0.5}
        assert stamped_log.config["version_id"] == str(version.id)
        assert stamped_log.config["version_number"] == version.version_number

        unmapped_log.refresh_from_db()
        assert isinstance(unmapped_log.config, dict)
        assert unmapped_log.config["output"] == {"output": 0.7}
        assert "version_id" not in unmapped_log.config

    def test_command_is_callable_via_manage_py(self, organization, workspace):
        """The Command wrapper (used by `manage.py`) delegates correctly."""
        from django.core.management import call_command

        call_command("backfill_eval_usage_version", "--dry-run")

    def test_skips_versionless_composite_without_creating_v1_or_marking_failed(
        self, organization, workspace
    ):
        from ee.usage.models.usage import APICallLog, APICallStatusChoices
        from model_hub.models.choices import OwnerChoices, SourceChoices
        from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion

        composite = EvalTemplate.no_workspace_objects.create(
            name=f"cmd-comp-noversion-{uuid.uuid4().hex[:6]}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            template_type="composite",
            config={},
            criteria="",
        )
        EvalTemplateVersion.objects.filter(eval_template=composite).delete()

        log = APICallLog.objects.create(
            organization=organization,
            workspace=workspace,
            status=APICallStatusChoices.SUCCESS.value,
            cost=0,
            source=SourceChoices.EVAL_PLAYGROUND.value,
            source_id=str(composite.id),
            config={"output": {"output": 1.0}},
        )

        emitted: list[str] = []
        result = backfill_usage_logs(
            only_template=str(composite.id),
            database="default",
            log=emitted.append,
        )

        assert result["updated"] == 0
        assert (
            EvalTemplateVersion.objects.filter(
                eval_template=composite, deleted=False
            ).count()
            == 0
        )
        log.refresh_from_db()
        assert "version_id" not in log.config
        joined = "\n".join(emitted)
        assert "skipped (composite, no version)" in joined
        assert "failed to create v1" not in joined
        assert "v1 creation failed" not in joined

    def test_pin_stamps_composite_that_already_has_default_version(
        self, organization, workspace
    ):
        from ee.usage.models.usage import APICallLog, APICallStatusChoices
        from model_hub.models.choices import OwnerChoices, SourceChoices
        from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion

        composite = EvalTemplate.no_workspace_objects.create(
            name=f"cmd-comp-withver-{uuid.uuid4().hex[:6]}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            template_type="composite",
            config={},
            criteria="",
        )
        version = EvalTemplateVersion.objects.create_version(
            eval_template=composite,
            config_snapshot={"children": []},
            criteria="composite v1",
            model="",
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        log = APICallLog.objects.create(
            organization=organization,
            workspace=workspace,
            status=APICallStatusChoices.SUCCESS.value,
            cost=0,
            source=SourceChoices.EVAL_PLAYGROUND.value,
            source_id=str(composite.id),
            config={"output": {"output": 1.0}},
        )

        emitted: list[str] = []
        result = backfill_usage_logs(
            only_template=str(composite.id),
            database="default",
            log=emitted.append,
        )

        assert result["updated"] == 1
        log.refresh_from_db()
        assert log.config.get("version_id") == str(version.id)
        assert log.config.get("version_number") == version.version_number
        joined = "\n".join(emitted)
        assert "skipped (composite, no version)" not in joined
        assert "failed to create v1" not in joined

    def test_mixed_batch_counts_skipped_composite_and_failed_single_separately(
        self, organization, workspace, monkeypatch
    ):
        from ee.usage.models.usage import APICallLog, APICallStatusChoices
        from model_hub.models.choices import OwnerChoices, SourceChoices
        from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion

        composite = EvalTemplate.no_workspace_objects.create(
            name=f"cmd-mixed-comp-{uuid.uuid4().hex[:6]}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            template_type="composite",
            config={},
            criteria="",
        )
        failing_single = EvalTemplate.no_workspace_objects.create(
            name=f"cmd-mixed-single-{uuid.uuid4().hex[:6]}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            template_type="single",
            config={},
            criteria="test",
        )
        EvalTemplateVersion.objects.filter(
            eval_template__in=[composite, failing_single]
        ).delete()

        composite_log = APICallLog.objects.create(
            organization=organization,
            workspace=workspace,
            status=APICallStatusChoices.SUCCESS.value,
            cost=0,
            source=SourceChoices.EVAL_PLAYGROUND.value,
            source_id=str(composite.id),
            config={"output": {"output": 1.0}},
        )
        single_log = APICallLog.objects.create(
            organization=organization,
            workspace=workspace,
            status=APICallStatusChoices.SUCCESS.value,
            cost=0,
            source=SourceChoices.EVAL_PLAYGROUND.value,
            source_id=str(failing_single.id),
            config={"output": {"output": 0.5}},
        )

        real_create_version = EvalTemplateVersion.objects.create_version
        create_calls: list[str] = []

        def fake_create_version(*args, **kwargs):
            target = kwargs.get("eval_template") or (args[0] if args else None)
            create_calls.append(str(target.id))
            if target.id == composite.id:
                raise AssertionError("create_version must not be called for composite")
            if target.id == failing_single.id:
                raise RuntimeError("synthetic v1 failure")
            return real_create_version(*args, **kwargs)

        monkeypatch.setattr(
            EvalTemplateVersion.objects, "create_version", fake_create_version
        )

        emitted: list[str] = []
        result = backfill_usage_logs(database="default", log=emitted.append)

        assert result["updated"] == 0
        assert str(failing_single.id) in create_calls
        assert str(composite.id) not in create_calls
        assert (
            EvalTemplateVersion.objects.filter(
                eval_template__in=[composite, failing_single], deleted=False
            ).count()
            == 0
        )
        composite_log.refresh_from_db()
        single_log.refresh_from_db()
        assert "version_id" not in composite_log.config
        assert "version_id" not in single_log.config

        joined = "\n".join(emitted)
        assert f"skipped (composite, no version) for template {composite.id}" in joined
        assert (
            f"WARNING: failed to create v1 for template {failing_single.id}" in joined
        )
        assert f"failed to create v1 for template {composite.id}" not in joined
        assert (
            f"skipped (composite, no version) for template {failing_single.id}"
            not in joined
        )
        assert "skipped (composite, no version): 1" in joined
        assert "WARNING: v1 creation failed for 1 templates" in joined

    def test_dry_run_excludes_versionless_composite_from_pending_stamp_count(
        self, organization, workspace
    ):
        from io import StringIO

        from django.core.management import call_command

        from ee.usage.models.usage import APICallLog, APICallStatusChoices
        from model_hub.models.choices import OwnerChoices, SourceChoices
        from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion

        versionless = EvalTemplate.no_workspace_objects.create(
            name=f"cmd-dry-novers-{uuid.uuid4().hex[:6]}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            template_type="composite",
            config={},
            criteria="",
        )
        EvalTemplateVersion.objects.filter(eval_template=versionless).delete()
        APICallLog.objects.create(
            organization=organization,
            workspace=workspace,
            status=APICallStatusChoices.SUCCESS.value,
            cost=0,
            source=SourceChoices.EVAL_PLAYGROUND.value,
            source_id=str(versionless.id),
            config={"output": {"output": 1.0}},
        )

        out_versionless = StringIO()
        call_command(
            "backfill_eval_usage_version",
            "--dry-run",
            "--template-id",
            str(versionless.id),
            "--database",
            "default",
            stdout=out_versionless,
        )
        assert "Rows pending version stamp: 0" in out_versionless.getvalue()

        versioned = EvalTemplate.no_workspace_objects.create(
            name=f"cmd-dry-withvers-{uuid.uuid4().hex[:6]}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            template_type="composite",
            config={},
            criteria="",
        )
        EvalTemplateVersion.objects.create_version(
            eval_template=versioned,
            config_snapshot={"children": []},
            criteria="",
            model="",
            organization=organization,
            workspace=workspace,
            make_default=True,
        )
        APICallLog.objects.create(
            organization=organization,
            workspace=workspace,
            status=APICallStatusChoices.SUCCESS.value,
            cost=0,
            source=SourceChoices.EVAL_PLAYGROUND.value,
            source_id=str(versioned.id),
            config={"output": {"output": 1.0}},
        )

        out_versioned = StringIO()
        call_command(
            "backfill_eval_usage_version",
            "--dry-run",
            "--template-id",
            str(versioned.id),
            "--database",
            "default",
            stdout=out_versioned,
        )
        assert "Rows pending version stamp: 1" in out_versioned.getvalue()
