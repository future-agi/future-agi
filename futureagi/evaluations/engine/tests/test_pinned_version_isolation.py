"""Unit tests proving pinned runs ignore later template edits and carry an explicit/auto pin marker."""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

from evaluations.engine import instance as engine

ROOT = Path(__file__).resolve().parents[3]


def _stub_module(monkeypatch, name: str, **members):
    module = ModuleType(name)
    module.__dict__.update(members)
    monkeypatch.setitem(sys.modules, name, module)
    return module


def _ast_method(rel_path: str, class_name: str | None, func_name: str, namespace: dict):
    path = ROOT / rel_path
    tree = ast.parse(path.read_text())
    body = tree.body
    if class_name:
        body = next(
            node
            for node in body
            if isinstance(node, ast.ClassDef) and node.name == class_name
        ).body
    fn = next(
        node
        for node in body
        if isinstance(node, ast.FunctionDef) and node.name == func_name
    )
    fn.decorator_list = []
    exec(compile(ast.Module(body=[fn], type_ignores=[]), str(path), "exec"), namespace)
    return namespace[func_name]


@pytest.fixture
def engine_env(monkeypatch):
    org = SimpleNamespace(id="org-1")
    workspace = SimpleNamespace(id="ws-1")
    choices = SimpleNamespace(
        TURING_LARGE=SimpleNamespace(value="turing_large"),
        TURING_SMALL=SimpleNamespace(value="turing_small"),
        TURING_FLASH=SimpleNamespace(value="turing_flash"),
        PROTECT=SimpleNamespace(value="protect"),
        PROTECT_FLASH=SimpleNamespace(value="protect_flash"),
    )
    _stub_module(monkeypatch, "model_hub.models.choices", ModelChoices=choices)
    _stub_module(
        monkeypatch,
        "accounts.models.organization",
        Organization=SimpleNamespace(
            objects=SimpleNamespace(
                filter=lambda **kwargs: SimpleNamespace(first=lambda: org)
            )
        ),
    )
    _stub_module(
        monkeypatch,
        "model_hub.utils.function_eval_params",
        has_function_params_schema=lambda cfg: False,
        normalize_eval_runtime_config=lambda cfg, runtime: {"params": runtime or {}},
    )
    _stub_module(
        monkeypatch,
        "model_hub.utils.prompt_migration",
        prompt_messages_to_flat_config=lambda msgs: {},
    )
    _stub_module(
        monkeypatch,
        "model_hub.utils.few_shot_examples",
        expand_static_few_shot_examples=lambda examples, **kwargs: list(examples or []),
    )
    _stub_module(
        monkeypatch,
        "model_hub.services.model_route",
        is_managed_route_binding=lambda cred: False,
    )
    _stub_module(
        monkeypatch,
        "model_hub.utils.llm_providers",
        get_provider_for_model=lambda model, *args: f"provider-for-{model}",
    )
    _stub_module(
        monkeypatch,
        "tfc.ee_gates",
        is_jev_model=lambda model: False,
    )
    _stub_module(
        monkeypatch,
        "agentic_eval.core_evals.fi_evals.eval_type",
        is_function_eval=lambda name: False,
    )
    _stub_module(
        monkeypatch,
        "agentic_eval.core_evals.fi_evals.function.internal_service_code",
        refuse_internal_service_code=lambda code: None,
    )
    _stub_module(
        monkeypatch,
        "agentic_eval.core_evals.fi_utils.custom_code_pause",
        refuse_paused_template_code=lambda tpl, code: None,
    )
    monkeypatch.setattr(engine, "builds_llm_judge", lambda cls: False)
    monkeypatch.setattr(
        engine, "_get_api_key", lambda model, *args, **kwargs: f"key-for-{model}"
    )

    class Built:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    return SimpleNamespace(org=org, workspace=workspace, Built=Built)


class TestPinnedVersionIgnoresLaterTemplateEdits:
    def test_pinned_llm_judge_ignores_later_template_edits(
        self, engine_env, monkeypatch
    ):
        v1_snapshot = {
            "eval_type_id": "CustomPromptEvaluator",
            "model": "turing_small",
            "provider": "turing",
            "output": "choices",
            "rule_prompt": "V1 rubric for {{output}}",
            "system_prompt": "V1 system",
            "check_internet": False,
            "template_format": "mustache",
            "choices": ["Yes", "No"],
            "choice_scores": {"Yes": 1.0, "No": 0.0},
            "multi_choice": False,
            "messages": [{"role": "user", "content": "V1 turn"}],
            "few_shot_examples": [{"input": "v1", "output": "Yes"}],
        }
        v1 = SimpleNamespace(
            id="ver-1",
            version_number=1,
            model="turing_small",
            criteria="V1 rubric for {{output}}",
            pass_threshold=0.6,
            choice_scores={"Yes": 1.0, "No": 0.0},
            output_type_normalized="deterministic",
            prompt_messages=[],
            config_snapshot=dict(v1_snapshot),
            deleted=False,
        )
        # Live template edited AFTER V1 was saved.
        template = SimpleNamespace(
            id="tpl-llm-1",
            name="pinned-llm",
            owner="user",
            eval_type="llm",
            organization=engine_env.org,
            workspace=engine_env.workspace,
            model="turing_large",
            criteria="V2 edited rubric for {{output}}",
            pass_threshold=0.95,
            choices=["A", "B", "C"],
            choice_scores={"A": 1.0, "B": 0.5, "C": 0.0},
            multi_choice=True,
            config={
                "eval_type_id": "CustomPromptEvaluator",
                "model": "turing_large",
                "provider": "turing",
                "output": "choices",
                "rule_prompt": "V2 edited rubric for {{output}}",
                "system_prompt": "V2 edited system",
                "check_internet": True,
                "template_format": "fstring",
                "choices": ["A", "B", "C"],
                "choice_scores": {"A": 1.0, "B": 0.5, "C": 0.0},
                "multi_choice": True,
                "messages": [{"role": "user", "content": "V2 turn"}],
                "few_shot_examples": [{"input": "v2", "output": "A"}],
            },
        )
        monkeypatch.setattr(
            engine,
            "resolve_version",
            lambda tpl, num, org=None: v1 if num == 1 else None,
        )

        pinned, _ = engine.create_eval_instance(
            eval_class=engine_env.Built,
            eval_template=template,
            config={},
            model="turing_large",
            organization_id="org-1",
            version_number=1,
        )
        assert pinned.kwargs["model"] == "turing_small"
        assert pinned.kwargs["rule_prompt"] == "V1 rubric for {{output}}"
        assert pinned.kwargs["system_prompt"] == "V1 system"
        assert pinned.kwargs["check_internet"] is False
        assert pinned.kwargs["template_format"] == "mustache"
        assert pinned.kwargs["choices"] == ["Yes", "No"]
        assert pinned.kwargs["choice_scores"] == {"Yes": 1.0, "No": 0.0}
        assert pinned.kwargs["multi_choice"] is False
        assert pinned.kwargs["pass_threshold"] == 0.6
        assert pinned.kwargs["messages"] == [{"role": "user", "content": "V1 turn"}]
        assert pinned.kwargs["few_shot_examples"] == [{"input": "v1", "output": "Yes"}]

        # Unpinned run still sees the live template edits.
        unpinned, _ = engine.create_eval_instance(
            eval_class=engine_env.Built,
            eval_template=template,
            config={},
            model="turing_large",
            organization_id="org-1",
            version_number=None,
        )
        assert unpinned.kwargs["model"] == "turing_large"
        assert unpinned.kwargs["check_internet"] is True
        assert unpinned.kwargs["template_format"] == "fstring"
        assert unpinned.kwargs["choices"] == ["A", "B", "C"]
        assert unpinned.kwargs["pass_threshold"] == 0.95

    def test_pinned_agent_evaluator_ignores_later_template_edits(
        self, engine_env, monkeypatch
    ):
        v1_snapshot = {
            "eval_type_id": "AgentEvaluator",
            "model": "turing_flash",
            "output": "Pass/Fail",
            "rule_prompt": "V1 agent instructions",
            "agent_mode": "agent",
            "tools": {"web_search": True},
            "knowledge_base_id": "kb-v1",
            "knowledge_bases": ["kb-v1"],
            "data_injection": {"variables_only": True},
            "summary": {"type": "concise"},
            "check_internet": False,
            "reverse_output": False,
            "template_format": "mustache",
            "multi_choice": False,
        }
        v1 = SimpleNamespace(
            id="ver-agent-1",
            version_number=1,
            model="turing_flash",
            criteria="V1 agent instructions",
            pass_threshold=0.55,
            choice_scores=None,
            output_type_normalized="pass_fail",
            prompt_messages=[],
            config_snapshot=dict(v1_snapshot),
            deleted=False,
        )
        template = SimpleNamespace(
            id="tpl-agent-1",
            name="pinned-agent",
            owner="user",
            eval_type="agent",
            organization=engine_env.org,
            workspace=engine_env.workspace,
            model="turing_large",
            criteria="V2 edited agent instructions",
            pass_threshold=0.9,
            choices=["Pass", "Fail"],
            choice_scores={"Pass": 1.0, "Fail": 0.0},
            multi_choice=True,
            config={
                "eval_type_id": "AgentEvaluator",
                "model": "turing_large",
                "output": "choices",
                "rule_prompt": "V2 edited agent instructions",
                "agent_mode": "react",
                "tools": {"code_exec": True},
                "knowledge_base_id": "kb-v2",
                "knowledge_bases": ["kb-v2"],
                "data_injection": {"trace_context": True},
                "summary": {"type": "detailed"},
                "check_internet": True,
                "reverse_output": True,
                "template_format": "fstring",
                "multi_choice": True,
            },
        )
        monkeypatch.setattr(
            engine,
            "resolve_version",
            lambda tpl, num, org=None: v1 if num == 1 else None,
        )

        pinned, _ = engine.create_eval_instance(
            eval_class=engine_env.Built,
            eval_template=template,
            config={},
            model="turing_large",
            organization_id="org-1",
            version_number=1,
        )
        assert pinned.kwargs["model"] == "turing_flash"
        assert pinned.kwargs["rule_prompt"] == "V1 agent instructions"
        assert pinned.kwargs["agent_mode"] == "agent"
        assert pinned.kwargs["tools"] == {"web_search": True}
        assert pinned.kwargs["knowledge_base_id"] == "kb-v1"
        assert pinned.kwargs["knowledge_bases"] == ["kb-v1"]
        assert pinned.kwargs["data_injection"] == {"variables_only": True}
        assert pinned.kwargs["summary"] == {"type": "concise"}
        assert pinned.kwargs["check_internet"] is False
        assert pinned.kwargs["reverse_output"] is False
        assert pinned.kwargs["template_format"] == "mustache"
        assert pinned.kwargs["output_type"] == "Pass/Fail"
        assert pinned.kwargs["pass_threshold"] == 0.55

    def test_pinned_code_evaluator_ignores_later_template_code_edits(
        self, engine_env, monkeypatch
    ):
        v1 = SimpleNamespace(
            id="ver-code-1",
            version_number=1,
            model="",
            criteria="",
            pass_threshold=0.5,
            choice_scores=None,
            output_type_normalized=None,
            prompt_messages=[],
            config_snapshot={
                "eval_type_id": "CustomCodeEval",
                "code": "def evaluate(output): return 1.0",
                "language": "python",
            },
            deleted=False,
        )
        template = SimpleNamespace(
            id="tpl-code-1",
            name="pinned-code",
            owner="user",
            eval_type="code",
            organization=engine_env.org,
            workspace=engine_env.workspace,
            model="",
            criteria="",
            pass_threshold=0.5,
            choices=[],
            choice_scores=None,
            multi_choice=False,
            config={
                "eval_type_id": "CustomCodeEval",
                "code": "function evaluate(output) { return 0; }",
                "language": "javascript",
            },
        )
        monkeypatch.setattr(
            engine,
            "resolve_version",
            lambda tpl, num, org=None: v1 if num == 1 else None,
        )

        pinned, _ = engine.create_eval_instance(
            eval_class=engine_env.Built,
            eval_template=template,
            config={},
            organization_id="org-1",
            version_number=1,
        )
        assert pinned.kwargs["code"] == "def evaluate(output): return 1.0"
        assert pinned.kwargs["stored_language"] == "python"

    def test_eval_runner_effective_config_does_not_leak_later_template_keys(self):
        method = _ast_method(
            "model_hub/views/eval_runner.py",
            "EvaluationRunner",
            "_get_effective_eval_config",
            {"logger": Mock()},
        )
        v1 = SimpleNamespace(
            id="ver-1",
            version_number=1,
            deleted=False,
            config_snapshot={
                "eval_type_id": "CustomPromptEvaluator",
                "rule_prompt": "V1 prompt",
            },
        )
        runner = SimpleNamespace(
            eval_template=SimpleNamespace(
                id="tpl-1",
                config={
                    "eval_type_id": "CustomPromptEvaluator",
                    "rule_prompt": "V2 prompt",
                    "later_template_only_key": "should-not-leak",
                },
            ),
            _resolved_version=v1,
            version_number=1,
            user_eval_metric=SimpleNamespace(
                pinned_version_id="ver-1", pinned_version=v1
            ),
            _runs_version=lambda ver: ver is v1,
        )
        effective = method(runner)
        assert effective == {
            "eval_type_id": "CustomPromptEvaluator",
            "rule_prompt": "V1 prompt",
        }
        assert "later_template_only_key" not in effective


class TestExplicitVsAutoPinMarker:
    def test_mark_and_read_explicit_vs_auto_pin_source(self):
        assert engine.PIN_SOURCE_KEY == "pin_source"
        assert engine.PIN_SOURCE_EXPLICIT == "explicit"
        assert engine.PIN_SOURCE_AUTO == "auto"

        base = {"mapping": {"output": "col-1"}}
        explicit_cfg = engine.mark_pin_source(base, engine.PIN_SOURCE_EXPLICIT)
        assert explicit_cfg["pin_source"] == "explicit"
        assert "pin_source" not in base

        auto_cfg = engine.mark_pin_source(base, engine.PIN_SOURCE_AUTO)
        assert auto_cfg["pin_source"] == "auto"

        cleared_cfg = engine.mark_pin_source(explicit_cfg, None)
        assert "pin_source" not in cleared_cfg

        with pytest.raises(ValueError):
            engine.mark_pin_source(base, "bogus")

        v1 = SimpleNamespace(id="ver-1", version_number=1, deleted=False)
        deleted_v1 = SimpleNamespace(id="ver-1", version_number=1, deleted=True)

        explicit_metric = SimpleNamespace(
            pinned_version_id="ver-1", pinned_version=v1, config=explicit_cfg
        )
        auto_metric = SimpleNamespace(
            pinned_version_id="ver-1", pinned_version=v1, config=auto_cfg
        )
        unpinned_metric = SimpleNamespace(
            pinned_version_id=None, pinned_version=None, config=explicit_cfg
        )
        deleted_pin_metric = SimpleNamespace(
            pinned_version_id="ver-1", pinned_version=deleted_v1, config=explicit_cfg
        )

        assert engine.pin_source_for_metric(explicit_metric) == "explicit"
        assert engine.pin_source_for_metric(auto_metric) == "auto"
        assert engine.pin_source_for_metric(unpinned_metric) is None
        assert engine.pin_source_for_metric(deleted_pin_metric) is None

        assert engine.resolve_pin_metadata(explicit_metric) == {
            "pinned_version_id": "ver-1",
            "version_number": 1,
            "pin_source": "explicit",
        }
        assert engine.resolve_pin_metadata(auto_metric) == {
            "pinned_version_id": "ver-1",
            "version_number": 1,
            "pin_source": "auto",
        }
        assert engine.resolve_pin_metadata(unpinned_metric) == {
            "pinned_version_id": None,
            "version_number": None,
            "pin_source": None,
        }

    def test_experiment_pinned_config_marks_explicit_and_clears_on_unpin(self):
        pin_unset = object()
        pinned_config_fn = _ast_method(
            "model_hub/services/experiment_eval_pins.py",
            None,
            "pinned_config",
            {
                "PIN_UNSET": pin_unset,
                "PIN_SOURCE_EXPLICIT": engine.PIN_SOURCE_EXPLICIT,
                "mark_pin_source": engine.mark_pin_source,
            },
        )
        ver = SimpleNamespace(id="ver-2", version_number=2)

        pinned = pinned_config_fn({"mapping": {"a": "b"}}, ver)
        assert pinned["version_pin"] == "v2"
        assert pinned["pin_source"] == "explicit"

        cleared = pinned_config_fn(pinned, None)
        assert "pin_source" not in cleared

        untouched = pinned_config_fn({"mapping": {"a": "b"}}, pin_unset)
        assert untouched == {"mapping": {"a": "b"}}

    def test_maybe_pin_new_version_marks_auto_pin_source(self, monkeypatch):
        created_ver = SimpleNamespace(
            id="ver-auto-2", version_number=2, config_snapshot={}, deleted=False
        )
        fake_etv = SimpleNamespace(
            objects=SimpleNamespace(create_version=Mock(return_value=created_ver))
        )
        _stub_module(
            monkeypatch,
            "model_hub.models.choices",
            OwnerChoices=SimpleNamespace(USER=SimpleNamespace(value="user")),
        )
        _stub_module(
            monkeypatch,
            "model_hub.services.jury_versions",
            snapshot_jury=lambda tpl, snap: snap,
        )
        maybe_pin = _ast_method(
            "model_hub/services/eval_version_pinning.py",
            None,
            "maybe_pin_new_version",
            {
                "json": __import__("json"),
                "EvalTemplateVersion": fake_etv,
                "sync_required_keys_from_prompt": lambda snap, mapping=None: None,
                "config_to_prompt_messages": lambda snap, **kwargs: [],
                "PIN_SOURCE_AUTO": engine.PIN_SOURCE_AUTO,
                "mark_pin_source": engine.mark_pin_source,
            },
        )
        tpl = SimpleNamespace(
            id="tpl-1",
            owner="user",
            template_type="single",
            config={"rule_prompt": "old", "model": "turing_small"},
            criteria="old",
            model="turing_small",
        )
        metric = SimpleNamespace(
            template=tpl,
            model="turing_small",
            pinned_version=None,
            pinned_version_id=None,
            config={"mapping": {"output": "col-1"}},
        )
        ver = maybe_pin(
            metric,
            {"config": {"config": {"rule_prompt": "edited in binding"}}},
            user=None,
            organization=None,
            workspace=None,
        )
        assert ver is created_ver
        assert metric.pinned_version is created_ver
        assert metric.config["pin_source"] == "auto"


class TestRuntimeConfigVersionPinResolution:
    """E735-5: tasks and simulations persist version_pin in JSON config without a DB FK."""

    def test_version_number_from_runtime_config_parses_explicit_pins(self):
        assert engine.version_number_from_runtime_config({"version_pin": "v1"}) == 1
        assert (
            engine.version_number_from_runtime_config(
                {"run_config": {"version_pin": "V3"}}
            )
            == 3
        )
        assert (
            engine.version_number_from_runtime_config(
                {"version_pin": "v1", "run_config": {"version_pin": "v2"}}
            )
            == 2
        )
        assert engine.version_number_from_runtime_config({"version_pin": 4}) == 4
        assert (
            engine.version_number_from_runtime_config({"version_pin": "latest"}) is None
        )
        assert engine.version_number_from_runtime_config({"version_pin": ""}) is None
        assert engine.version_number_from_runtime_config({}) is None
        assert engine.version_number_from_runtime_config(None) is None

    def test_create_eval_instance_resolves_runtime_config_version_pin(
        self, engine_env, monkeypatch
    ):
        v1 = SimpleNamespace(
            id="ver-task-1",
            version_number=1,
            model="turing_small",
            criteria="V1 task rubric {{output}}",
            pass_threshold=0.7,
            choice_scores=None,
            output_type_normalized="pass_fail",
            prompt_messages=[],
            config_snapshot={
                "eval_type_id": "CustomPromptEvaluator",
                "model": "turing_small",
                "rule_prompt": "V1 task rubric {{output}}",
                "output": "Pass/Fail",
                "template_format": "mustache",
            },
            deleted=False,
        )
        template = SimpleNamespace(
            id="tpl-task-1",
            name="task-groundedness",
            owner="user",
            organization=None,
            workspace=None,
            criteria="V2 live rubric {{output}}",
            pass_threshold=0.9,
            choices=None,
            choice_scores=None,
            config={
                "eval_type_id": "CustomPromptEvaluator",
                "model": "turing_large",
                "rule_prompt": "V2 live rubric {{output}}",
                "output": "Pass/Fail",
                "template_format": "mustache",
            },
        )
        monkeypatch.setattr(
            engine,
            "resolve_version",
            lambda tpl, num, org=None: v1 if num == 1 else None,
        )

        # Task / simulation config carries version_pin in config.run_config with version_number=None.
        pinned, _ = engine.create_eval_instance(
            eval_class=engine_env.Built,
            eval_template=template,
            config={},
            model="turing_large",
            runtime_config={"run_config": {"version_pin": "v1"}},
            organization_id="org-1",
            version_number=None,
        )
        assert pinned.kwargs["model"] == "turing_small"
        assert pinned.kwargs["rule_prompt"] == "V1 task rubric {{output}}"
        assert pinned.kwargs["pass_threshold"] == 0.7

        # Previewing the live template ignores runtime_config version_pin.
        live, _ = engine.create_eval_instance(
            eval_class=engine_env.Built,
            eval_template=template,
            config={},
            model="turing_large",
            runtime_config={"run_config": {"version_pin": "v1"}},
            organization_id="org-1",
            version_number=None,
            preview_current_definition=True,
        )
        assert live.kwargs["model"] == "turing_large"
        assert live.kwargs["pass_threshold"] == 0.9
