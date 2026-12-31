"""URL cleaning for call_context in code-eval params and pinned child configs.

Covers two eval-run paths:
- Code eval ``config["params"]`` carrying a ``call_context`` value: URLs are
  cleaned before evaluator setup, usage logging, and ``**kwargs`` injection,
  and ``params["call_context"]`` is merged before server-resolved auto-context
  kwargs so it never replaces a server-built ``call_context``.
- Composite child pinned version ``config_snapshot`` (and link ``config``)
  carrying ``call_context`` directly or under nested ``mapping`` / ``config`` /
  ``params`` / ``configuration`` dicts: URLs are cleaned before overlaying onto
  the child's runtime config without mutating stored snapshots or touching
  non-``call_context`` entries or a kept named simulation call's context.
"""

from __future__ import annotations

import copy
import json
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from rest_framework import status

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    EvalTemplateVersion,
)
from model_hub.tests.test_eval_playground_call_recording_gate import RECORDING_URL
from model_hub.utils import eval_call_context_cleaning
from model_hub.utils.composite_execution import resolve_child_binding
from model_hub.utils.eval_call_context_cleaning import (
    clean_idless_call_context,
    without_call_context_urls,
)
from model_hub.views.utils import evals as evals_module
from simulate.tests.test_call_recording_read_paths import _own, _voice_run
from tfc.constants.api_calls import APICallStatusChoices
from tfc.tests.sign_in import password_sign_in

pytestmark = pytest.mark.django_db

CODE_SOURCE = "def evaluate(output, expected, **_kw):\n    return output == expected\n"
KEY_URL = "https://recordings.example.test/key-in-context.wav"
OTHER_URL = "https://other.example.test/from-params.wav"
DOCS_URL = "https://docs.example.test/reference.html"


class _CapturedEvalRun:
    """Records evaluator inputs, runtime configs, and logged source configs."""

    def __init__(self) -> None:
        self.runtime_configs: list[Any] = []
        self.run_kwargs: list[dict[str, Any]] = []
        self.logged_configs: list[dict[str, Any]] = []


@pytest.fixture
def capture_eval_run(monkeypatch: pytest.MonkeyPatch) -> _CapturedEvalRun:
    """Stand in only at evaluator instantiation and usage-billing boundaries."""
    captured = _CapturedEvalRun()

    class _FakeEvaluator:
        cost: dict[str, Any] = {}
        token_usage: dict[str, Any] = {}

        def run(self, **run_kwargs: Any) -> SimpleNamespace:
            captured.run_kwargs.append(copy.deepcopy(run_kwargs))
            return SimpleNamespace(
                eval_results=[
                    {
                        "data": True,
                        "failure": False,
                        "reason": "matched",
                        "runtime": 1,
                        "model": "",
                        "metrics": [],
                        "metadata": {},
                    }
                ]
            )

    def _fake_create_eval_instance(
        self: Any,
        config: Any,
        eval_class: Any = None,
        model: Any = None,
        kb_id: Any = None,
        runtime_config: Any = None,
    ) -> _FakeEvaluator:
        captured.runtime_configs.append(copy.deepcopy(runtime_config))
        return _FakeEvaluator()

    def _fake_log_and_deduct(
        organization: Any,
        api_call_type: Any,
        config: dict[str, Any] | None = None,
        **_kwargs: Any,
    ) -> SimpleNamespace:
        recorded = copy.deepcopy(config or {})
        captured.logged_configs.append(recorded)
        return SimpleNamespace(
            log_id=str(uuid.uuid4()),
            config=json.dumps(recorded, default=str),
            status=APICallStatusChoices.PROCESSING.value,
            input_token_count=0,
            save=lambda *_args, **_kw: None,
        )

    monkeypatch.setattr(
        "model_hub.views.utils.evals.EvaluationRunner._create_eval_instance",
        _fake_create_eval_instance,
    )
    monkeypatch.setattr(
        evals_module,
        "log_and_deduct_cost_for_api_request",
        _fake_log_and_deduct,
    )
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *_args, **_kwargs: SimpleNamespace(allowed=True),
    )
    return captured


def _code_eval_template(organization: Any, workspace: Any) -> EvalTemplate:
    return EvalTemplate.no_workspace_objects.create(
        name=f"code-params-cleaning-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="code",
        config={
            "code": CODE_SOURCE,
            "output": "Pass/Fail",
            "eval_type_id": "CustomCodeEval",
            "required_keys": ["output", "expected"],
        },
        visible_ui=True,
        output_type_normalized="pass_fail",
        pass_threshold=0.5,
    )


def _linked_call(organization: Any, workspace: Any, level: str) -> Any:
    run_test, _, (call,) = _voice_run(organization, workspace)
    _own(run_test, level, organization, workspace)
    return call


def _pinned_composite(
    user: Any,
    organization: Any,
    workspace: Any,
    snapshot_extras: dict[str, Any],
    *,
    link_config: dict[str, Any] | None = None,
) -> tuple[EvalTemplate, EvalTemplateVersion, CompositeEvalChild]:
    child = _code_eval_template(organization, workspace)
    snapshot = {
        "code": CODE_SOURCE,
        "output": "Pass/Fail",
        "eval_type_id": "CustomCodeEval",
        "required_keys": ["output", "expected"],
        **snapshot_extras,
    }
    version = EvalTemplateVersion.objects.create_version(
        eval_template=child,
        config_snapshot=snapshot,
        criteria="",
        model="",
        user=user,
        organization=organization,
        workspace=workspace,
    )
    parent = EvalTemplate.no_workspace_objects.create(
        name=f"pinned-composite-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        template_type="composite",
        aggregation_enabled=True,
        aggregation_function="weighted_avg",
        config={},
        visible_ui=True,
    )
    link = CompositeEvalChild.objects.create(
        parent=parent,
        child=child,
        order=0,
        weight=1.0,
        pinned_version=version,
        config=link_config,
    )
    return parent, version, link


def test_code_eval_params_call_context_urls_are_cleaned_via_eval_playground(
    user: Any,
    organization: Any,
    workspace: Any,
    capture_eval_run: _CapturedEvalRun,
) -> None:
    """Code eval params.call_context has URLs stripped before run and usage log."""
    template = _code_eval_template(organization, workspace)
    client = password_sign_in(user, workspace)

    response = client.post(
        "/model-hub/eval-playground/",
        {
            "template_id": str(template.id),
            "model": "",
            "mapping": {"output": "same", "expected": "same"},
            "config": {
                "params": {
                    "call_context": {
                        "recording_url": RECORDING_URL,
                        KEY_URL: "heard",
                        "summary": "table for two",
                    },
                    "min_words": 5,
                }
            },
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    assert len(capture_eval_run.run_kwargs) == 1
    run_kwargs = capture_eval_run.run_kwargs[0]
    assert run_kwargs["call_context"] == {
        "recording_url": "",
        "summary": "table for two",
    }
    assert run_kwargs["min_words"] == 5
    assert "://" not in json.dumps(run_kwargs["call_context"])

    runtime_config = capture_eval_run.runtime_configs[0]
    assert runtime_config["params"]["call_context"] == {
        "recording_url": "",
        "summary": "table for two",
    }
    assert "://" not in json.dumps(runtime_config["params"]["call_context"])

    logged = capture_eval_run.logged_configs[0]
    assert logged["params"]["call_context"] == {
        "recording_url": "",
        "summary": "table for two",
    }
    assert "://" not in json.dumps(logged["params"]["call_context"])


@pytest.mark.parametrize(
    ("level", "keeps_recording"),
    [("traces", False), ("full", True)],
    ids=["traces-no-recording", "full-keeps-recording"],
)
def test_code_eval_params_cannot_replace_server_call_context(
    user: Any,
    organization: Any,
    workspace: Any,
    capture_eval_run: _CapturedEvalRun,
    level: str,
    keeps_recording: bool,
) -> None:
    """Server-resolved call_context wins over code eval params.call_context."""
    template = _code_eval_template(organization, workspace)
    call = _linked_call(organization, workspace, level)
    client = password_sign_in(user, workspace)

    response = client.post(
        "/model-hub/eval-playground/",
        {
            "template_id": str(template.id),
            "model": "",
            "call_id": str(call.id),
            "run_test_id": str(call.test_execution.run_test_id),
            "mapping": {"output": "same", "expected": "same"},
            "config": {
                "params": {
                    "call_context": {
                        "recording_url": OTHER_URL,
                        KEY_URL: "injected",
                        "summary": "from-params",
                    },
                    "min_words": 7,
                }
            },
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    assert len(capture_eval_run.run_kwargs) == 1
    run_kwargs = capture_eval_run.run_kwargs[0]
    served_context = run_kwargs["call_context"]
    assert served_context["id"] == str(call.id)
    assert run_kwargs["min_words"] == 7
    if keeps_recording:
        assert served_context["recording_url"] == RECORDING_URL
    else:
        assert "recording_url" not in served_context

    for payload in (
        run_kwargs,
        capture_eval_run.runtime_configs[0],
        capture_eval_run.logged_configs[0],
    ):
        serialized = json.dumps(payload, default=str)
        assert OTHER_URL not in serialized
        assert KEY_URL not in serialized


def test_code_eval_non_call_context_params_stay_unchanged(
    user: Any,
    organization: Any,
    workspace: Any,
    capture_eval_run: _CapturedEvalRun,
) -> None:
    """Non-call_context params keep their URLs untouched on code eval runs."""
    template = _code_eval_template(organization, workspace)
    client = password_sign_in(user, workspace)

    response = client.post(
        "/model-hub/eval-playground/",
        {
            "template_id": str(template.id),
            "model": "",
            "mapping": {"output": "same", "expected": "same"},
            "config": {"params": {"reference": DOCS_URL, "min_words": 3}},
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    run_kwargs = capture_eval_run.run_kwargs[0]
    assert run_kwargs["reference"] == DOCS_URL
    assert run_kwargs["min_words"] == 3


@pytest.mark.parametrize(
    ("typed", "received"),
    [({"reference": "typed", "threshold": "0.9"}, ("typed", "0.9"))]
    + [({"reference": "", "threshold": ""}, ("", 0.5)), ({}, ("", 0.5))],
    ids=["typed", "left blank", "not sent"],
)
def test_a_tested_input_wins_over_the_default_of_its_parameter(
    user: Any,
    organization: Any,
    workspace: Any,
    capture_eval_run: _CapturedEvalRun,
    typed: dict[str, str],
    received: tuple[Any, Any],
) -> None:
    template = _code_eval_template(organization, workspace)
    template.config["function_params_schema"] = {
        "reference": {"type": "string", "default": ""},
        "threshold": {"type": "number", "default": 0.5},
    }
    template.save(update_fields=["config"])
    client = password_sign_in(user, workspace)

    response = client.post(
        "/model-hub/eval-playground/",
        {
            "template_id": str(template.id),
            "model": "",
            "config": {
                "mapping": {"output": "same", "expected": "same", **typed},
                "params": {},
            },
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    run_kwargs = capture_eval_run.run_kwargs[0]
    assert (run_kwargs["reference"], run_kwargs["threshold"]) == received


@pytest.mark.parametrize(
    ("source", "reference"),
    [("simulate", ""), ("eval_playground", "n/a"), ("eval_playground_test", "n/a")],
)
def test_only_the_test_page_reads_an_empty_input_as_left_blank(
    organization: Any,
    workspace: Any,
    capture_eval_run: _CapturedEvalRun,
    source: str,
    reference: str,
) -> None:
    """In a real run an empty cell of a mapped column is that input's value."""
    evals_module.run_eval_func(
        {"params": {"reference": "n/a"}},
        {"output": "same", "expected": "same", "reference": ""},
        _code_eval_template(organization, workspace),
        organization,
        workspace=workspace,
        source=source,
    )

    [run_kwargs] = capture_eval_run.run_kwargs
    assert run_kwargs["reference"] == reference


@pytest.mark.parametrize(
    ("owner", "reference"),
    [("user", "from the column"), ("system", "")],
)
def test_a_previewed_row_keeps_the_column_of_an_own_code_input(
    monkeypatch: pytest.MonkeyPatch, owner: str, reference: str
) -> None:
    monkeypatch.setattr(evals_module, "close_old_connections", lambda: None)
    monkeypatch.setattr(evals_module, "get_current_organization", lambda: None)
    monkeypatch.setattr(evals_module, "read_evaluation_column_types", lambda _: {})
    monkeypatch.setattr(evals_module, "read_evaluation_workspace", lambda _: None)
    monkeypatch.setattr(evals_module, "process_mapping", lambda *_a, **_kw: ([], []))
    runner = MagicMock()
    runner._prepare_template.side_effect = lambda template: template
    runner.map_fields.return_value = {
        "output": "answer",
        "reference": "from the column",
    }

    evals_module.process_eval_for_single_row(
        runner,
        SimpleNamespace(organization=None),
        SimpleNamespace(id=1),
        {},
        {},
        False,
        None,
        SimpleNamespace(eval_type="code", owner=owner, config={}),
        False,
        "dataset",
        1,
        runtime_config={"params": {"reference": "", "threshold": 0.5}},
    )

    runner._create_eval_instance.return_value.run.assert_called_once_with(
        output="answer", reference=reference, threshold=0.5
    )


def test_composite_pinned_version_snapshot_call_context_is_cleaned(
    user: Any,
    organization: Any,
    workspace: Any,
    capture_eval_run: _CapturedEvalRun,
) -> None:
    """Pinned child version config_snapshot call_context URLs are cleaned on run."""
    snapshot_extras = {
        "call_context": {
            "recording_url": RECORDING_URL,
            KEY_URL: "heard",
            "summary": "pinned-top",
        },
        "mapping": {"call_context": {"audio": DOCS_URL, "note": "kept-mapping"}},
        "params": {
            "call_context": {
                "recording_url": RECORDING_URL,
                KEY_URL: "heard-params",
                "detail": "pinned-param",
            },
            "min_words": 4,
            "reference": DOCS_URL,
        },
        "threshold": 0.8,
    }
    parent, version, link = _pinned_composite(
        user, organization, workspace, snapshot_extras
    )
    snapshot_before = copy.deepcopy(version.config_snapshot)

    resolved_config, _ = resolve_child_binding(link, {}, None)
    assert resolved_config["call_context"] == {
        "recording_url": "",
        "summary": "pinned-top",
    }
    assert resolved_config["mapping"]["call_context"] == {
        "audio": "",
        "note": "kept-mapping",
    }
    assert resolved_config["params"]["call_context"] == {
        "recording_url": "",
        "detail": "pinned-param",
    }
    assert resolved_config["params"]["min_words"] == 4
    assert resolved_config["params"]["reference"] == DOCS_URL
    assert resolved_config["threshold"] == 0.8
    assert version.config_snapshot == snapshot_before

    client = password_sign_in(user, workspace)
    response = client.post(
        f"/model-hub/eval-templates/{parent.id}/composite/execute/",
        {
            "mapping": {"output": "same", "expected": "same"},
            "model": "",
            "config": {},
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    assert len(capture_eval_run.run_kwargs) == 1
    run_kwargs = capture_eval_run.run_kwargs[0]
    assert run_kwargs["call_context"] == {
        "recording_url": "",
        "detail": "pinned-param",
    }
    assert run_kwargs["min_words"] == 4
    assert run_kwargs["reference"] == DOCS_URL
    assert "://" not in json.dumps(run_kwargs["call_context"])

    for cfg in (
        capture_eval_run.runtime_configs[0],
        capture_eval_run.logged_configs[0],
    ):
        assert "://" not in json.dumps(cfg["call_context"])
        assert "://" not in json.dumps(cfg["mapping"]["call_context"])
        assert "://" not in json.dumps(cfg["params"]["call_context"])
        assert cfg["params"]["reference"] == DOCS_URL

    version.refresh_from_db()
    assert version.config_snapshot == snapshot_before


def test_a_composite_childs_own_param_wins_over_the_shared_mapping(
    user: Any,
    organization: Any,
    workspace: Any,
    capture_eval_run: _CapturedEvalRun,
) -> None:
    """Every child reads one mapping; a value set on one child is that child's."""
    parent, _, _ = _pinned_composite(
        user,
        organization,
        workspace,
        {},
        link_config={"params": {"reference": "set on the child"}},
    )
    client = password_sign_in(user, workspace)

    response = client.post(
        f"/model-hub/eval-templates/{parent.id}/composite/execute/",
        {
            "mapping": {"output": "same", "expected": "same", "reference": "shared"},
            "model": "",
            "config": {},
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    [run_kwargs] = capture_eval_run.run_kwargs
    assert run_kwargs["reference"] == "set on the child"


def test_composite_pinned_version_preserves_kept_named_call_context(
    user: Any,
    organization: Any,
    workspace: Any,
    capture_eval_run: _CapturedEvalRun,
) -> None:
    """Cleaning a pinned child snapshot keeps a named call's allowed recording."""
    snapshot_extras = {
        "call_context": {
            "recording_url": OTHER_URL,
            KEY_URL: "pinned-key",
            "summary": "pinned",
        },
        "params": {
            "call_context": {
                "recording_url": OTHER_URL,
                KEY_URL: "pinned-param-key",
            },
            "min_words": 4,
        },
    }
    parent, _, _ = _pinned_composite(user, organization, workspace, snapshot_extras)
    call = _linked_call(organization, workspace, "full")
    client = password_sign_in(user, workspace)

    response = client.post(
        f"/model-hub/eval-templates/{parent.id}/composite/execute/",
        {
            "mapping": {"output": "same", "expected": "same"},
            "model": "",
            "config": {},
            "call_context": {"id": str(call.id)},
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    assert len(capture_eval_run.run_kwargs) == 1
    run_kwargs = capture_eval_run.run_kwargs[0]
    assert run_kwargs["call_context"]["id"] == str(call.id)
    assert run_kwargs["call_context"]["recording_url"] == RECORDING_URL
    assert run_kwargs["min_words"] == 4

    for payload in (
        run_kwargs,
        capture_eval_run.runtime_configs[0],
        capture_eval_run.logged_configs[0],
    ):
        serialized = json.dumps(payload, default=str)
        assert OTHER_URL not in serialized
        assert KEY_URL not in serialized


def test_composite_link_config_call_context_is_cleaned(
    user: Any,
    organization: Any,
    workspace: Any,
) -> None:
    """Per-binding link config call_context URLs are cleaned without mutation."""
    link_config = {
        "call_context": {
            "recording_url": OTHER_URL,
            KEY_URL: "link-key",
            "note": "from-link",
        },
        "params": {
            "call_context": {"audio": RECORDING_URL, "label": "link-param"},
            "reference": DOCS_URL,
        },
    }
    _, _, link = _pinned_composite(
        user, organization, workspace, {}, link_config=link_config
    )
    before = copy.deepcopy(link.config)

    resolved_config, _ = resolve_child_binding(link, {}, None)

    assert resolved_config["call_context"] == {
        "recording_url": "",
        "note": "from-link",
    }
    assert resolved_config["params"]["call_context"] == {
        "audio": "",
        "label": "link-param",
    }
    assert resolved_config["params"]["reference"] == DOCS_URL
    assert link.config == before


def test_uncleanable_call_context_is_omitted_and_cycles_do_not_recurse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Residual URL schemes omit call_context, and cyclic dicts stay bounded."""
    cyclic: dict[str, Any] = {
        "call_context": {"recording_url": RECORDING_URL, "note": "ok"},
    }
    cyclic["config"] = cyclic

    cleaned_cyclic = without_call_context_urls(cyclic)
    assert cleaned_cyclic["call_context"] == {"recording_url": "", "note": "ok"}

    monkeypatch.setattr(
        eval_call_context_cleaning,
        "without_urls",
        lambda _value: {"still": "https://left-behind.example.test/raw.wav"},
    )
    assert clean_idless_call_context({"anything": "here"}) is None
    payload = {"call_context": {"anything": "here"}, "keep": "yes"}
    assert without_call_context_urls(payload) == {"keep": "yes"}
