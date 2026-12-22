"""Tests for eval node config validation, resolution and output shaping."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from accounts.models.organization import Organization
from agent_playground.services.engine.utils.eval_node_config import (
    config_errors,
    eval_config,
    input_refs,
    node_output,
    output_ports,
    port_value,
    resolve_evaluators,
)
from agent_playground.tests.conftest import _spec
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion

_UUID = str(uuid.uuid4())


def _raw_entry(key: str = "a", **overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {"key": key, "eval_template_id": _UUID}
    entry.update(overrides)
    return entry


@pytest.mark.unit
class TestConfigErrors:
    @pytest.mark.parametrize(
        ("config", "strict", "expected_substring"),
        [
            ([], False, "config must be an object"),
            ({"evaluators": {}}, False, "evaluators must be a list"),
            (
                {"evaluators": [_raw_entry(key=f"e{i}") for i in range(11)]},
                False,
                "at most 10",
            ),
            ({}, True, "at least one evaluator"),
            ({"evaluators": [_raw_entry(key="Bad-Key")]}, False, "must match"),
            ({"evaluators": [_raw_entry(key="1abc")]}, False, "must match"),
            ({"evaluators": [_raw_entry(key="a" * 41)]}, False, "must match"),
            ({"evaluators": [_raw_entry(key="passthrough")]}, False, "is reserved"),
            (
                {"evaluators": [_raw_entry(key="a"), _raw_entry(key="a")]},
                False,
                "duplicate 'a'",
            ),
            (
                {"evaluators": [_raw_entry(eval_template_id="nope")]},
                False,
                "must be an id",
            ),
            (
                {"evaluators": [_raw_entry(eval_template_id=5)]},
                False,
                "must be an id",
            ),
            (
                {"evaluators": [_raw_entry(version_number=True)]},
                False,
                "positive integer",
            ),
            (
                {"evaluators": [_raw_entry(version_number=0)]},
                False,
                "positive integer",
            ),
            (
                {"evaluators": [_raw_entry(version_number="1")]},
                False,
                "positive integer",
            ),
            (
                {"evaluators": [_raw_entry(mapping=[])]},
                False,
                "mapping: must be an object",
            ),
            (
                {"evaluators": [_raw_entry(mapping={"input": "{{A.b}}"})]},
                False,
                "without braces",
            ),
            (
                {"evaluators": [_raw_entry(mapping={"input": " A.b"})]},
                False,
                "without braces",
            ),
            (
                {"evaluators": [_raw_entry(mapping={"input": "A."})]},
                False,
                "name a node and a port",
            ),
            (
                {"evaluators": [_raw_entry(mapping={"input": "x" * 101})]},
                False,
                "at most 100",
            ),
            (
                {
                    "evaluators": [
                        _raw_entry(key="first", mapping={"input": "second"}),
                        _raw_entry(key="second"),
                    ]
                },
                False,
                "clashes with an output port name",
            ),
            (
                {"evaluators": [_raw_entry(mapping={"input": "passthrough"})]},
                False,
                "clashes with an output port name",
            ),
            ({"evaluators": [_raw_entry(model="")]}, False, "non-empty string"),
            (
                {"evaluators": [_raw_entry(params=[])]},
                False,
                "params: must be an object",
            ),
            (
                {"evaluators": [_raw_entry(pass_threshold=1.5)]},
                False,
                "between 0 and 1",
            ),
            (
                {"evaluators": [_raw_entry(pass_threshold=True)]},
                False,
                "must be a number",
            ),
        ],
    )
    def test_invalid_configs(self, config, strict, expected_substring):
        errors = config_errors(config, strict=strict)
        assert any(expected_substring in err for err in errors), errors

    def test_empty_config_non_strict_has_no_errors(self):
        assert config_errors({}, strict=False) == []

    def test_valid_entry_has_no_errors(self):
        cfg = {
            "evaluators": [
                {
                    "key": "quality",
                    "eval_template_id": _UUID,
                    "mapping": {
                        "input": "",
                        "output": None,
                        "context": "LLM.response[0].text",
                    },
                    "model": "turing_flash",
                    "params": {},
                    "pass_threshold": 0.5,
                    "name": "Quality check",
                }
            ]
        }
        assert config_errors(cfg, strict=False) == []
        assert config_errors(cfg, strict=True) == []

    def test_null_mapping_allowed(self):
        cfg = {"evaluators": [_raw_entry(mapping=None)]}
        assert config_errors(cfg, strict=False) == []


@pytest.mark.unit
class TestPortsFromConfig:
    def test_input_refs_ordered_unique(self):
        cfg = {
            "evaluators": [
                {
                    "key": "a",
                    "mapping": {"input": "question", "context": "", "extra": None},
                },
                {
                    "key": "b",
                    "mapping": {"input": "question", "output": "LLM.response"},
                },
            ]
        }
        assert input_refs(cfg) == ["question", "LLM.response"]

    def test_output_ports_append_passthrough(self):
        cfg = {"evaluators": [{"key": "b"}, {"key": "a"}]}
        assert output_ports(cfg) == ["b", "a", "passthrough"]

    def test_malformed_entries_skipped(self):
        cfg = {"evaluators": [5, {"mapping": []}]}
        assert input_refs(cfg) == []
        assert output_ports(cfg) == ["passthrough"]


@pytest.mark.unit
class TestEvalConfig:
    def test_extracts_params_and_pass_threshold_only(self):
        assert eval_config(
            {"params": {"k": 3}, "pass_threshold": 0.5, "model": "m", "name": "x"}
        ) == {"params": {"k": 3}, "pass_threshold": 0.5}

    def test_empty_spec_returns_none(self):
        assert eval_config({}) is None

    def test_empty_params_and_null_threshold_return_none(self):
        assert eval_config({"params": {}, "pass_threshold": None}) is None

    def test_zero_pass_threshold_is_kept(self):
        assert eval_config({"pass_threshold": 0}) == {"pass_threshold": 0}


def _tmpl(
    config: dict[str, Any],
    *,
    choice_scores: dict[str, float] | None = None,
    output_type_normalized: str | None = None,
    pass_threshold: float | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        config=config,
        choice_scores=choice_scores,
        output_type_normalized=output_type_normalized,
        pass_threshold=pass_threshold,
    )


@pytest.mark.unit
class TestNodeOutput:
    def test_pass_fail_strings(self):
        template = _tmpl(
            {"eval_type_id": "CustomPromptEvaluator", "output": "Pass/Fail"}
        )
        assert node_output("Passed", template) is True
        assert node_output("Failed", template) is False

    def test_deterministic_pass_fail_returns_choice_object(self):
        template = _tmpl(
            {"eval_type_id": "DeterministicEvaluator", "output": "Pass/Fail"}
        )
        assert node_output("Yes", template) == {"choice": "Yes"}

    def test_choices_dict_preserved(self):
        template = _tmpl({"output": "choices"})
        payload = {"score": 1.0, "choice": "Good"}
        assert node_output(payload, template) == payload

    def test_choices_list_wrapped(self):
        template = _tmpl({"output": "choices"})
        assert node_output(["a", "b"], template) == {"choices": ["a", "b"]}

    def test_score_values(self):
        template = _tmpl({"output": "score"})
        assert node_output(0.25, template) == 0.25
        assert node_output("0.4", template) == 0.4
        assert node_output(float("nan"), template) is None

    def test_reason_kind(self):
        template = _tmpl({"output": "reason"})
        assert node_output("ok", template) == "ok"

    def test_none(self):
        template = _tmpl({"output": "score"})
        assert node_output(None, template) is None


@pytest.mark.unit
class TestPortValue:
    def test_legacy_pass_fail(self):
        template = _tmpl(
            {"eval_type_id": "CustomPromptEvaluator", "output": "Pass/Fail"},
            output_type_normalized=None,
        )
        assert port_value("Failed", "r", template, None, None) == {
            "output": False,
            "reason": "r",
            "passed": False,
        }

    def test_score_threshold_and_override(self):
        template = _tmpl(
            {"output": "score"},
            output_type_normalized="percentage",
            pass_threshold=0.7,
        )
        assert port_value(0.6, "r", template, None, None)["passed"] is False
        assert (
            port_value(0.6, "r", template, None, {"pass_threshold": 0.5})["passed"]
            is True
        )

    def test_version_threshold(self):
        template = _tmpl(
            {"output": "score"},
            output_type_normalized="percentage",
            pass_threshold=0.5,
        )
        version = SimpleNamespace(pass_threshold=0.9)
        assert port_value(0.8, "r", template, version, None)["passed"] is False

    def test_choices_with_choice_scores(self):
        template = _tmpl(
            {"output": "choices"},
            choice_scores={"Good": 1.0, "Bad": 0.0},
            output_type_normalized="deterministic",
        )
        result = port_value({"score": 1.0, "choice": "Good"}, "r", template, None, None)
        assert result["passed"] is True

    def test_category_without_choice_scores_has_none_passed(self):
        template = _tmpl(
            {"output": "choices"},
            choice_scores=None,
            output_type_normalized="deterministic",
        )
        assert port_value("Good", "r", template, None, None)["passed"] is None


@pytest.mark.django_db
class TestResolveEvaluators:
    def test_own_org_template_resolves_default_version(
        self, organization, workspace, user_eval_template
    ):
        cfg = {"evaluators": [_spec(user_eval_template)]}
        resolved, errors = resolve_evaluators(
            cfg, organization.id, workspace.id, strict=True
        )
        assert errors == []
        assert len(resolved) == 1
        assert resolved[0].version is not None
        assert resolved[0].version.version_number == 2

    def test_pinned_version_resolves(self, organization, workspace, user_eval_template):
        cfg = {"evaluators": [_spec(user_eval_template, version_number=1)]}
        resolved, errors = resolve_evaluators(
            cfg, organization.id, workspace.id, strict=True
        )
        assert errors == []
        assert resolved[0].version is not None
        assert resolved[0].version.version_number == 1

    def test_deleted_pinned_version_not_found(
        self, organization, workspace, user_eval_template
    ):
        EvalTemplateVersion.objects.filter(
            eval_template=user_eval_template, version_number=1
        ).update(deleted=True)
        cfg = {"evaluators": [_spec(user_eval_template, version_number=1)]}
        _, errors = resolve_evaluators(cfg, organization.id, workspace.id, strict=True)
        assert any("version 1 not found" in err for err in errors)

    def test_other_org_version_not_visible(
        self, organization, workspace, system_eval_template
    ):
        other_org = Organization.objects.create(name="Other Version Org")
        EvalTemplateVersion.objects.create_version(
            system_eval_template, organization=other_org
        )
        pinned_cfg = {
            "evaluators": [
                _spec(
                    system_eval_template,
                    mapping={"output": "answer"},
                    version_number=1,
                )
            ]
        }
        _, errors = resolve_evaluators(
            pinned_cfg, organization.id, workspace.id, strict=True
        )
        assert any("version 1 not found" in err for err in errors)

        unpinned_cfg = {
            "evaluators": [_spec(system_eval_template, mapping={"output": "answer"})]
        }
        resolved, errors = resolve_evaluators(
            unpinned_cfg, organization.id, workspace.id, strict=True
        )
        assert errors == []
        assert resolved[0].version is None

    def test_system_template_resolves_without_version(
        self, organization, workspace, system_eval_template
    ):
        cfg = {
            "evaluators": [_spec(system_eval_template, mapping={"output": "answer"})]
        }
        resolved, errors = resolve_evaluators(
            cfg, organization.id, workspace.id, strict=True
        )
        assert errors == []
        assert resolved[0].template.id == system_eval_template.id
        assert resolved[0].version is None

    def test_foreign_template_not_found(
        self, organization, workspace, foreign_eval_template
    ):
        cfg = {"evaluators": [_spec(foreign_eval_template)]}
        _, errors = resolve_evaluators(cfg, organization.id, workspace.id, strict=True)
        assert any("eval template not found" in err for err in errors)

    def test_other_workspace_template_not_found(
        self, organization, workspace, other_workspace_eval_template
    ):
        cfg = {"evaluators": [_spec(other_workspace_eval_template)]}
        _, errors = resolve_evaluators(cfg, organization.id, workspace.id, strict=True)
        assert any("eval template not found" in err for err in errors)

    def test_org_bound_default_owner_from_other_org_not_found(
        self, organization, workspace
    ):
        other_org = Organization.objects.create(name="Default Owner Foreign Org")
        template = EvalTemplate.no_workspace_objects.create(
            name="ap_node_default_owner",
            organization=other_org,
            config={
                "eval_type_id": "CustomPromptEvaluator",
                "required_keys": ["output"],
                "output": "score",
            },
        )
        cfg = {"evaluators": [_spec(template, mapping={"output": "answer"})]}
        _, errors = resolve_evaluators(cfg, organization.id, workspace.id, strict=True)
        assert any("eval template not found" in err for err in errors)

    def test_own_org_default_owner_template_visible(self, organization, workspace):
        template = EvalTemplate.no_workspace_objects.create(
            name="ap_node_default_owner_own",
            organization=organization,
            config={
                "eval_type_id": "CustomPromptEvaluator",
                "required_keys": ["output"],
                "output": "score",
            },
        )
        cfg = {"evaluators": [_spec(template, mapping={"output": "answer"})]}
        resolved, errors = resolve_evaluators(
            cfg, organization.id, workspace.id, strict=True
        )
        assert errors == []
        assert resolved[0].template.id == template.id

    def test_unknown_and_foreign_errors_match(
        self, organization, workspace, foreign_eval_template
    ):
        random_id = str(uuid.uuid4())
        _, unknown_errors = resolve_evaluators(
            {
                "evaluators": [
                    {
                        "key": "quality",
                        "eval_template_id": random_id,
                        "mapping": {"input": "question", "output": "LLM.response"},
                    }
                ]
            },
            organization.id,
            workspace.id,
            strict=True,
        )
        _, foreign_errors = resolve_evaluators(
            {"evaluators": [_spec(foreign_eval_template)]},
            organization.id,
            workspace.id,
            strict=True,
        )
        norm_unknown = [e.replace(random_id, "X") for e in unknown_errors]
        norm_foreign = [
            e.replace(str(foreign_eval_template.id), "X") for e in foreign_errors
        ]
        assert norm_unknown == norm_foreign

    def test_null_workspace_org_template_visible(
        self, organization, workspace, user_eval_template
    ):
        assert user_eval_template.workspace is None
        cfg = {"evaluators": [_spec(user_eval_template)]}
        resolved, errors = resolve_evaluators(
            cfg, organization.id, workspace.id, strict=True
        )
        assert errors == []
        assert len(resolved) == 1

    def test_no_organization_sees_system_only(
        self, user_eval_template, system_eval_template
    ):
        _, org_errors = resolve_evaluators(
            {"evaluators": [_spec(user_eval_template)]},
            None,
            None,
            strict=True,
        )
        assert any("eval template not found" in err for err in org_errors)

        resolved, sys_errors = resolve_evaluators(
            {"evaluators": [_spec(system_eval_template, mapping={"output": "answer"})]},
            None,
            None,
            strict=True,
        )
        assert sys_errors == []
        assert len(resolved) == 1

    def test_composite_refused(self, organization, workspace):
        composite = EvalTemplate.no_workspace_objects.create(
            name="ap-node-composite",
            template_type="composite",
            owner=OwnerChoices.USER.value,
            organization=organization,
            config={},
        )
        _, errors = resolve_evaluators(
            {"evaluators": [_spec(composite, mapping={})]},
            organization.id,
            workspace.id,
            strict=False,
        )
        assert any("composite evals are not supported" in err for err in errors)

    def test_undeclared_mapping_key_refused(
        self, organization, workspace, user_eval_template
    ):
        cfg = {"evaluators": [_spec(user_eval_template, mapping={"call_type": "x"})]}
        _, errors = resolve_evaluators(cfg, organization.id, workspace.id, strict=False)
        assert any(
            "mapping key 'call_type' is not an input of this eval" in err
            for err in errors
        )

    def test_draft_allows_unmapped_required(
        self, organization, workspace, user_eval_template
    ):
        cfg = {"evaluators": [_spec(user_eval_template, mapping={"input": "question"})]}
        _, draft_errors = resolve_evaluators(
            cfg, organization.id, workspace.id, strict=False
        )
        assert draft_errors == []

        _, strict_errors = resolve_evaluators(
            cfg, organization.id, workspace.id, strict=True
        )
        assert any(
            "required input 'output' is not mapped" in err for err in strict_errors
        )

    def test_params_refused_without_schema(
        self, organization, workspace, user_eval_template
    ):
        cfg = {"evaluators": [_spec(user_eval_template, params={"kb_id": "x"})]}
        _, errors = resolve_evaluators(cfg, organization.id, workspace.id, strict=False)
        assert any("this eval takes no params" in err for err in errors)

    def test_params_checked_against_schema(
        self, organization, workspace, params_eval_template
    ):
        template = params_eval_template
        _, unknown_errors = resolve_evaluators(
            {
                "evaluators": [
                    _spec(template, mapping={"output": "answer"}, params={"z": 1})
                ]
            },
            organization.id,
            workspace.id,
            strict=False,
        )
        assert any("params: unknown z" in err for err in unknown_errors)

        _, bound_errors = resolve_evaluators(
            {
                "evaluators": [
                    _spec(template, mapping={"output": "answer"}, params={"k": 0})
                ]
            },
            organization.id,
            workspace.id,
            strict=True,
        )
        assert any("k must be >= 1" in err for err in bound_errors)

        _, ok_errors = resolve_evaluators(
            {
                "evaluators": [
                    _spec(template, mapping={"output": "answer"}, params={"k": 3})
                ]
            },
            organization.id,
            workspace.id,
            strict=True,
        )
        assert ok_errors == []

    def test_returns_spec_by_reference(
        self, organization, workspace, user_eval_template
    ):
        cfg = {"evaluators": [_spec(user_eval_template)]}
        resolved, errors = resolve_evaluators(
            cfg, organization.id, workspace.id, strict=True
        )
        assert errors == []
        assert resolved[0].spec is cfg["evaluators"][0]
