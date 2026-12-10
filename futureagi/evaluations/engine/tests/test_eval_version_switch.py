"""Tests for building evaluators from their saved version behind a rollout switch."""

from __future__ import annotations

import ast
import fnmatch
import json
import os
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest
from django.apps import apps
from django.db import OperationalError, connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from structlog.testing import capture_logs

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from evaluations.engine import instance as instance_module
from evaluations.engine.instance import create_eval_instance, resolve_version
from evaluations.engine.runner import EvalRequest, run_eval
from model_hub.models.choices import OwnerChoices, SourceChoices, StatusType
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.services.eval_template_as_of import (
    COMPOSITE,
    GRADED_FIELDS,
    TemplateCopyNotSaveable,
    template_as_of_version,
)
from model_hub.views.eval_runner import EvaluationRunner
from model_hub.views.utils import evals as evals_module
from model_hub.views.utils.evals import run_eval_func
from tfc.constants.api_calls import APICallStatusChoices
from tfc.constants.roles import OrganizationRoles
from tfc.settings.runtime_setting_specs import (
    RUNTIME_NUMERIC_SETTING_SPECS,
    load_numeric_settings,
)

SETTING_NAME = "EVAL_BUILD_FROM_VERSION_ENABLED"
_WRITE_PREFIXES = ("INSERT", "UPDATE", "DELETE")


class _CapturingEvaluator:
    cost = {"total_cost": 0}
    token_usage = {}

    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def run(self, **kwargs):
        self.run_kwargs = kwargs
        return SimpleNamespace(
            eval_results=[
                {
                    "data": "Yes",
                    "failure": False,
                    "reason": "ok",
                    "runtime": 0.01,
                    "model": self.kwargs.get("model", "turing_large"),
                    "metrics": None,
                    "metadata": None,
                }
            ]
        )


def _write_queries(captured) -> list[str]:
    return [
        q["sql"]
        for q in captured.captured_queries
        if q["sql"].lstrip().upper().startswith(_WRITE_PREFIXES)
    ]


def _make_org_ws_user(prefix: str = "ver-switch"):
    tag = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"{prefix}-org-{tag}")
    user = User.objects.create_user(
        email=f"{prefix}-{tag}@example.invalid",
        password="testpassword123",
        name=f"{prefix} tester",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    workspace = Workspace.objects.create(
        name=f"{prefix}-ws-{tag}",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    return org, workspace, user


def _make_template_with_current_version():
    org, workspace, user = _make_org_ws_user("resolve-ver")
    config = {
        "eval_type_id": "AgentEvaluator",
        "output": "choices",
        "required_keys": ["agent_prompt"],
        "rule_prompt": "Answer Yes or No.",
        "agent_mode": "quick",
    }
    template = EvalTemplate.no_workspace_objects.create(
        name=f"resolve-version-test-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="agent",
        config=config,
        criteria="Answer Yes or No.",
        choices=["Yes", "No"],
        choice_scores={"Yes": 1.0, "No": 0.0},
        model="turing_large",
        visible_ui=True,
    )
    version = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        prompt_messages=[{"role": "system", "content": "Answer Yes or No."}],
        config_snapshot=config,
        criteria="Answer Yes or No.",
        model="gpt-4o",
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    return org, workspace, user, template, version


def _make_diverged_llm_template():
    org, workspace, user = _make_org_ws_user("diverged-llm")
    row_config = {
        "eval_type_id": "CustomPromptEvaluator",
        "output": "choices",
        "required_keys": ["input"],
        "rule_prompt": "ROW prompt {{input}}",
        "model": "gpt-4o-mini",
        "check_internet": True,
    }
    template = EvalTemplate.no_workspace_objects.create(
        name=f"diverged-llm-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config=dict(row_config),
        criteria="ROW prompt {{input}}",
        model="gpt-4o-mini",
        pass_threshold=0.9,
        choices=["RowA", "RowB"],
        choice_scores={"RowA": 1.0, "RowB": 0.0},
        multi_choice=True,
        visible_ui=True,
    )
    v1_config = {
        "eval_type_id": "CustomPromptEvaluator",
        "output": "choices",
        "required_keys": ["input"],
        "rule_prompt": "V1 prompt {{input}}",
        "model": "turing_large",
        "check_internet": False,
    }
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        prompt_messages=[
            {"role": "system", "name": "eval_prompt", "content": "V1 prompt {{input}}"}
        ],
        config_snapshot=dict(v1_config),
        criteria="V1 prompt {{input}}",
        model="turing_large",
        pass_threshold=0.35,
        choices=["Yes", "No"],
        choice_scores={"Yes": 0.8, "No": 0.2},
        multi_choice=False,
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    return org, workspace, user, template, v1


def _fail_version_reads():
    table = f'"{EvalTemplateVersion._meta.db_table}"'

    def wrapper(execute, sql, params, many, context):
        if table in sql:
            raise OperationalError("synthetic version lookup outage")
        return execute(sql, params, many, context)

    return connection.execute_wrapper(wrapper)


def _patch_run_eval_func_side_effects(monkeypatch, captured_configs):
    def _fake_log_and_deduct(organization, api_call_type, config=None, **_kw):
        captured_configs.append(
            {"api_call_type": api_call_type, "config": dict(config or {})}
        )
        return SimpleNamespace(
            log_id="log-switch-001",
            config=json.dumps(config or {}, default=str),
            status=APICallStatusChoices.PROCESSING.value,
            input_token_count=0,
            save=MagicMock(),
        )

    monkeypatch.setattr(
        evals_module,
        "log_and_deduct_cost_for_api_request",
        _fake_log_and_deduct,
    )
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *_a, **_kw: SimpleNamespace(allowed=True),
    )
    monkeypatch.setattr(
        "model_hub.services.ground_truth_service.GroundTruthService.inject_context",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        "model_hub.services.ground_truth_service.GroundTruthService.resolve_preview_examples",
        lambda *_a, **_kw: [],
    )
    monkeypatch.setattr(
        "evaluations.engine.params._get_few_shot_examples",
        lambda *_a, **_kw: [],
    )
    monkeypatch.setattr(
        "model_hub.views.eval_runner.EvaluationRunner._feedback_examples",
        lambda *_a, **_kw: [],
    )


# =============================================================================
# 1. Rollout setting, single helper, startup log, and isolation guards
# =============================================================================


class TestVersionSwitchSettingAndHelper:
    @pytest.mark.parametrize("raw, expected", [(None, 0), ("", 0), ("0", 0), ("1", 1)])
    def test_runtime_setting_defaults_off_and_parses_bounds(self, raw, expected):
        values = load_numeric_settings(
            RUNTIME_NUMERIC_SETTING_SPECS, source={SETTING_NAME: raw}
        )
        assert values[SETTING_NAME] == expected

    @pytest.mark.parametrize("raw", ["true", "false", "invalid", "-1", "2", 0.5])
    def test_runtime_setting_rejects_invalid_values(self, raw):
        with pytest.raises(ValueError, match=SETTING_NAME):
            load_numeric_settings(
                RUNTIME_NUMERIC_SETTING_SPECS, source={SETTING_NAME: raw}
            )

    def test_helper_fails_closed_when_setting_missing(self):
        from evaluations.engine import version_switch

        with patch.object(version_switch, "settings", SimpleNamespace()):
            assert version_switch.build_from_version_enabled() is False

    def test_helper_tracks_setting_without_caching(self):
        from evaluations.engine.version_switch import build_from_version_enabled

        with override_settings(**{SETTING_NAME: 0}):
            assert build_from_version_enabled() is False
            with override_settings(**{SETTING_NAME: 1}):
                assert build_from_version_enabled() is True
            assert build_from_version_enabled() is False

    @pytest.mark.parametrize("enabled, expected_state", [(0, "off"), (1, "on")])
    def test_startup_logs_one_line_with_switch_state(self, enabled, expected_state):
        from evaluations.engine.version_switch import log_eval_version_switch_state

        with override_settings(**{SETTING_NAME: enabled}), capture_logs() as records:
            result = log_eval_version_switch_state()

        assert result is bool(enabled)
        matches = [
            r for r in records if r.get("event") == "eval_build_from_version_startup"
        ]
        assert len(matches) == 1
        assert matches[0]["setting"] == SETTING_NAME
        assert matches[0]["enabled"] is bool(enabled)
        assert matches[0]["state"] == expected_state

    @pytest.mark.parametrize("enabled, expected_state", [(0, "off"), (1, "on")])
    def test_model_hub_app_ready_emits_startup_switch_log(
        self, enabled, expected_state
    ):
        with (
            override_settings(**{SETTING_NAME: enabled}),
            patch("model_hub.apps.guarded_management_command", return_value=None),
            capture_logs() as records,
        ):
            apps.get_app_config("model_hub").ready()

        matches = [
            r for r in records if r.get("event") == "eval_build_from_version_startup"
        ]
        assert len(matches) == 1
        assert matches[0]["setting"] == SETTING_NAME
        assert matches[0]["enabled"] is bool(enabled)
        assert matches[0]["state"] == expected_state


# The uv environment and its cache sit inside futureagi/ but hold no repo code.
_NOT_SOURCE_DIRS = frozenset({".venv", ".uv-cache", ".git", "node_modules"})


def _source_files(root: Path, pattern: str) -> list[Path]:
    found = []
    for directory, subdirectories, files in os.walk(root):
        subdirectories[:] = [d for d in subdirectories if d not in _NOT_SOURCE_DIRS]
        found.extend(Path(directory, name) for name in fnmatch.filter(files, pattern))
    return found


def _resolve_import_from_module(node: ast.ImportFrom, rel_path: Path) -> str | None:
    if node.level == 0:
        return node.module
    package_parts = (
        list(rel_path.parent.parts)
        if rel_path.name == "__init__.py"
        else list(rel_path.with_suffix("").parts[:-1])
    )
    up = node.level - 1
    if up > len(package_parts):
        return None
    base_parts = package_parts[: len(package_parts) - up] if up else package_parts
    if node.module:
        base_parts = [*base_parts, *node.module.split(".")]
    return ".".join(base_parts)


def _file_reads_setting_directly(text: str, rel_path: Path) -> bool:
    if SETTING_NAME in text:
        return True
    try:
        tree = ast.parse(text, filename=str(rel_path))
    except SyntaxError:
        return False
    vs_aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "evaluations.engine.version_switch":
                    vs_aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom):
            resolved_module = _resolve_import_from_module(node, rel_path)
            if resolved_module == "evaluations.engine.version_switch":
                imported = {alias.name for alias in node.names}
                if "SETTING_NAME" in imported or "*" in imported:
                    return True
            elif resolved_module == "evaluations.engine":
                for alias in node.names:
                    if alias.name == "version_switch":
                        vs_aliases.add(alias.asname or alias.name)
    if not vs_aliases:
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "SETTING_NAME":
            if isinstance(node.value, ast.Name) and node.value.id in vs_aliases:
                return True
            if (
                isinstance(node.value, ast.Attribute)
                and node.value.attr == "version_switch"
                and "evaluations.engine.version_switch" in vs_aliases
            ):
                return True
    return False


def _collect_protected_switch_free_paths(futureagi_root: Path) -> list[Path]:
    required_paths = [
        futureagi_root / "model_hub" / "services" / "eval_version_drift_report.py",
        futureagi_root
        / "model_hub"
        / "management"
        / "commands"
        / "report_eval_version_drift.py",
    ]
    for required_path in required_paths:
        assert required_path.is_file(), (
            f"Expected drift report file to exist: {required_path}"
        )
    alignment_patterns = (
        "*eval_version_alignment*.py",
        "*align_eval_versions*.py",
    )
    protected = list(required_paths)
    seen = set(protected)
    for pattern in alignment_patterns:
        for matched in sorted(_source_files(futureagi_root, pattern)):
            if "tests" in matched.parts or matched.name.startswith("test_"):
                continue
            if matched not in seen:
                protected.append(matched)
                seen.add(matched)
    return protected


class TestVersionSwitchGuardHelpers:
    @pytest.mark.parametrize(
        "rel_path, source",
        [
            (
                Path("evaluations/engine/runner.py"),
                "from . import version_switch as vs\nX = vs.SETTING_NAME\n",
            ),
            (
                Path("evaluations/engine/runner.py"),
                "from .version_switch import SETTING_NAME\n",
            ),
            (
                Path("evaluations/engine/sub/helper.py"),
                "from ..version_switch import *\n",
            ),
            (
                Path("evaluations/other.py"),
                "from .engine import version_switch as vs\nX = vs.SETTING_NAME\n",
            ),
        ],
    )
    def test_stray_reader_guard_catches_relative_imports_of_version_switch(
        self, rel_path, source
    ):
        assert _file_reads_setting_directly(source, rel_path) is True
        assert (
            _file_reads_setting_directly(
                "from .version_switch import build_from_version_enabled\n",
                Path("evaluations/engine/runner.py"),
            )
            is False
        )

    def test_switch_free_guard_auto_discovers_alignment_pass_files(self, tmp_path):
        drift_service = (
            tmp_path / "model_hub" / "services" / "eval_version_drift_report.py"
        )
        drift_cmd = (
            tmp_path
            / "model_hub"
            / "management"
            / "commands"
            / "report_eval_version_drift.py"
        )
        align_service = (
            tmp_path / "model_hub" / "services" / "eval_version_alignment_pass.py"
        )
        align_cmd = (
            tmp_path
            / "model_hub"
            / "management"
            / "commands"
            / "align_eval_versions.py"
        )
        align_test = (
            tmp_path / "model_hub" / "tests" / "test_eval_version_alignment_pass.py"
        )
        for p in (drift_service, drift_cmd, align_service, align_cmd, align_test):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("# clean\n", encoding="utf-8")

        collected = _collect_protected_switch_free_paths(tmp_path)
        assert drift_service in collected
        assert drift_cmd in collected
        assert align_service in collected
        assert align_cmd in collected
        assert align_test not in collected


class TestVersionSwitchSourceGuard:
    def test_no_production_caller_reads_setting_directly_and_report_never_reads_it(
        self,
    ):
        futureagi_root = Path(__file__).resolve().parents[3]
        allowed_direct_refs = {
            futureagi_root / "tfc" / "settings" / "runtime_setting_specs.py",
            futureagi_root / "evaluations" / "engine" / "version_switch.py",
        }
        stray_readers = []
        for path in _source_files(futureagi_root, "*.py"):
            if "tests" in path.parts or path.name.startswith("test_"):
                continue
            if path in allowed_direct_refs:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            rel_path = path.relative_to(futureagi_root)
            if _file_reads_setting_directly(text, rel_path):
                stray_readers.append(str(rel_path))

        assert stray_readers == [], (
            f"Callers must ask build_from_version_enabled(), not read {SETTING_NAME} "
            f"directly or via SETTING_NAME: {stray_readers}"
        )

        # Drift report and alignment pass files must never consult the rollout
        # switch directly, by helper import, or via module reference.
        forbidden_tokens = (
            SETTING_NAME,
            "SETTING_NAME",
            "build_from_version_enabled",
            "version_switch",
        )
        protected_paths = _collect_protected_switch_free_paths(futureagi_root)
        for target_path in protected_paths:
            text = target_path.read_text(encoding="utf-8")
            for token in forbidden_tokens:
                assert token not in text, (
                    f"{target_path.relative_to(futureagi_root)} must not reference "
                    f"{token}"
                )
            tree = ast.parse(text, filename=str(target_path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert "version_switch" not in alias.name
                elif isinstance(node, ast.ImportFrom):
                    assert "version_switch" not in (node.module or "")
                    for alias in node.names:
                        assert alias.name not in forbidden_tokens


# =============================================================================
# 2. Resolver repair: returns saved versions, zero writes, loud failures
# =============================================================================


@pytest.mark.django_db
class TestResolveVersionRepair:
    @pytest.mark.parametrize("enabled", [0, 1])
    def test_resolve_version_returns_saved_current_version_with_zero_writes(
        self, enabled
    ):
        org, _ws, _user, template, version = _make_template_with_current_version()
        assert EvalTemplateVersion.objects.get_default(template) == version

        with (
            override_settings(**{SETTING_NAME: enabled}),
            CaptureQueriesContext(connection) as captured,
        ):
            resolved = resolve_version(template, organization=org)

        assert _write_queries(captured) == []
        assert resolved == version

    @pytest.mark.parametrize("enabled", [0, 1])
    def test_resolve_version_returns_explicit_version_number_with_zero_writes(
        self, enabled
    ):
        org, _ws, _user, template, version = _make_template_with_current_version()

        with (
            override_settings(**{SETTING_NAME: enabled}),
            CaptureQueriesContext(connection) as captured,
        ):
            resolved = resolve_version(
                template,
                version_number=version.version_number,
                organization=org,
            )

        assert _write_queries(captured) == []
        assert resolved == version

    def test_deleted_pin_falls_back_to_default_version(self):
        org, workspace, user, template, v1 = _make_template_with_current_version()
        v2 = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=template.config,
            criteria="V2 criteria",
            model="turing_flash",
            user=user,
            organization=org,
            workspace=workspace,
            make_default=True,
        )
        EvalTemplateVersion.all_objects.filter(id=v1.id).update(deleted=True)

        with CaptureQueriesContext(connection) as captured:
            resolved = resolve_version(
                template, version_number=v1.version_number, organization=org
            )

        assert _write_queries(captured) == []
        assert resolved == v2

    def test_missing_or_cross_org_version_number_fails_loudly(self):
        org, _ws, _user, template, v1 = _make_template_with_current_version()
        other_org = Organization.objects.create(name="Other tenant org")

        with pytest.raises(EvalTemplateVersion.DoesNotExist):
            resolve_version(template, version_number=999, organization=org)

        with pytest.raises(EvalTemplateVersion.DoesNotExist):
            resolve_version(
                template, version_number=v1.version_number, organization=other_org
            )

    @pytest.mark.parametrize("enabled", [0, 1])
    def test_database_error_propagates_loudly_never_silently_falls_back_to_row(
        self, monkeypatch, enabled
    ):
        org, workspace, _user, template, _v1 = _make_diverged_llm_template()
        monkeypatch.setattr(
            instance_module,
            "_get_credentials_and_model",
            lambda model, *_a, **_kw: ("sk-test", "openai", model),
        )

        with override_settings(**{SETTING_NAME: enabled}):
            with _fail_version_reads(), pytest.raises(OperationalError):
                resolve_version(template, organization=org)

            if enabled:
                with _fail_version_reads(), pytest.raises(OperationalError):
                    create_eval_instance(
                        _CapturingEvaluator,
                        template,
                        organization_id=str(org.id),
                        workspace_id=str(workspace.id),
                    )

                with (
                    patch(
                        "evaluations.engine.runner.get_eval_class",
                        return_value=_CapturingEvaluator,
                    ),
                    _fail_version_reads(),
                    pytest.raises(OperationalError),
                ):
                    run_eval(
                        EvalRequest(
                            eval_template=template,
                            inputs={"input": "hello"},
                            organization_id=str(org.id),
                            workspace_id=str(workspace.id),
                            skip_params_preparation=True,
                        )
                    )
            else:
                # Switch OFF never queries versions inside the engine.
                with _fail_version_reads():
                    built, _ = create_eval_instance(
                        _CapturingEvaluator,
                        template,
                        model=None,
                        organization_id=str(org.id),
                        workspace_id=str(workspace.id),
                    )
                assert built.kwargs["rule_prompt"] == "ROW prompt {{input}}"

                with (
                    patch(
                        "evaluations.engine.runner.get_eval_class",
                        return_value=_CapturingEvaluator,
                    ),
                    _fail_version_reads(),
                ):
                    result = run_eval(
                        EvalRequest(
                            eval_template=template,
                            inputs={"input": "hello"},
                            organization_id=str(org.id),
                            workspace_id=str(workspace.id),
                            skip_params_preparation=True,
                        )
                    )
                assert result.failure is False

            if enabled:
                with _fail_version_reads(), pytest.raises(OperationalError):
                    run_eval_func(
                        {"config": {}, "params": {}},
                        {"input": "hello"},
                        template,
                        org,
                        model="turing_large",
                        workspace=workspace,
                    )
            else:
                captured_logs = []
                _patch_run_eval_func_side_effects(monkeypatch, captured_logs)
                monkeypatch.setattr(
                    evals_module,
                    "CustomPromptEvaluator",
                    _CapturingEvaluator,
                    raising=False,
                )
                monkeypatch.setattr(
                    "evaluations.engine.registry.get_eval_class",
                    lambda _eval_id: _CapturingEvaluator,
                )
                with _fail_version_reads(), capture_logs() as records:
                    result = run_eval_func(
                        {"config": {}, "params": {}},
                        {"input": "hello"},
                        template,
                        org,
                        model="turing_large",
                        workspace=workspace,
                    )
                assert result is not None
                assert len(captured_logs) == 1
                assert "version_id" not in captured_logs[0]["config"]
                assert "version_number" not in captured_logs[0]["config"]
                assert any(
                    r.get("event") == "version_tracking_failed" and r.get("path")
                    for r in records
                )


# =============================================================================
# 3. Switch OFF vs ON: engine (ordinary + decision), run_eval, runner, evals
# =============================================================================


@pytest.mark.django_db
class TestEngineSwitchBehavior:
    def test_setting_off_skips_version_lookup_and_builds_from_live_row(
        self, monkeypatch
    ):
        org, workspace, _user, template, v1 = _make_diverged_llm_template()
        seen = []
        real_resolve = instance_module.resolve_version

        def spy_resolve(*args, **kwargs):
            res = real_resolve(*args, **kwargs)
            seen.append(res)
            return res

        monkeypatch.setattr(instance_module, "resolve_version", spy_resolve)
        monkeypatch.setattr(
            instance_module,
            "_get_credentials_and_model",
            lambda model, *_a, **_kw: ("sk-test", "openai", model),
        )

        with override_settings(**{SETTING_NAME: 0}):
            built, _ = create_eval_instance(
                _CapturingEvaluator,
                template,
                model=None,
                organization_id=str(org.id),
                workspace_id=str(workspace.id),
            )

        assert seen == []
        assert real_resolve(template, organization=org) == v1
        assert built.kwargs["rule_prompt"] == "ROW prompt {{input}}"
        assert built.kwargs["model"] == "gpt-4o-mini"
        assert built.kwargs["pass_threshold"] == 0.9
        assert built.kwargs["choice_scores"] == {"RowA": 1.0, "RowB": 0.0}
        assert built.kwargs["choices"] == ["RowA", "RowB"]
        assert built.kwargs["multi_choice"] is True
        assert built.kwargs["check_internet"] is True

    def test_setting_off_does_not_fail_when_given_foreign_version_number(
        self, monkeypatch
    ):
        org, workspace, _user, template, _v1 = _make_diverged_llm_template()
        seen = []
        real_resolve = instance_module.resolve_version

        def spy_resolve(*args, **kwargs):
            seen.append((args, kwargs))
            return real_resolve(*args, **kwargs)

        monkeypatch.setattr(instance_module, "resolve_version", spy_resolve)
        monkeypatch.setattr(
            instance_module,
            "_get_credentials_and_model",
            lambda model, *_a, **_kw: ("sk-test", "openai", model),
        )

        # Version 999 does not exist on this template; with switch OFF the
        # engine must skip version lookup and build cleanly from the live row.
        with override_settings(**{SETTING_NAME: 0}):
            built, _ = create_eval_instance(
                _CapturingEvaluator,
                template,
                model=None,
                version_number=999,
                organization_id=str(org.id),
                workspace_id=str(workspace.id),
            )
            with patch(
                "evaluations.engine.runner.get_eval_class",
                return_value=_CapturingEvaluator,
            ):
                result = run_eval(
                    EvalRequest(
                        eval_template=template,
                        inputs={"input": "hello"},
                        version_number=999,
                        organization_id=str(org.id),
                        workspace_id=str(workspace.id),
                        skip_params_preparation=True,
                    )
                )

        assert seen == []
        assert built.kwargs["rule_prompt"] == "ROW prompt {{input}}"
        assert built.kwargs["model"] == "gpt-4o-mini"
        assert result.failure is False

    def test_setting_on_builds_from_default_and_pinned_version_and_respects_working_copy(
        self, monkeypatch
    ):
        org, workspace, user, template, v1 = _make_diverged_llm_template()
        v2 = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot={
                "eval_type_id": "CustomPromptEvaluator",
                "output": "choices",
                "required_keys": ["input"],
                "rule_prompt": "V2 default prompt {{input}}",
                "model": "turing_flash",
                "check_internet": False,
            },
            criteria="V2 default prompt {{input}}",
            model="turing_flash",
            pass_threshold=0.65,
            choices=["Good", "Bad"],
            choice_scores={"Good": 1.0, "Bad": 0.0},
            multi_choice=False,
            user=user,
            organization=org,
            workspace=workspace,
            make_default=True,
        )
        monkeypatch.setattr(
            instance_module,
            "_get_credentials_and_model",
            lambda model, *_a, **_kw: ("sk-test", "openai", model),
        )

        with override_settings(**{SETTING_NAME: 1}):
            # Unpinned -> default (V2)
            default_inst, _ = create_eval_instance(
                _CapturingEvaluator,
                template,
                model=None,
                organization_id=str(org.id),
                workspace_id=str(workspace.id),
            )
            assert default_inst.kwargs["rule_prompt"] == "V2 default prompt {{input}}"
            assert default_inst.kwargs["model"] == "turing_flash"
            assert default_inst.kwargs["pass_threshold"] == 0.65
            assert default_inst.kwargs["choice_scores"] == {"Good": 1.0, "Bad": 0.0}
            assert default_inst.kwargs["choices"] == ["Good", "Bad"]
            assert default_inst.kwargs["multi_choice"] is False

            # Explicit pin -> V1
            pinned_inst, _ = create_eval_instance(
                _CapturingEvaluator,
                template,
                model=None,
                version_number=v1.version_number,
                organization_id=str(org.id),
                workspace_id=str(workspace.id),
            )
            assert pinned_inst.kwargs["rule_prompt"] == "V1 prompt {{input}}"
            assert pinned_inst.kwargs["model"] == "turing_large"
            assert pinned_inst.kwargs["pass_threshold"] == 0.35
            assert pinned_inst.kwargs["choice_scores"] == {"Yes": 0.8, "No": 0.2}

            # Working copy -> live row
            wc_inst, _ = create_eval_instance(
                _CapturingEvaluator,
                template,
                model=None,
                use_working_copy=True,
                organization_id=str(org.id),
                workspace_id=str(workspace.id),
            )
            assert wc_inst.kwargs["rule_prompt"] == "ROW prompt {{input}}"
            assert wc_inst.kwargs["model"] == "gpt-4o-mini"
            assert wc_inst.kwargs["pass_threshold"] == 0.9
            assert wc_inst.kwargs["choice_scores"] == {"RowA": 1.0, "RowB": 0.0}

        # Live row in memory and DB is untouched.
        assert template.criteria == "ROW prompt {{input}}"
        assert v2.version_number == 2

    def test_setting_on_builds_from_row_when_template_has_no_versions(
        self, monkeypatch
    ):
        org, workspace, _user = _make_org_ws_user("no-ver")
        template = EvalTemplate.no_workspace_objects.create(
            name="no-versions-template",
            organization=org,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            eval_type="llm",
            config={
                "eval_type_id": "CustomPromptEvaluator",
                "output": "Pass/Fail",
                "required_keys": ["input"],
                "rule_prompt": "Unversioned row {{input}}",
                "model": "turing_small",
            },
            criteria="Unversioned row {{input}}",
            model="turing_small",
            pass_threshold=0.4,
        )

        with override_settings(**{SETTING_NAME: 1}):
            built, _ = create_eval_instance(
                _CapturingEvaluator,
                template,
                model=None,
                organization_id=str(org.id),
                workspace_id=str(workspace.id),
            )

        assert built.kwargs["rule_prompt"] == "Unversioned row {{input}}"
        assert built.kwargs["model"] == "turing_small"
        assert built.kwargs["pass_threshold"] == 0.4

    def test_setting_on_run_eval_uses_version_for_class_params_and_formatting(
        self, monkeypatch
    ):
        org, workspace, _user, template, _v1 = _make_diverged_llm_template()
        # Row names AgentEvaluator; default V1 names CustomPromptEvaluator with
        # Yes=0.8 / No=0.2 choice_scores.
        template.config = {**template.config, "eval_type_id": "AgentEvaluator"}
        template.save(update_fields=["config"])

        looked_up_classes = []

        def fake_get_eval_class(eval_type_id):
            looked_up_classes.append(eval_type_id)
            return _CapturingEvaluator

        monkeypatch.setattr(
            "evaluations.engine.runner.get_eval_class", fake_get_eval_class
        )
        monkeypatch.setattr(
            "evaluations.engine.params._get_few_shot_examples",
            lambda *_a, **_kw: [],
        )

        with override_settings(**{SETTING_NAME: 1}):
            result = run_eval(
                EvalRequest(
                    eval_template=template,
                    inputs={"input": "hello"},
                    organization_id=str(org.id),
                    workspace_id=str(workspace.id),
                )
            )

        assert looked_up_classes == ["CustomPromptEvaluator"]
        assert result.value == {"score": 0.8, "choice": "Yes"}

    def test_template_as_of_version_is_idempotent_and_unsaveable(self):
        _org, _ws, _user, template, v1 = _make_diverged_llm_template()

        once = template_as_of_version(template, v1)
        twice = template_as_of_version(once, v1)

        for field in GRADED_FIELDS:
            assert getattr(twice, field) == getattr(once, field), field
        with pytest.raises(TemplateCopyNotSaveable):
            twice.save()
        with pytest.raises(TemplateCopyNotSaveable):
            twice.delete()

        # Composite copy stays the row unchanged and idempotent.
        composite = EvalTemplate.no_workspace_objects.create(
            name="composite-idempotent",
            organization=template.organization,
            workspace=template.workspace,
            owner=OwnerChoices.USER.value,
            template_type=COMPOSITE,
            config={"aggregation": "weighted_avg"},
        )
        comp_ver = EvalTemplateVersion.objects.create_version(
            eval_template=composite,
            config_snapshot={"children": ["c1"]},
            criteria="changed",
            make_default=True,
        )
        comp_once = template_as_of_version(composite, comp_ver)
        comp_twice = template_as_of_version(comp_once, comp_ver)
        assert comp_once.config == composite.config
        assert comp_twice.config == composite.config
        with pytest.raises(TemplateCopyNotSaveable):
            comp_twice.save()


# =============================================================================
# 4. Empty vs filled version.model equivalence + binding precedence invariance
# =============================================================================


@pytest.mark.django_db
class TestEmptyVsFilledVersionModelEquivalence:
    @pytest.mark.parametrize("with_binding_model", [False, True])
    def test_custom_prompt_empty_vs_filled_version_model_builds_same_evaluator(
        self, monkeypatch, with_binding_model
    ):
        org, workspace, user = _make_org_ws_user("model-eq-llm")
        row_config = {
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "Judge {{input}}",
            "model": "gpt-4o",
        }
        template = EvalTemplate.no_workspace_objects.create(
            name=f"model-eq-llm-{uuid.uuid4().hex[:8]}",
            organization=org,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            eval_type="llm",
            config=dict(row_config),
            criteria="Judge {{input}}",
            model="turing_large",
            pass_threshold=0.5,
        )
        version = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=dict(row_config),
            criteria="Judge {{input}}",
            model="",
            user=user,
            organization=org,
            workspace=workspace,
            make_default=True,
        )
        monkeypatch.setattr(
            instance_module,
            "_get_credentials_and_model",
            lambda model, *_a, **_kw: ("sk-test", "openai", model),
        )

        call_kwargs = {
            "organization_id": str(org.id),
            "workspace_id": str(workspace.id),
        }
        if with_binding_model:
            call_kwargs["model"] = "turing_flash"
            call_kwargs["runtime_config"] = {"run_config": {"model": "turing_flash"}}
        else:
            call_kwargs["model"] = None

        with override_settings(**{SETTING_NAME: 1}):
            unfilled, unfilled_criteria = create_eval_instance(
                _CapturingEvaluator, template, **call_kwargs
            )
            EvalTemplateVersion.all_objects.filter(id=version.id).update(
                model=template.model
            )
            filled, filled_criteria = create_eval_instance(
                _CapturingEvaluator, template, **call_kwargs
            )

        assert unfilled.kwargs == filled.kwargs
        assert unfilled_criteria == filled_criteria
        if with_binding_model:
            assert filled.kwargs["model"] == "turing_flash"
        else:
            assert filled.kwargs["model"] == "gpt-4o"

    @pytest.mark.parametrize("with_binding_model", [False, True])
    def test_user_futureagi_empty_version_model_uses_caller_model_not_row(
        self, with_binding_model
    ):
        org, workspace, user = _make_org_ws_user("model-eq-fi")
        row_config = {
            "eval_type_id": "DeterministicEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "custom_eval": True,
        }
        template = EvalTemplate.no_workspace_objects.create(
            name=f"model-eq-fi-{uuid.uuid4().hex[:8]}",
            organization=org,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            eval_type="llm",
            config=dict(row_config),
            criteria="Judge {{input}}",
            model="turing_small",
            pass_threshold=0.5,
        )
        version = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=dict(row_config),
            criteria="Judge {{input}}",
            model="",
            user=user,
            organization=org,
            workspace=workspace,
            make_default=True,
        )

        call_kwargs = {
            "organization_id": str(org.id),
            "workspace_id": str(workspace.id),
            "is_futureagi": True,
        }
        if with_binding_model:
            call_kwargs["model"] = "turing_flash"
            call_kwargs["runtime_config"] = {"run_config": {"model": "turing_flash"}}
        else:
            call_kwargs["model"] = "turing_large"

        with override_settings(**{SETTING_NAME: 1}):
            unfilled, unfilled_criteria = create_eval_instance(
                _CapturingEvaluator, template, **call_kwargs
            )
            EvalTemplateVersion.all_objects.filter(id=version.id).update(
                model=template.model
            )
            filled, filled_criteria = create_eval_instance(
                _CapturingEvaluator, template, **call_kwargs
            )

        assert unfilled_criteria == filled_criteria
        # Empty version.model counts as the version's own under switch=1, so the
        # caller model wins instead of inheriting the row's model; once filled,
        # the version's model wins.
        expected_unfilled_model = (
            "turing_flash" if with_binding_model else "turing_large"
        )
        assert unfilled.kwargs["model_type"] == expected_unfilled_model
        assert filled.kwargs["model_type"] == "turing_small"

    @pytest.mark.parametrize("enabled", [0, 1])
    def test_binding_settings_always_win_over_template_and_version(
        self, monkeypatch, enabled
    ):
        org, workspace, _user, template, _v1 = _make_diverged_llm_template()
        monkeypatch.setattr(
            instance_module,
            "_get_credentials_and_model",
            lambda model, *_a, **_kw: ("sk-test", "openai", model),
        )
        runtime_config = {
            "run_config": {
                "model": "turing_small",
                "pass_threshold": 0.42,
                "choice_scores": {"BindA": 1.0, "BindB": 0.0},
            }
        }

        with override_settings(**{SETTING_NAME: enabled}):
            built, _ = create_eval_instance(
                _CapturingEvaluator,
                template,
                model="turing_small",
                runtime_config=runtime_config,
                organization_id=str(org.id),
                workspace_id=str(workspace.id),
            )

        assert built.kwargs["model"] == "turing_small"
        assert built.kwargs["pass_threshold"] == 0.42
        assert built.kwargs["choice_scores"] == {"BindA": 1.0, "BindB": 0.0}

    @pytest.mark.requires_ee
    @pytest.mark.parametrize(
        "config_model, filled_version_model, with_binding_model",
        [
            ("gpt-4o", "jev-1.13.0", False),
            (None, "jev-1.13.0", False),
            ("jev-1.14.0", "jev-1.13.0", False),
            ("jev-1.14.0", "jev-1.13.0", True),
        ],
    )
    def test_decision_model_empty_vs_filled_version_model_builds_same_evaluator(
        self,
        monkeypatch,
        config_model,
        filled_version_model,
        with_binding_model,
    ):
        pytest.importorskip("ee.evals.llm.jev_evaluator.evaluator")
        from ee.evals.llm.jev_evaluator.evaluator import JevEvaluator

        org, workspace, user = _make_org_ws_user("model-eq-dec")
        row_config = {
            "eval_type_id": "CustomPromptEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input"],
            "rule_prompt": "Judge {{input}}",
        }
        if config_model is not None:
            row_config["model"] = config_model

        template = EvalTemplate.no_workspace_objects.create(
            name=f"model-eq-dec-{uuid.uuid4().hex[:8]}",
            organization=org,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            eval_type="llm",
            config=dict(row_config),
            criteria="Judge {{input}}",
            model=filled_version_model,
            pass_threshold=0.5,
        )
        version = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=dict(row_config),
            criteria="Judge {{input}}",
            model="",
            user=user,
            organization=org,
            workspace=workspace,
            make_default=True,
        )
        monkeypatch.setattr(
            instance_module,
            "_get_credentials_and_model",
            lambda model, *_a, **_kw: ("sk-test", "openai", model),
        )
        monkeypatch.setattr(
            instance_module,
            "_get_typesafe_api_key",
            lambda *_a, **_kw: "org-typesafe-key-test",
        )
        monkeypatch.setattr(
            "tfc.capabilities.service.check_or_raise", lambda *_, **__: None
        )

        call_kwargs = {
            "organization_id": str(org.id),
            "workspace_id": str(workspace.id),
        }
        if with_binding_model:
            call_kwargs["model"] = "jev-latest"
            call_kwargs["runtime_config"] = {"run_config": {"model": "jev-latest"}}
        else:
            call_kwargs["model"] = None

        with override_settings(**{SETTING_NAME: 1}):
            unfilled, unfilled_criteria = create_eval_instance(
                _CapturingEvaluator, template, **call_kwargs
            )
            EvalTemplateVersion.all_objects.filter(id=version.id).update(
                model=filled_version_model
            )
            filled, filled_criteria = create_eval_instance(
                _CapturingEvaluator, template, **call_kwargs
            )

        assert type(unfilled) is type(filled)
        assert unfilled_criteria == filled_criteria
        if with_binding_model:
            assert isinstance(filled, JevEvaluator)
            assert unfilled._model == filled._model == "jev-latest"
        elif config_model == "jev-1.14.0":
            assert isinstance(filled, JevEvaluator)
            assert unfilled._model == filled._model == "jev-1.14.0"
        else:
            assert isinstance(filled, _CapturingEvaluator)
            assert unfilled.kwargs == filled.kwargs


# =============================================================================
# 5. Dataset runner and run_eval_func with setting ON vs OFF
# =============================================================================


@pytest.mark.django_db
class TestRunnerAndRunEvalFuncSwitch:
    def test_dataset_runner_setting_on_uses_unsaveable_copy_for_build_and_scoring(
        self, monkeypatch
    ):
        org, workspace, user, template, v1 = _make_diverged_llm_template()
        # Newer default V2 so pinning to V1 must win over both V2 and the row.
        EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot={
                "eval_type_id": "CustomPromptEvaluator",
                "output": "choices",
                "required_keys": ["input"],
                "rule_prompt": "V2 default prompt {{input}}",
                "model": "turing_flash",
            },
            criteria="V2 default prompt {{input}}",
            model="turing_flash",
            pass_threshold=0.77,
            choices=["V2Yes"],
            choice_scores={"V2Yes": 1.0},
            user=user,
            organization=org,
            workspace=workspace,
            make_default=True,
        )
        dataset = Dataset.objects.create(
            name="switch-runner-ds", organization=org, workspace=workspace
        )
        metric = UserEvalMetric.objects.create(
            name="switch-runner-metric",
            dataset=dataset,
            organization=org,
            workspace=workspace,
            template=template,
            pinned_version=v1,
            config={"mapping": {}},
        )
        Column.objects.create(
            name="score",
            dataset=dataset,
            source=SourceChoices.EVALUATION.value,
            source_id=str(metric.id),
            data_type="text",
        )

        with override_settings(**{SETTING_NAME: 1}):
            runner = EvaluationRunner(
                user_eval_metric_id=metric.id, update_metric_status=False
            )
            runner.load_user_eval_metric()

            with pytest.raises(TemplateCopyNotSaveable):
                runner.eval_template.save()
            assert runner._get_effective_eval_config()["rule_prompt"] == (
                "V1 prompt {{input}}"
            )
            built = runner._create_eval_instance(
                config={}, eval_class=_CapturingEvaluator, model=None
            )
            assert built.kwargs["rule_prompt"] == "V1 prompt {{input}}"
            assert built.kwargs["model"] == "turing_large"
            assert built.kwargs["pass_threshold"] == 0.35
            assert built.kwargs["choice_scores"] == {"Yes": 0.8, "No": 0.2}

            formatted = runner.format_output({"output": "choices", "data": "Yes"})
            assert formatted == {"score": 0.8, "choice": "Yes"}

    def test_dataset_runner_deleted_pin_falls_back_to_default(self):
        org, workspace, user, template, v1 = _make_diverged_llm_template()
        v2 = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot={
                "eval_type_id": "CustomPromptEvaluator",
                "output": "choices",
                "required_keys": ["input"],
                "rule_prompt": "V2 fallback prompt {{input}}",
                "model": "turing_flash",
            },
            criteria="V2 fallback prompt {{input}}",
            model="turing_flash",
            pass_threshold=0.6,
            choices=["Yes", "No"],
            choice_scores={"Yes": 0.6, "No": 0.0},
            user=user,
            organization=org,
            workspace=workspace,
            make_default=True,
        )
        EvalTemplateVersion.all_objects.filter(id=v1.id).update(deleted=True)

        dataset = Dataset.objects.create(
            name="deleted-pin-ds", organization=org, workspace=workspace
        )
        metric = UserEvalMetric.objects.create(
            name="deleted-pin-metric",
            dataset=dataset,
            organization=org,
            workspace=workspace,
            template=template,
            pinned_version=v1,
            config={"mapping": {}},
        )
        Column.objects.create(
            name="score",
            dataset=dataset,
            source=SourceChoices.EVALUATION.value,
            source_id=str(metric.id),
            data_type="text",
        )

        with override_settings(**{SETTING_NAME: 1}):
            runner = EvaluationRunner(
                user_eval_metric_id=metric.id, update_metric_status=False
            )
            runner.load_user_eval_metric()
            built = runner._create_eval_instance(
                config={}, eval_class=_CapturingEvaluator, model=None
            )

        assert runner._resolved_version == v2
        assert built.kwargs["rule_prompt"] == "V2 fallback prompt {{input}}"
        assert built.kwargs["model"] == "turing_flash"

    @pytest.mark.parametrize("enabled", [0, 1])
    @pytest.mark.parametrize("pinned", [False, True])
    def test_dataset_runner_db_error_in_init_logged_when_off_and_raised_when_on(
        self, enabled, pinned
    ):
        org, workspace, _user, template, v1 = _make_diverged_llm_template()
        dataset = Dataset.objects.create(
            name="err-runner-ds", organization=org, workspace=workspace
        )
        metric = UserEvalMetric.objects.create(
            name="err-runner-metric",
            dataset=dataset,
            organization=org,
            workspace=workspace,
            template=template,
            pinned_version=v1 if pinned else None,
            config={"mapping": {}},
        )

        if enabled or pinned:
            # A pinned metric never runs without its pin, switch on or off.
            with (
                override_settings(**{SETTING_NAME: enabled}),
                _fail_version_reads(),
                pytest.raises(OperationalError),
            ):
                EvaluationRunner(
                    user_eval_metric_id=metric.id, update_metric_status=False
                )
        else:
            with (
                override_settings(**{SETTING_NAME: 0}),
                _fail_version_reads(),
                capture_logs() as records,
            ):
                runner = EvaluationRunner(
                    user_eval_metric_id=metric.id, update_metric_status=False
                )
            assert runner._resolved_version is None
            assert runner.version_number is None
            assert any(
                r.get("event") == "version_tracking_failed"
                and r.get("path")
                == "views.eval_runner.EvaluationRunner._initialize_eval_metric"
                for r in records
            )

    @pytest.mark.parametrize("pinned", [False, True])
    def test_dataset_runner_effective_config_outage_when_off(self, pinned):
        """A row runner is handed its version number, so the first version read
        is the config's. Unpinned runs on the live row; pinned fails."""
        org, workspace, _user, template, v1 = _make_diverged_llm_template()
        dataset = Dataset.objects.create(
            name="err-runner-load-ds", organization=org, workspace=workspace
        )
        metric = UserEvalMetric.objects.create(
            name="err-runner-load-metric",
            dataset=dataset,
            organization=org,
            workspace=workspace,
            template=template,
            pinned_version=v1 if pinned else None,
            config={"mapping": {}},
        )

        with (
            override_settings(**{SETTING_NAME: 0}),
            _fail_version_reads(),
            capture_logs() as records,
        ):
            runner = EvaluationRunner(
                user_eval_metric_id=metric.id,
                update_metric_status=False,
                version_number=v1.version_number,
            )
            if pinned:
                with pytest.raises(OperationalError):
                    runner.load_user_eval_metric()
            else:
                runner.load_user_eval_metric()
                effective_config = runner._get_effective_eval_config()

        events = [r.get("event") for r in records]
        if pinned:
            assert "effective_config_pinned_version_unreadable" in events
        else:
            assert effective_config["rule_prompt"] == template.config["rule_prompt"]
            assert "effective_config_version_resolution_failed" in events

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("pinned", [False, True])
    def test_dataset_runner_real_lock_timeout_on_the_version_table_when_off(
        self, pinned
    ):
        """The outage as Postgres raises it: another session holds the table."""
        org, workspace, _user, template, v1 = _make_diverged_llm_template()
        dataset = Dataset.objects.create(
            name="lock-runner-ds", organization=org, workspace=workspace
        )
        metric = UserEvalMetric.objects.create(
            name="lock-runner-metric",
            dataset=dataset,
            organization=org,
            workspace=workspace,
            template=template,
            pinned_version=v1 if pinned else None,
            config={"mapping": {}},
        )

        holder = connection.copy()
        try:
            holder.set_autocommit(False)
            with holder.cursor() as cursor:
                cursor.execute(
                    f'LOCK TABLE "{EvalTemplateVersion._meta.db_table}" '
                    "IN ACCESS EXCLUSIVE MODE"
                )
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '200ms'")
            with override_settings(**{SETTING_NAME: 0}):
                if pinned:
                    with pytest.raises(OperationalError, match="lock timeout"):
                        EvaluationRunner(user_eval_metric_id=metric.id)
                else:
                    runner = EvaluationRunner(user_eval_metric_id=metric.id)
                    assert runner.version_number is None
        finally:
            holder.rollback()
            holder.close()
            with connection.cursor() as cursor:
                cursor.execute("RESET lock_timeout")

        metric.refresh_from_db()
        # The unpinned run's status write lands after the failed read.
        assert (metric.status == StatusType.RUNNING.value) is (not pinned)

    def test_dataset_runner_keeps_pinned_version_join_when_on(self):
        from django.test.utils import CaptureQueriesContext

        org, workspace, _user, template, v1 = _make_diverged_llm_template()
        dataset = Dataset.objects.create(
            name="pin-join-runner-ds", organization=org, workspace=workspace
        )
        metric = UserEvalMetric.objects.create(
            name="pin-join-runner-metric",
            dataset=dataset,
            organization=org,
            workspace=workspace,
            template=template,
            pinned_version=v1,
            config={"mapping": {}},
        )
        version_table = f'"{EvalTemplateVersion._meta.db_table}"'

        with (
            override_settings(**{SETTING_NAME: 1}),
            CaptureQueriesContext(connection) as queries,
        ):
            runner = EvaluationRunner(
                user_eval_metric_id=metric.id, update_metric_status=False
            )

        assert runner._resolved_version == v1
        standalone_version_reads = [
            q["sql"] for q in queries if f"FROM {version_table}" in q["sql"]
        ]
        assert standalone_version_reads == []

    def test_run_eval_func_setting_on_uses_version_for_build_scoring_and_stamp(
        self, monkeypatch
    ):
        org, workspace, _user, template, v1 = _make_diverged_llm_template()
        captured_logs = []
        _patch_run_eval_func_side_effects(monkeypatch, captured_logs)
        created_instances = []

        class _RecordingEvaluator(_CapturingEvaluator):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                created_instances.append(self)

        monkeypatch.setattr(
            evals_module, "CustomPromptEvaluator", _RecordingEvaluator, raising=False
        )
        monkeypatch.setattr(
            "evaluations.engine.registry.get_eval_class",
            lambda _eval_id: _RecordingEvaluator,
        )

        with override_settings(**{SETTING_NAME: 1}):
            result = run_eval_func(
                {"config": {}, "params": {}},
                {"input": "hello"},
                template,
                org,
                model=None,
                workspace=workspace,
                source="eval_playground",
            )

        assert len(created_instances) == 1
        assert created_instances[0].kwargs["rule_prompt"] == "V1 prompt {{input}}"
        assert created_instances[0].kwargs["model"] == "turing_large"
        assert created_instances[0].kwargs["pass_threshold"] == 0.35
        assert result["output"] == {"score": 0.8, "choice": "Yes"}
        assert result["ran_working_copy"] is False
        assert len(captured_logs) == 1
        assert captured_logs[0]["config"]["version_id"] == str(v1.id)
        assert captured_logs[0]["config"]["version_number"] == v1.version_number

    def test_run_eval_func_working_copy_setting_on_uses_live_row_and_stamps_working_copy(
        self, monkeypatch
    ):
        org, workspace, _user, template, _v1 = _make_diverged_llm_template()
        captured_logs = []
        _patch_run_eval_func_side_effects(monkeypatch, captured_logs)
        created_instances = []

        class _RecordingEvaluator(_CapturingEvaluator):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                created_instances.append(self)

        monkeypatch.setattr(
            evals_module, "CustomPromptEvaluator", _RecordingEvaluator, raising=False
        )
        monkeypatch.setattr(
            "evaluations.engine.registry.get_eval_class",
            lambda _eval_id: _RecordingEvaluator,
        )
        monkeypatch.setattr(
            instance_module,
            "_get_credentials_and_model",
            lambda model, *_a, **_kw: ("sk-test", "openai", model),
        )

        with override_settings(**{SETTING_NAME: 1}):
            result = run_eval_func(
                {"config": {}, "params": {}},
                {"input": "hello"},
                template,
                org,
                model=None,
                workspace=workspace,
                source="eval_playground",
                use_working_copy=True,
            )

        assert len(created_instances) == 1
        assert created_instances[0].kwargs["rule_prompt"] == "ROW prompt {{input}}"
        assert created_instances[0].kwargs["model"] == "gpt-4o-mini"
        assert created_instances[0].kwargs["pass_threshold"] == 0.9
        assert result["ran_working_copy"] is True
        assert captured_logs[0]["config"]["working_copy"] is True
        assert captured_logs[0]["config"]["version_id"] is None
        assert captured_logs[0]["config"]["version_number"] is None


@pytest.mark.requires_ee
@pytest.mark.django_db
def test_decision_branch_setting_off_uses_no_resolved_version_even_when_resolver_returns_it(
    monkeypatch,
):
    pytest.importorskip("ee.evals.llm.jev_evaluator.evaluator")
    from ee.evals.llm.jev_evaluator.evaluator import JevEvaluator

    org, workspace, user = _make_org_ws_user("jev-off")
    row_config = {
        "eval_type_id": "CustomPromptEvaluator",
        "output": "Pass/Fail",
        "required_keys": ["input"],
        "rule_prompt": "ROW jev {{input}}",
        "model": "jev-latest",
    }
    template = EvalTemplate.no_workspace_objects.create(
        name=f"jev-off-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config=dict(row_config),
        criteria="ROW jev {{input}}",
        model="jev-latest",
        pass_threshold=0.5,
    )
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot={
            **row_config,
            "rule_prompt": "VERSION jev {{input}}",
            "model": "jev-1.13.0",
        },
        criteria="VERSION jev {{input}}",
        model="jev-1.13.0",
        pass_threshold=0.75,
        user=user,
        organization=org,
        workspace=workspace,
        make_default=True,
    )
    seen = []
    real_resolve = instance_module.resolve_version

    def spy_resolve(*args, **kwargs):
        res = real_resolve(*args, **kwargs)
        seen.append(res)
        return res

    monkeypatch.setattr(instance_module, "resolve_version", spy_resolve)

    with (
        override_settings(**{SETTING_NAME: 0}),
        patch(
            "evaluations.engine.instance._get_typesafe_api_key",
            return_value="org-typesafe-key-test",
        ),
        patch("tfc.capabilities.service.check_or_raise"),
    ):
        built, _ = create_eval_instance(
            Mock(),
            template,
            organization_id=str(org.id),
            workspace_id=str(workspace.id),
        )

    assert seen == []
    assert real_resolve(template, organization=org) == v1
    assert isinstance(built, JevEvaluator)
    assert built.rule_prompt == "ROW jev {{input}}"
    assert built._model == "jev-latest"
    assert built._pass_threshold == 0.5


@pytest.mark.django_db
@pytest.mark.parametrize("pinned", [False, True])
def test_draft_row_values_do_not_leak_through_empty_version_fields_when_switch_on(
    pinned,
):
    org, workspace, user = _make_org_ws_user("empty-ver-no-leak")

    llm_config = {
        "eval_type_id": "CustomPromptEvaluator",
        "output": "Pass/Fail",
        "required_keys": ["input"],
        "rule_prompt": "Judge {{input}}",
    }
    llm_template = EvalTemplate.no_workspace_objects.create(
        name=f"empty-ver-llm-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config=dict(llm_config),
        criteria="Judge {{input}}",
        model="turing_small",
        pass_threshold=0.91,
        choice_scores={"DraftYes": 1.0, "DraftNo": 0.0},
        choices=["DraftYes", "DraftNo"],
        multi_choice=True,
        output_type_normalized="deterministic",
        visible_ui=True,
    )
    llm_v1 = EvalTemplateVersion.objects.create_version(
        eval_template=llm_template,
        config_snapshot=dict(llm_config),
        criteria="Judge {{input}}",
        model="",
        pass_threshold=None,
        choice_scores=None,
        choices=None,
        multi_choice=None,
        output_type_normalized=None,
        user=user,
        organization=org,
        workspace=workspace,
        make_default=not pinned,
    )
    if pinned:
        EvalTemplateVersion.objects.create_version(
            eval_template=llm_template,
            config_snapshot=dict(llm_config),
            criteria="V2 {{input}}",
            model="turing_flash",
            pass_threshold=0.88,
            choice_scores={"V2Yes": 1.0},
            choices=["V2Yes"],
            multi_choice=True,
            output_type_normalized="deterministic",
            user=user,
            organization=org,
            workspace=workspace,
            make_default=True,
        )

    det_config = {
        "eval_type_id": "DeterministicEvaluator",
        "output": "Pass/Fail",
        "required_keys": ["input"],
        "custom_eval": True,
    }
    det_template = EvalTemplate.no_workspace_objects.create(
        name=f"empty-ver-det-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config=dict(det_config),
        criteria="Judge {{input}}",
        model="turing_small",
        pass_threshold=0.91,
        choice_scores={"DraftYes": 1.0, "DraftNo": 0.0},
        choices=["DraftYes", "DraftNo"],
        multi_choice=True,
        output_type_normalized="deterministic",
        visible_ui=True,
    )
    det_v1 = EvalTemplateVersion.objects.create_version(
        eval_template=det_template,
        config_snapshot=dict(det_config),
        criteria="Judge {{input}}",
        model="",
        pass_threshold=None,
        choice_scores=None,
        choices=None,
        multi_choice=None,
        output_type_normalized=None,
        user=user,
        organization=org,
        workspace=workspace,
        make_default=not pinned,
    )
    if pinned:
        EvalTemplateVersion.objects.create_version(
            eval_template=det_template,
            config_snapshot=dict(det_config),
            criteria="V2 {{input}}",
            model="turing_flash",
            pass_threshold=0.88,
            choice_scores={"V2Yes": 1.0},
            choices=["V2Yes"],
            multi_choice=True,
            output_type_normalized="deterministic",
            user=user,
            organization=org,
            workspace=workspace,
            make_default=True,
        )

    with override_settings(**{SETTING_NAME: 1}):
        llm_built, _ = create_eval_instance(
            _CapturingEvaluator,
            llm_template,
            model="turing_large",
            organization_id=str(org.id),
            workspace_id=str(workspace.id),
            version_number=llm_v1.version_number if pinned else None,
        )
        det_built, _ = create_eval_instance(
            _CapturingEvaluator,
            det_template,
            model="turing_large",
            is_futureagi=True,
            organization_id=str(org.id),
            workspace_id=str(workspace.id),
            version_number=det_v1.version_number if pinned else None,
        )

    assert llm_built.kwargs["pass_threshold"] == 0.5
    assert llm_built.kwargs["choice_scores"] is None
    assert llm_built.kwargs["choices"] == []
    assert llm_built.kwargs["multi_choice"] is False

    assert det_built.kwargs["model_type"] == "turing_large"
    assert det_built.kwargs["choices"] is None
    assert det_built.kwargs["multi_choice"] is None
    assert det_built.kwargs["pass_threshold"] == 0.5
