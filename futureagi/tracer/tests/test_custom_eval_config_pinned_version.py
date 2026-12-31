"""A tracer eval config can pin one version of its eval template.

A live pin runs and stamps that version; a pin that no longer applies runs and
stamps the template default; no pin runs and stamps the default exactly as
before. Nothing sets a pin yet, so existing configs are unchanged.
"""

from __future__ import annotations

import json
import uuid

import pytest
from django.db import migrations, models
from django.db.migrations.loader import MigrationLoader

# Breaks the tracer.utils.eval <-> model_hub.tasks import cycle, as in test_eval_task_runtime.py.
import model_hub.tasks  # noqa: F401
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.services.eval_tasks.config_hash import resolved_config_hash

MIGRATION = ("tracer", "0151_customevalconfig_pinned_version")
RUN_PARAMS = {"input": "hello", "output": "world"}


def _version(template, number, *, is_default=False, **fields):
    return EvalTemplateVersion.objects.create(
        eval_template=template,
        version_number=number,
        is_default=is_default,
        organization=template.organization,
        workspace=template.workspace,
        **fields,
    )


@pytest.fixture
def versions(eval_template):
    """v1 is the old version a pin points at; v2 is the template default."""
    v1 = _version(eval_template, 1, criteria="old criteria", model="gpt-4o")
    v2 = _version(
        eval_template, 2, is_default=True, criteria="new criteria", model="gpt-4.1"
    )
    return v1, v2


@pytest.fixture
def stamped(monkeypatch):
    """Every usage config the eval cores stamp, in order."""
    from tfc.constants.api_calls import APICallStatusChoices

    captured = []

    class _Row:
        def __init__(self, config):
            self.status = APICallStatusChoices.PROCESSING.value
            self.config = json.dumps(config, default=str)
            self.log_id = uuid.uuid4()

        def save(self):
            pass

    def _capture(*, config, **_):
        captured.append(dict(config))
        return _Row(config)

    monkeypatch.setattr(
        "tracer.utils.eval.log_and_deduct_cost_for_api_request", _capture
    )
    return captured


def _pin(config, version):
    CustomEvalConfig.objects.filter(id=config.id).update(pinned_version=version)
    config.refresh_from_db()
    return config


def _soft_delete(version):
    EvalTemplateVersion.all_objects.filter(id=version.id).update(deleted=True)


def _run_span(observation_span, custom_eval_config, run_params=RUN_PARAMS, **_):
    from tracer.utils.eval import OBSERVE, _execute_evaluation

    _execute_evaluation(
        observation_span_id=observation_span.id,
        custom_eval_config_id=custom_eval_config.id,
        eval_task_id=None,
        type=OBSERVE,
        run_params=dict(run_params),
        project_id=observation_span.project_id,
    )


def _run_trace(observation_span, custom_eval_config, trace, run_params=RUN_PARAMS, **_):
    from tracer.utils.eval import _execute_evaluation_for_trace

    _execute_evaluation_for_trace(
        trace=trace,
        anchor_span=observation_span,
        custom_eval_config=custom_eval_config,
        eval_task_id=None,
        run_params=dict(run_params),
    )


def _run_session(custom_eval_config, trace_session, run_params=RUN_PARAMS, **_):
    from tracer.utils.eval import _execute_evaluation_for_session

    _execute_evaluation_for_session(
        trace_session=trace_session,
        custom_eval_config=custom_eval_config,
        eval_task_id=None,
        run_params=dict(run_params),
    )


RUNS = [_run_span, _run_trace, _run_session]

ROW_PROMPT_CONFIG = {
    "eval_type_id": "CustomPromptEvaluator",
    "output": "Pass/Fail",
    "required_keys": ["input", "output"],
    "rule_prompt": "ROW prompt",
    "model": "gpt-4o-mini",
}


def _prompt(text):
    return [{"role": "system", "name": "eval_prompt", "content": text}]


def _set_row_config(template, config):
    EvalTemplate.no_workspace_objects.filter(id=template.id).update(config=config)
    template.refresh_from_db()


@pytest.fixture
def prompt_versions(eval_template):
    """A prompt template whose row, v1 and default v2 all differ."""
    _set_row_config(eval_template, dict(ROW_PROMPT_CONFIG))
    v1 = _version(
        eval_template,
        1,
        prompt_messages=_prompt("V1 prompt"),
        model="gpt-4o",
        config_snapshot=dict(ROW_PROMPT_CONFIG),
    )
    v2 = _version(
        eval_template,
        2,
        is_default=True,
        prompt_messages=_prompt("V2 prompt"),
        model="gpt-4.1",
        config_snapshot={**ROW_PROMPT_CONFIG, "check_internet": True},
    )
    return v1, v2


def _evaluator_kwargs(request):
    """The kwargs the engine builds the evaluator with for ``request``."""
    from unittest.mock import Mock, patch

    from evaluations.engine.instance import create_eval_instance

    cls = Mock()
    with patch(
        "evaluations.engine.instance._get_credentials",
        return_value=("sk-test-not-real", "openai"),
    ):
        create_eval_instance(
            cls,
            request.eval_template,
            model=request.model,
            runtime_config=request.runtime_config,
            organization_id=request.organization_id,
            workspace_id=request.workspace_id,
            resolved_version=request.pinned_version,
        )
    return cls.call_args.kwargs


@pytest.fixture
def written(monkeypatch):
    """The result fields each run hands to its logger row."""
    from tracer.utils import eval as eval_utils

    original = eval_utils._dual_write_eval_value
    captured = []

    def _record(value, config_output, logger_kwargs):
        original(value, config_output, logger_kwargs)
        captured.append(dict(logger_kwargs))

    monkeypatch.setattr(eval_utils, "_dual_write_eval_value", _record)
    return captured


class TestMigration:
    def test_the_migration_only_adds_a_nullable_set_null_foreign_key(self):
        loader = MigrationLoader(None)
        migration = loader.disk_migrations[MIGRATION]

        assert ("tracer", "0150_feed_issue_status_reopened") in migration.dependencies
        # Nullable, no default and no data step: existing rows are not rewritten.
        assert len(migration.operations) == 1
        [operation] = migration.operations
        assert type(operation) is migrations.AddField
        assert (operation.model_name, operation.name) == (
            "customevalconfig",
            "pinned_version",
        )
        field = operation.field
        assert isinstance(field, models.ForeignKey)
        assert field.null is True
        assert field.has_default() is False
        assert field.db_default is models.NOT_PROVIDED
        assert field.remote_field.on_delete is models.SET_NULL
        assert field.remote_field.model == "model_hub.evaltemplateversion"


@pytest.mark.integration
@pytest.mark.django_db
class TestExistingConfigsUnchanged:
    def test_a_config_has_no_pin_by_default(self, custom_eval_config):
        assert custom_eval_config.pinned_version_id is None
        assert custom_eval_config.live_pinned_version() is None

    @pytest.mark.parametrize("run", RUNS)
    def test_an_unpinned_config_runs_and_stamps_the_default(
        self,
        run,
        observation_span,
        trace,
        trace_session,
        custom_eval_config,
        versions,
        stub_run_eval,
        stamped,
    ):
        _, default = versions
        run(
            observation_span=observation_span,
            custom_eval_config=custom_eval_config,
            trace=trace,
            trace_session=trace_session,
        )
        [request] = stub_run_eval.requests
        assert request.pinned_version is None
        assert request.eval_template.id == custom_eval_config.eval_template_id
        [usage] = stamped
        assert usage["version_id"] == str(default.id)
        assert usage["version_number"] == default.version_number


@pytest.mark.integration
@pytest.mark.django_db
class TestPinnedRun:
    @pytest.mark.parametrize("run", RUNS)
    def test_a_pinned_config_runs_and_stamps_the_pinned_version(
        self,
        run,
        observation_span,
        trace,
        trace_session,
        custom_eval_config,
        versions,
        stub_run_eval,
        stamped,
    ):
        pinned, _ = versions
        _pin(custom_eval_config, pinned)
        run(
            observation_span=observation_span,
            custom_eval_config=custom_eval_config,
            trace=trace,
            trace_session=trace_session,
        )
        [request] = stub_run_eval.requests
        assert request.pinned_version.id == pinned.id
        [usage] = stamped
        assert usage["version_id"] == str(pinned.id)
        assert usage["version_number"] == pinned.version_number

    @pytest.mark.parametrize("run", RUNS)
    def test_a_soft_deleted_pin_runs_and_stamps_the_default(
        self,
        run,
        observation_span,
        trace,
        trace_session,
        custom_eval_config,
        prompt_versions,
        stub_run_eval,
        stamped,
    ):
        pinned, default = prompt_versions
        _pin(custom_eval_config, pinned)
        _soft_delete(pinned)
        run(
            observation_span=observation_span,
            custom_eval_config=custom_eval_config,
            trace=trace,
            trace_session=trace_session,
        )
        [request] = stub_run_eval.requests
        assert request.pinned_version.id == default.id
        kwargs = _evaluator_kwargs(request)
        assert kwargs["rule_prompt"] == "V2 prompt"
        assert kwargs["model"] == "gpt-4.1"
        # Only the default's saved config turns this on; the row leaves it off.
        assert kwargs["check_internet"] is True
        [usage] = stamped
        assert usage["version_id"] == str(default.id)

    @pytest.mark.parametrize("run", RUNS)
    def test_a_live_pin_builds_the_evaluator_from_the_pin(
        self,
        run,
        observation_span,
        trace,
        trace_session,
        custom_eval_config,
        prompt_versions,
        stub_run_eval,
        stamped,
    ):
        pinned, _ = prompt_versions
        _pin(custom_eval_config, pinned)
        run(
            observation_span=observation_span,
            custom_eval_config=custom_eval_config,
            trace=trace,
            trace_session=trace_session,
        )
        [request] = stub_run_eval.requests
        kwargs = _evaluator_kwargs(request)
        assert kwargs["rule_prompt"] == "V1 prompt"
        assert kwargs["model"] == "gpt-4o"
        assert kwargs["check_internet"] is False
        [usage] = stamped
        assert usage["version_id"] == str(pinned.id)

    @pytest.mark.parametrize("run", RUNS)
    def test_inputs_are_checked_against_the_pinned_version(
        self,
        run,
        observation_span,
        trace,
        trace_session,
        custom_eval_config,
        stub_run_eval,
        stamped,
    ):
        template = custom_eval_config.eval_template
        row = {**ROW_PROMPT_CONFIG, "custom_eval": True, "required_keys": ["input"]}
        _set_row_config(template, row)
        # Only the pinned version declares the input this run supplies.
        pinned = _version(
            template,
            1,
            prompt_messages=_prompt("V1 about {{context}}"),
            config_snapshot={**row, "required_keys": ["context"]},
        )
        _pin(custom_eval_config, pinned)
        run(
            observation_span=observation_span,
            custom_eval_config=custom_eval_config,
            trace=trace,
            trace_session=trace_session,
            run_params={"context": "hello"},
        )
        [request] = stub_run_eval.requests
        assert request.inputs["context"] == "hello"
        assert request.pinned_version.id == pinned.id

    @pytest.mark.parametrize("run", RUNS)
    def test_the_run_is_metered_and_billed_as_the_pins_model(
        self,
        run,
        observation_span,
        trace,
        trace_session,
        custom_eval_config,
        stub_run_eval,
        monkeypatch,
    ):
        from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices

        metered = []
        emitted = []

        def _meter(*, api_call_type, config, **_):
            metered.append(api_call_type)
            return type(
                "Row",
                (),
                {
                    "status": APICallStatusChoices.PROCESSING.value,
                    "config": json.dumps(config, default=str),
                    "log_id": uuid.uuid4(),
                    "save": lambda self: None,
                },
            )()

        monkeypatch.setattr(
            "tracer.utils.eval.log_and_deduct_cost_for_api_request", _meter
        )
        monkeypatch.setattr("ee.usage.services.emitter.emit", emitted.append)
        CustomEvalConfig.objects.filter(id=custom_eval_config.id).update(
            model="turing_small"
        )
        pinned = _version(custom_eval_config.eval_template, 1, model="turing_flash")
        _pin(custom_eval_config, pinned)
        run(
            observation_span=observation_span,
            custom_eval_config=custom_eval_config,
            trace=trace,
            trace_session=trace_session,
        )
        assert metered == [APICallTypeChoices.TURING_FLASH_EVALUATOR.value]
        [event] = [e for e in emitted if e.properties.get("source") == "tracer"]
        assert event.event_type == APICallTypeChoices.TURING_FLASH_EVALUATOR.value
        assert event.properties["model"] == "turing_flash"

    @pytest.mark.parametrize(
        ("eval_type_id", "expected_model", "expected_label"),
        [
            # The agent evaluator applies the config's model override last.
            ("AgentEvaluator", "turing_small", "TURING_SMALL_EVALUATOR"),
            # This evaluator takes no model override, so the pin's model runs.
            ("CustomPromptEvaluator", "turing_flash", "TURING_FLASH_EVALUATOR"),
        ],
    )
    @pytest.mark.parametrize("run", RUNS)
    def test_a_model_override_the_evaluator_runs_is_metered_over_the_pin(
        self,
        run,
        eval_type_id,
        expected_model,
        expected_label,
        observation_span,
        trace,
        trace_session,
        custom_eval_config,
        stub_run_eval,
        monkeypatch,
    ):
        from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices

        metered = []
        emitted = []

        def _meter(*, api_call_type, config, **_):
            metered.append(api_call_type)
            return type(
                "Row",
                (),
                {
                    "status": APICallStatusChoices.PROCESSING.value,
                    "config": json.dumps(config, default=str),
                    "log_id": uuid.uuid4(),
                    "save": lambda self: None,
                },
            )()

        monkeypatch.setattr(
            "tracer.utils.eval.log_and_deduct_cost_for_api_request", _meter
        )
        monkeypatch.setattr("ee.usage.services.emitter.emit", emitted.append)
        template = custom_eval_config.eval_template
        _set_row_config(template, {**template.config, "eval_type_id": eval_type_id})
        CustomEvalConfig.objects.filter(id=custom_eval_config.id).update(
            model="turing_large",
            config={"run_config": {"model": "turing_small"}},
        )
        pinned = _version(template, 1, model="turing_flash")
        _pin(custom_eval_config, pinned)
        run(
            observation_span=observation_span,
            custom_eval_config=custom_eval_config,
            trace=trace,
            trace_session=trace_session,
        )
        label = getattr(APICallTypeChoices, expected_label).value
        assert metered == [label]
        [event] = [e for e in emitted if e.properties.get("source") == "tracer"]
        assert event.event_type == label
        assert event.properties["model"] == expected_model

    def test_the_mapping_is_resolved_by_the_pinned_version(
        self, observation_span, custom_eval_config
    ):
        from tracer.utils.eval import _mapping_template_for, _process_mapping

        template = custom_eval_config.eval_template
        _set_row_config(template, dict(ROW_PROMPT_CONFIG))
        # Only the pinned version treats a missing attribute as an empty input.
        pinned = _version(
            template,
            1,
            config_snapshot={**ROW_PROMPT_CONFIG, "custom_eval": True},
        )
        mapping = {"context": "no.such.attribute"}
        with pytest.raises(ValueError):
            _process_mapping(dict(mapping), observation_span, template.id)

        _pin(custom_eval_config, pinned)
        parsed = _process_mapping(
            dict(mapping),
            observation_span,
            _mapping_template_for(custom_eval_config),
        )
        assert parsed == {"context": ""}

    @pytest.mark.parametrize("run", RUNS)
    def test_a_pinned_result_is_stored_by_the_pins_output_type(
        self,
        run,
        observation_span,
        trace,
        trace_session,
        custom_eval_config,
        stub_run_eval,
        stamped,
        written,
    ):
        template = custom_eval_config.eval_template
        _set_row_config(template, {**ROW_PROMPT_CONFIG, "output": "score"})
        pinned = _version(
            template,
            1,
            config_snapshot={**ROW_PROMPT_CONFIG, "output": "choices"},
        )
        _pin(custom_eval_config, pinned)
        stub_run_eval(value="Yes")
        run(
            observation_span=observation_span,
            custom_eval_config=custom_eval_config,
            trace=trace,
            trace_session=trace_session,
        )
        [fields] = written
        assert fields["output_str_list"] == ["Yes"]

    @pytest.mark.parametrize(
        ("run", "context"),
        [
            (_run_span, "span_context"),
            (_run_trace, "trace_context"),
            (_run_session, "session_context"),
        ],
    )
    def test_a_pinned_run_is_given_the_context_its_version_reads(
        self,
        run,
        context,
        observation_span,
        trace,
        trace_session,
        custom_eval_config,
        stub_run_eval,
        stamped,
        monkeypatch,
    ):
        for build in ("span", "trace", "session"):
            monkeypatch.setattr(
                f"tracer.utils.eval.build_{build}_context",
                lambda *_, **__: {"id": "read"},
            )
        template = custom_eval_config.eval_template
        config = {**ROW_PROMPT_CONFIG, "eval_type_id": "AgentEvaluator"}
        _set_row_config(template, {**config, "data_injection": {}})
        pinned = _version(
            template, 1, config_snapshot={**config, "data_injection": {context: True}}
        )
        target = {
            "observation_span": observation_span,
            "custom_eval_config": custom_eval_config,
            "trace": trace,
            "trace_session": trace_session,
        }
        run(**target)
        _pin(custom_eval_config, pinned)
        run(**target)
        as_today, as_pinned = stub_run_eval.requests
        assert context not in as_today.inputs
        assert as_pinned.inputs[context]["id"] == "read"

    def test_a_pin_from_another_template_does_not_apply(
        self, organization, workspace, custom_eval_config, versions
    ):
        other = EvalTemplate.objects.create(
            name="Other template",
            organization=organization,
            workspace=workspace,
            config={"type": "pass_fail"},
        )
        foreign = _version(other, 1, is_default=True, criteria="other")
        _pin(custom_eval_config, foreign)
        assert custom_eval_config.live_pinned_version() is None

    def test_a_pin_from_another_organization_does_not_apply(
        self, custom_eval_config, versions
    ):
        from accounts.models.organization import Organization

        foreign = EvalTemplateVersion.objects.create(
            eval_template=custom_eval_config.eval_template,
            version_number=3,
            organization=Organization.objects.create(name="Other organization"),
        )
        _pin(custom_eval_config, foreign)
        assert custom_eval_config.live_pinned_version() is None

    def test_a_shared_version_on_another_tenants_template_does_not_apply(self, project):
        from accounts.models.organization import Organization

        foreign_template = EvalTemplate.objects.create(
            name="Foreign template",
            organization=Organization.objects.create(name="Foreign organization"),
            config={"type": "pass_fail"},
        )
        config = CustomEvalConfig.objects.create(
            name="Foreign template config",
            project=project,
            eval_template=foreign_template,
        )
        # A version with no organization of its own, on a private template.
        shared = EvalTemplateVersion.objects.create(
            eval_template=foreign_template, version_number=1
        )
        _pin(config, shared)
        assert config.live_pinned_version() is None

    def test_a_version_of_a_shared_system_template_applies(self, project):
        system_template = EvalTemplate.objects.create(
            name="System template", config={"type": "pass_fail"}
        )
        config = CustomEvalConfig.objects.create(
            name="System template config",
            project=project,
            eval_template=system_template,
        )
        shared = EvalTemplateVersion.objects.create(
            eval_template=system_template, version_number=1
        )
        _pin(config, shared)
        assert config.live_pinned_version().id == shared.id

    def test_a_version_scoped_to_a_sibling_workspace_does_not_apply(
        self, organization, user, custom_eval_config
    ):
        from accounts.models.workspace import Workspace

        sibling = Workspace.objects.create(
            name="Sibling workspace", organization=organization, created_by=user
        )
        template = custom_eval_config.eval_template
        sibling_version = EvalTemplateVersion.objects.create(
            eval_template=template,
            version_number=1,
            organization=organization,
            workspace=sibling,
        )
        _pin(custom_eval_config, sibling_version)
        assert custom_eval_config.live_pinned_version() is None

        shared_version = EvalTemplateVersion.objects.create(
            eval_template=template, version_number=2, organization=organization
        )
        _pin(custom_eval_config, shared_version)
        assert custom_eval_config.live_pinned_version().id == shared_version.id

    def test_a_deletion_is_read_from_the_primary(self, custom_eval_config, versions):
        pinned, _ = versions
        _pin(custom_eval_config, pinned)
        # A stale copy that still shows the pin live, as a lagging replica would.
        assert custom_eval_config.pinned_version.deleted is False
        _soft_delete(pinned)
        assert custom_eval_config.live_pinned_version() is None

    def test_a_pin_on_a_composite_template_does_not_apply(
        self, custom_eval_config, versions
    ):
        pinned, _ = versions
        _pin(custom_eval_config, pinned)
        EvalTemplate.objects.filter(id=custom_eval_config.eval_template_id).update(
            template_type="composite"
        )
        custom_eval_config.refresh_from_db()
        assert custom_eval_config.live_pinned_version() is None

    def test_deleting_the_pinned_version_clears_the_pin(
        self, custom_eval_config, versions
    ):
        pinned, _ = versions
        _pin(custom_eval_config, pinned)
        EvalTemplateVersion.all_objects.filter(id=pinned.id).delete()
        custom_eval_config.refresh_from_db()
        assert custom_eval_config.pinned_version_id is None


@pytest.mark.integration
@pytest.mark.django_db
class TestConfigHash:
    def test_pinning_changes_the_hash(self, custom_eval_config, versions):
        pinned, _ = versions
        before = resolved_config_hash(custom_eval_config)
        assert resolved_config_hash(_pin(custom_eval_config, pinned)) != before

    def test_repinning_changes_the_hash(self, custom_eval_config, versions):
        v1, v2 = versions
        on_v1 = resolved_config_hash(_pin(custom_eval_config, v1))
        assert resolved_config_hash(_pin(custom_eval_config, v2)) != on_v1

    def test_clearing_the_pin_restores_the_unpinned_hash(
        self, custom_eval_config, versions
    ):
        pinned, _ = versions
        unpinned = resolved_config_hash(custom_eval_config)
        _pin(custom_eval_config, pinned)
        assert resolved_config_hash(_pin(custom_eval_config, None)) == unpinned

    def test_a_soft_deleted_pin_hashes_like_no_pin(self, custom_eval_config, versions):
        pinned, _ = versions
        unpinned = resolved_config_hash(custom_eval_config)
        _pin(custom_eval_config, pinned)
        _soft_delete(pinned)
        custom_eval_config.refresh_from_db()
        assert resolved_config_hash(custom_eval_config) == unpinned

    def test_editing_a_row_setting_the_pin_replaces_keeps_the_hash(
        self, custom_eval_config, prompt_versions
    ):
        v1, v2 = prompt_versions
        template = custom_eval_config.eval_template
        on_v1 = resolved_config_hash(_pin(custom_eval_config, v1))
        # Unpinned, the row's own edits still count.
        unpinned = resolved_config_hash(_pin(custom_eval_config, None))

        _set_row_config(template, {**ROW_PROMPT_CONFIG, "rule_prompt": "EDITED"})
        assert resolved_config_hash(_pin(custom_eval_config, None)) != unpinned
        assert resolved_config_hash(_pin(custom_eval_config, v1)) == on_v1
        assert resolved_config_hash(_pin(custom_eval_config, v2)) != on_v1


@pytest.mark.django_db
def test_billing_names_the_model_the_run_resolved(monkeypatch):
    from types import SimpleNamespace

    from tracer.utils.eval import _emit_eval_billing

    emitted = []
    monkeypatch.setattr("ee.usage.services.emitter.emit", emitted.append)
    _emit_eval_billing(
        org_id="org",
        api_call_type="turing_flash_evaluator",
        source_id="eval",
        target_type="span",
        result=SimpleNamespace(
            model_used=None, cost={"total_cost": 0.0}, token_usage={}, evaluator=None
        ),
        custom_eval_config=SimpleNamespace(model="turing_small"),
        ws_id=None,
        api_call_log_row=None,
        model="turing_flash",
    )
    [event] = emitted
    assert event.event_type == "turing_flash_evaluator"
    assert event.properties["model"] == "turing_flash"


@pytest.mark.integration
@pytest.mark.django_db
class TestSerializer:
    def test_the_pin_is_read_and_written(self, custom_eval_config, versions):
        from tracer.serializers.custom_eval_config import CustomEvalConfigSerializer

        pinned, other = versions
        _pin(custom_eval_config, pinned)
        data = CustomEvalConfigSerializer(custom_eval_config).data
        assert str(data["pinned_version"]) == str(pinned.id)

        serializer = CustomEvalConfigSerializer(
            custom_eval_config,
            data={"pinned_version": str(other.id)},
            partial=True,
        )
        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["pinned_version"].id == other.id

    def test_an_unpinned_config_serializes_a_null_pin(self, custom_eval_config):
        from tracer.serializers.custom_eval_config import CustomEvalConfigSerializer

        data = CustomEvalConfigSerializer(custom_eval_config).data
        assert data["pinned_version"] is None


_CONFIGS = "/tracer/custom-eval-config/"
_DETAILS = "/tracer/eval-task/get_eval_details/"
_UPDATE_TASK = "/tracer/eval-task/update_eval_task/"


@pytest.mark.integration
@pytest.mark.django_db
class TestChoosingAVersion:
    """The version chosen in a task's evaluator drawer is the one that runs."""

    def _body(self, project, template, version, **extra):
        """The drawer's request (TaskConfigPanel.handleEvalAdded)."""
        return {
            "project": str(project.id),
            "eval_template": str(template.id),
            "name": "Chosen version",
            "model": "gpt-4o",
            "mapping": {"input": "input", "output": "output"},
            "config": {
                "mapping": {"input": "input", "output": "output"},
                "run_config": {"model": "gpt-4o"},
            },
            "error_localizer": False,
            "pinned_version": version and str(version.id),
            **extra,
        }

    def _details(self, client, task):
        response = client.get(_DETAILS, {"eval_id": str(task.id)})
        assert response.status_code == 200, response.content
        return response.json()["result"]["evals_applied"][0]

    def _update_task_config(self, client, task, config, fields, monkeypatch):
        monkeypatch.setattr(
            "tracer.views.eval_task.start_eval_task_workflow_sync",
            lambda *a, **kw: None,
        )
        return client.patch(
            _UPDATE_TASK,
            {
                "eval_task_id": str(task.id),
                "evals": [str(config.id)],
                "eval_config_updates": [{"id": str(config.id), **fields}],
                "edit_type": "edit_rerun",
            },
            format="json",
        )

    def test_the_chosen_version_is_saved_shown_again_and_run(
        self,
        auth_client,
        project,
        eval_template,
        prompt_versions,
        eval_task,
        observation_span,
        stub_run_eval,
        stamped,
        monkeypatch,
    ):
        from types import SimpleNamespace

        from tracer.models.observation_span import (
            EvalEntryStatus,
            EvalLogger,
            EvalTargetType,
        )
        from tracer.services.eval_tasks.run_entry import run_entry

        monkeypatch.setattr(
            "ee.usage.services.metering.check_usage",
            lambda *a, **k: SimpleNamespace(allowed=True, error_code="", reason=""),
        )
        chosen, default = prompt_versions
        created = auth_client.post(
            _CONFIGS, self._body(project, eval_template, chosen), format="json"
        )
        assert created.status_code == 200, created.content
        config = CustomEvalConfig.objects.get(id=created.json()["result"]["id"])
        assert config.pinned_version_id == chosen.id
        eval_task.evals.set([config])

        shown = self._details(auth_client, eval_task)
        assert shown["pinned_version"] == str(chosen.id)
        assert shown["pinned_version_number"] == 1

        entry = EvalLogger.objects.create(
            target_type=EvalTargetType.SPAN,
            observation_span=observation_span,
            trace=observation_span.trace,
            custom_eval_config=config,
            eval_task_id=str(eval_task.id),
            status=EvalEntryStatus.RUNNING,
        )
        assert run_entry(entry) == EvalEntryStatus.COMPLETED
        [request] = stub_run_eval.requests
        kwargs = _evaluator_kwargs(request)
        assert kwargs["rule_prompt"] == "V1 prompt"
        assert kwargs["model"] == "gpt-4o"
        assert kwargs["check_internet"] is False
        [usage] = stamped
        assert usage["version_id"] == str(chosen.id)

    def test_a_version_with_another_kind_of_answer_replaces_the_old_answer(
        self,
        auth_client,
        custom_eval_config,
        eval_task,
        observation_span,
        stub_run_eval,
        stamped,
        monkeypatch,
    ):
        """The rerun writes onto the row of the old Pass: a condition or a
        webhook must read the new score, not the answer it replaced."""
        from types import SimpleNamespace

        from tracer.models.observation_span import (
            EvalEntryStatus,
            EvalLogger,
            EvalTargetType,
        )
        from tracer.services.eval_tasks.gates import result_value
        from tracer.services.eval_tasks.run_entry import run_entry

        monkeypatch.setattr(
            "ee.usage.services.metering.check_usage",
            lambda *a, **k: SimpleNamespace(allowed=True, error_code="", reason=""),
        )
        template = custom_eval_config.eval_template
        _set_row_config(template, dict(ROW_PROMPT_CONFIG))
        scored = _version(
            template, 1, config_snapshot={**ROW_PROMPT_CONFIG, "output": "score"}
        )
        entry = EvalLogger.objects.create(
            target_type=EvalTargetType.SPAN,
            observation_span=observation_span,
            trace=observation_span.trace,
            custom_eval_config=custom_eval_config,
            eval_task_id=str(eval_task.id),
            status=EvalEntryStatus.RUNNING,
        )
        assert run_entry(entry) == EvalEntryStatus.COMPLETED
        entry.refresh_from_db()
        assert result_value(entry) is True

        chosen = self._update_task_config(
            auth_client,
            eval_task,
            custom_eval_config,
            {"pinned_version": str(scored.id)},
            monkeypatch,
        )
        assert chosen.status_code == 200, chosen.content
        EvalLogger.objects.filter(id=entry.id).update(status=EvalEntryStatus.RUNNING)
        stub_run_eval(value=0.2)
        assert run_entry(entry) == EvalEntryStatus.COMPLETED
        entry.refresh_from_db()
        assert entry.output_bool is None
        assert result_value(entry) == 0.2

    def test_an_edit_changes_keeps_and_removes_the_version(
        self, auth_client, project, custom_eval_config, versions, eval_task, monkeypatch
    ):
        chosen, other = versions

        for body, expected in (
            ({"pinned_version": str(chosen.id)}, chosen.id),
            ({"pinned_version": str(other.id)}, other.id),
            # An edit that names no version keeps the saved one.
            ({"name": "Renamed"}, other.id),
            ({"pinned_version": None}, None),
        ):
            response = self._update_task_config(
                auth_client, eval_task, custom_eval_config, body, monkeypatch
            )
            assert response.status_code == 200, response.content
            custom_eval_config.refresh_from_db()
            assert custom_eval_config.pinned_version_id == expected

        shown = self._details(auth_client, eval_task)
        assert shown["pinned_version"] is None
        assert shown["pinned_version_number"] is None

    def test_a_pick_stored_only_in_the_settings_runs_as_before(
        self,
        auth_client,
        custom_eval_config,
        eval_task,
        versions,
        observation_span,
        stub_run_eval,
        stamped,
        monkeypatch,
    ):
        # Saved by an earlier release: the version sits in run_config, which no
        # run reads. It stays unpinned until someone saves a choice.
        chosen, default = versions
        CustomEvalConfig.objects.filter(id=custom_eval_config.id).update(
            config={
                "run_config": {
                    "version_pin": "v1",
                    "pinned_version_id": str(chosen.id),
                }
            }
        )
        custom_eval_config.refresh_from_db()
        assert self._details(auth_client, eval_task)["pinned_version"] is None
        _run_span(observation_span, custom_eval_config)
        [usage] = stamped
        assert usage["version_id"] == str(default.id)

        response = self._update_task_config(
            auth_client, eval_task, custom_eval_config, {"name": "Renamed"}, monkeypatch
        )
        assert response.status_code == 200, response.content
        custom_eval_config.refresh_from_db()
        assert custom_eval_config.pinned_version_id is None

    def _refused_versions(self, organization, user, template):
        from accounts.models.organization import Organization
        from accounts.models.workspace import Workspace

        other_template = EvalTemplate.objects.create(
            name="Another evaluator",
            organization=organization,
            config={"type": "pass_fail"},
        )
        sibling = Workspace.objects.create(
            name="Sibling workspace", organization=organization, created_by=user
        )
        deleted = _version(template, 11)
        _soft_delete(deleted)
        return {
            "another evaluator": _version(other_template, 1).id,
            "another organization": EvalTemplateVersion.objects.create(
                eval_template=template,
                version_number=12,
                organization=Organization.objects.create(name="Foreign"),
            ).id,
            "another workspace": EvalTemplateVersion.objects.create(
                eval_template=template,
                version_number=13,
                organization=organization,
                workspace=sibling,
            ).id,
            "deleted": deleted.id,
            "unknown": uuid.uuid4(),
        }

    def test_a_version_that_would_not_run_is_refused_with_one_answer(
        self, auth_client, organization, user, custom_eval_config
    ):
        refused = self._refused_versions(
            organization, user, custom_eval_config.eval_template
        )
        answers = set()
        for version_id in refused.values():
            response = auth_client.patch(
                f"{_CONFIGS}{custom_eval_config.id}/",
                {"pinned_version": str(version_id)},
                format="json",
            )
            assert response.status_code == 400, response.content
            answers.add(json.dumps(response.json()["result"], sort_keys=True))
        assert len(answers) == 1, answers
        custom_eval_config.refresh_from_db()
        assert custom_eval_config.pinned_version_id is None

    def test_a_composite_takes_no_version(
        self, auth_client, custom_eval_config, versions
    ):
        chosen, _ = versions
        EvalTemplate.objects.filter(id=custom_eval_config.eval_template_id).update(
            template_type="composite"
        )
        response = auth_client.patch(
            f"{_CONFIGS}{custom_eval_config.id}/",
            {"pinned_version": str(chosen.id)},
            format="json",
        )
        assert response.status_code == 400, response.content

    def test_moving_to_another_evaluator_drops_the_old_version(
        self, auth_client, organization, workspace, custom_eval_config, versions
    ):
        chosen, _ = versions
        _pin(custom_eval_config, chosen)
        other = EvalTemplate.objects.create(
            name="Another evaluator",
            organization=organization,
            workspace=workspace,
            config={"type": "pass_fail"},
        )
        response = auth_client.patch(
            f"{_CONFIGS}{custom_eval_config.id}/",
            {"eval_template": str(other.id)},
            format="json",
        )
        assert response.status_code == 200, response.content
        custom_eval_config.refresh_from_db()
        assert custom_eval_config.eval_template_id == other.id
        assert custom_eval_config.pinned_version_id is None

    def test_the_mapping_is_checked_by_the_chosen_versions_inputs(
        self, auth_client, project, eval_template
    ):
        # The evaluator now needs a context; the chosen version did not.
        _set_row_config(
            eval_template, {**ROW_PROMPT_CONFIG, "required_keys": ["input", "context"]}
        )
        chosen = _version(eval_template, 1, config_snapshot=dict(ROW_PROMPT_CONFIG))

        accepted = auth_client.post(
            _CONFIGS, self._body(project, eval_template, chosen), format="json"
        )
        assert accepted.status_code == 200, accepted.content

        config_url = f"{_CONFIGS}{accepted.json()['result']['id']}/"
        refused = auth_client.patch(config_url, {"pinned_version": None}, format="json")
        assert refused.status_code == 400
        assert "'context'" in json.dumps(refused.json())
