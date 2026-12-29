"""Unit tests for recording-visibility gating on ALK error localization and GT preview."""

from __future__ import annotations

import ast
import sys
import types
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

_FUTUREAGI_DIR = Path(__file__).resolve().parents[2]
_ALK_INGESTION_PATH = (
    _FUTUREAGI_DIR / "simulate" / "services" / "alk_simulate_ingestion.py"
)
_EVALS_UTILS_PATH = _FUTUREAGI_DIR / "model_hub" / "views" / "utils" / "evals.py"


def _load_function(path: Path, func_name: str, extra_ns: dict[str, Any]):
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    selected: list[ast.stmt] = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == func_name
    ]
    assert len(selected) == 1, f"{func_name} not found in {path}"
    ns: dict[str, Any] = dict(extra_ns)
    exec(
        compile(ast.Module(body=selected, type_ignores=[]), str(path), "exec"),
        ns,
    )
    return ns[func_name]


def _run_store_harness_evaluations(
    *,
    keeps_recordings: bool | Exception,
    check_run: bool = False,
) -> tuple[MagicMock, dict[str, Any]]:
    localize_mock = MagicMock()
    template = SimpleNamespace(id=uuid.uuid4(), name="Policy Check")
    config = SimpleNamespace(id=uuid.uuid4(), error_localizer=True)
    call_execution = SimpleNamespace(
        id=uuid.uuid4(),
        test_execution_id=uuid.uuid4(),
        eval_outputs={},
        call_metadata={
            "harness_evaluations": [
                {
                    "name": "Policy Check",
                    "kind": "eval",
                    "verdict": "fail",
                    "reason": "Missed verification step",
                    "platform_template": "Policy Check",
                }
            ]
        },
        test_execution=SimpleNamespace(run_test=SimpleNamespace(id=uuid.uuid4())),
    )

    stub_names = (
        "simulate",
        "simulate.utils",
        "simulate.utils.recording_visibility",
        "model_hub",
        "model_hub.tasks",
        "model_hub.tasks.user_evaluation",
    )
    prev_mods = {name: sys.modules.get(name) for name in stub_names}

    def _call_recordings_kept(_call: Any) -> bool:
        if isinstance(keeps_recordings, Exception):
            raise keeps_recordings
        return keeps_recordings

    try:
        sim_pkg = types.ModuleType("simulate")
        sim_pkg.__path__ = []
        sim_utils = types.ModuleType("simulate.utils")
        sim_utils.__path__ = []
        rv_mod = types.ModuleType("simulate.utils.recording_visibility")
        rv_mod.call_recordings_kept = _call_recordings_kept  # type: ignore[attr-defined]

        mh_pkg = types.ModuleType("model_hub")
        mh_pkg.__path__ = []
        mh_tasks = types.ModuleType("model_hub.tasks")
        mh_tasks.__path__ = []
        ue_mod = types.ModuleType("model_hub.tasks.user_evaluation")
        ue_mod.trigger_error_localization_for_simulate = localize_mock  # type: ignore[attr-defined]

        sys.modules["simulate"] = sim_pkg
        sys.modules["simulate.utils"] = sim_utils
        sys.modules["simulate.utils.recording_visibility"] = rv_mod
        sys.modules["model_hub"] = mh_pkg
        sys.modules["model_hub.tasks"] = mh_tasks
        sys.modules["model_hub.tasks.user_evaluation"] = ue_mod

        fn = _load_function(
            _ALK_INGESTION_PATH,
            "_apply_harness_evaluation_outputs",
            {
                "CallExecution": Any,
                "Any": Any,
                "is_fix_check_run": lambda _te_id: check_run,
                "worker_subject_id": lambda _s: "",
                "_resolve_harness_eval_template": lambda *_a, **_kw: template,
                "_get_or_create_harness_eval_config": lambda *_a, **_kw: config,
                "uuid": uuid,
                "_HARNESS_EVAL_NAMESPACE": uuid.NAMESPACE_OID,
                "_HARNESS_OUTPUTS": {"pass": "Passed", "fail": "Failed"},
                "_normalize_harness_verdict": lambda v: str(v or ""),
                "_render_harness_transcript": lambda segs: (
                    "user: hi\nagent: hello" if segs else ""
                ),
            },
        )
        fn(
            call_execution,
            transcript_segments=[{"speaker": "user", "text": "hi"}],
        )
        return localize_mock, call_execution.eval_outputs
    finally:
        for name, mod in prev_mods.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod


def test_alk_ingestion_suppresses_error_localizer_when_recordings_not_kept() -> None:
    localize_mock, eval_outputs = _run_store_harness_evaluations(keeps_recordings=False)
    localize_mock.assert_not_called()
    assert len(eval_outputs) == 1


def test_alk_ingestion_dispatches_error_localizer_when_recordings_kept() -> None:
    localize_mock, eval_outputs = _run_store_harness_evaluations(keeps_recordings=True)
    localize_mock.assert_called_once()
    assert len(eval_outputs) == 1


def test_alk_ingestion_fails_closed_when_recording_visibility_lookup_raises() -> None:
    localize_mock, eval_outputs = _run_store_harness_evaluations(
        keeps_recordings=RuntimeError("lookup timeout")
    )
    localize_mock.assert_not_called()
    assert len(eval_outputs) == 1


def _run_preview_examples(
    *,
    examples: list[dict[str, Any]] | None,
    keeps_recordings: bool | Exception = True,
    playground_call_id: str | None = None,
    org: Any = None,
) -> tuple[list[dict[str, Any]] | None, list[str]]:
    events: list[str] = []

    @contextmanager
    def _fake_withheld(organization: Any):
        events.append(f"enter:{organization}")
        try:
            yield
        finally:
            events.append(f"exit:{organization}")

    def _fake_resolve(**_kw: Any) -> list[dict[str, Any]] | None:
        events.append("resolve")
        return examples

    def _fake_linked_kept(_call_id: Any, _org: Any) -> bool:
        if isinstance(keeps_recordings, Exception):
            raise keeps_recordings
        return keeps_recordings

    def _fake_without_urls(value: Any) -> Any:
        if isinstance(value, str) and value.startswith(
            ("http://", "https://", "s3://")
        ):
            return ""
        if isinstance(value, list):
            return [_fake_without_urls(item) for item in value]
        if isinstance(value, dict):
            return {k: _fake_without_urls(v) for k, v in value.items()}
        return value

    stub_names = (
        "model_hub",
        "model_hub.utils",
        "model_hub.utils.eval_playground_span_context",
        "simulate",
        "simulate.utils",
        "simulate.utils.recording_visibility",
    )
    prev_mods = {name: sys.modules.get(name) for name in stub_names}
    try:
        mh_pkg = types.ModuleType("model_hub")
        mh_pkg.__path__ = []
        mh_utils = types.ModuleType("model_hub.utils")
        mh_utils.__path__ = []
        sc_mod = types.ModuleType("model_hub.utils.eval_playground_span_context")
        sc_mod.span_recordings_withheld = _fake_withheld  # type: ignore[attr-defined]

        sim_pkg = types.ModuleType("simulate")
        sim_pkg.__path__ = []
        sim_utils = types.ModuleType("simulate.utils")
        sim_utils.__path__ = []
        rv_mod = types.ModuleType("simulate.utils.recording_visibility")
        rv_mod.linked_call_recordings_kept = _fake_linked_kept  # type: ignore[attr-defined]
        rv_mod.without_urls = _fake_without_urls  # type: ignore[attr-defined]

        sys.modules["model_hub"] = mh_pkg
        sys.modules["model_hub.utils"] = mh_utils
        sys.modules["model_hub.utils.eval_playground_span_context"] = sc_mod
        sys.modules["simulate"] = sim_pkg
        sys.modules["simulate.utils"] = sim_utils
        sys.modules["simulate.utils.recording_visibility"] = rv_mod

        fn = _load_function(
            _EVALS_UTILS_PATH,
            "_resolve_preview_examples_for_run",
            {
                "Any": Any,
                "GroundTruthService": SimpleNamespace(
                    resolve_preview_examples=_fake_resolve
                ),
            },
        )
        result = fn(
            eval_template=SimpleNamespace(id="tpl-1"),
            eval_inputs={"transcript": "hello"},
            organization=org,
            organization_id="org-1",
            workspace_id="ws-1",
            playground_call_id=playground_call_id,
        )
        return result, events
    finally:
        for name, mod in prev_mods.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod


def test_preview_examples_run_inside_span_recordings_withheld_context() -> None:
    result, events = _run_preview_examples(
        examples=[{"row": {"text": "sample"}, "variable_mapping": {}}],
        org="org-1",
    )
    assert events == ["enter:org-1", "resolve", "exit:org-1"]
    assert result == [{"row": {"text": "sample"}, "variable_mapping": {}}]


def test_preview_examples_strip_urls_for_playground_call_without_recordings() -> None:
    sample = [
        {
            "row": {
                "audio": "https://cdn.example.com/recordings/call.mp3",
                "text": "hello",
            },
            "variable_mapping": {"audio": "audio"},
        }
    ]
    result, _ = _run_preview_examples(
        examples=sample,
        keeps_recordings=False,
        playground_call_id="call-1",
        org="org-1",
    )
    assert result is not None
    assert result[0]["row"]["audio"] == ""
    assert result[0]["row"]["text"] == "hello"

    # Lookup error must fail closed and strip URLs as well.
    err_result, _ = _run_preview_examples(
        examples=sample,
        keeps_recordings=RuntimeError("db error"),
        playground_call_id="call-1",
        org="org-1",
    )
    assert err_result is not None
    assert err_result[0]["row"]["audio"] == ""


def test_preview_examples_preserve_urls_for_playground_call_keeping_recordings() -> (
    None
):
    url = "https://cdn.example.com/recordings/call.mp3"
    sample = [{"row": {"audio": url, "text": "hello"}, "variable_mapping": {}}]
    result, _ = _run_preview_examples(
        examples=sample,
        keeps_recordings=True,
        playground_call_id="call-1",
        org="org-1",
    )
    assert result == sample
