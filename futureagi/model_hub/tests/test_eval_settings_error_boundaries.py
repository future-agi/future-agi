"""Regression coverage for eval-settings unexpected-error boundaries."""

import ast
import inspect
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from model_hub.views import separate_evals

PRIVATE_ERROR = "private database detail and SQL"

_TARGET_HANDLERS = (
    ("CellErrorLocalizerView", "post"),
    ("CellErrorLocalizerView", "get"),
    ("GetEvalTemplateNameView", "post"),
    ("GetEvalTemplates", "post"),
    ("EvalTemplateBulkDeleteView", "post"),
    ("EvalTemplateCreateV2View", "post"),
    ("EvalTemplateDetailView", "get"),
    ("EvalTemplateUpdateView", "put"),
    ("EvalTemplateVersionListView", "get"),
    ("EvalTemplateVersionCreateView", "post"),
    ("SetDefaultVersionView", "put"),
    ("RestoreVersionView", "post"),
    ("CompositeEvalCreateView", "post"),
    ("CompositeEvalDetailView", "get"),
    ("CompositeEvalDetailView", "patch"),
    ("CompositeEvalExecuteView", "post"),
    ("CompositeEvalAdhocExecuteView", "post"),
    ("GroundTruthListView", "get"),
    ("GroundTruthDataView", "get"),
    ("GroundTruthStatusView", "get"),
    ("GroundTruthDeleteView", "delete"),
    ("GroundTruthTriggerEmbeddingView", "post"),
    ("EvalFeedbackListView", "get"),
    ("TraceEvalView", "post"),
    ("VersionCompareView", "get"),
    ("EvalPlayGroundAPIView", "post"),
    (None, "_execute_playground_eval"),
    ("EvalCodeSnippetAPIView", "get"),
    ("EvalPlayGroundFeedbackAPIView", "post"),
    ("UpdateEvalTemplateView", "post"),
    ("DeleteEvalTemplateView", "post"),
    ("DuplicateEvalTemplateView", "post"),
    ("TestEvaluationTemplateAPIView", "post"),
)


def _raise_private_error(*_args, **_kwargs):
    raise RuntimeError(PRIVATE_ERROR)


def _assert_sanitized_400(response):
    assert response.status_code == 400
    assert PRIVATE_ERROR not in str(response.data)
    assert response.data["code"] == "invalid"


def test_eval_template_name_picker_sanitizes_unexpected_errors(monkeypatch):
    monkeypatch.setattr(
        separate_evals.EvalTemplate.no_workspace_objects,
        "filter",
        _raise_private_error,
    )
    organization = SimpleNamespace(id="org-1")
    request = SimpleNamespace(
        validated_data={},
        organization=organization,
        user=SimpleNamespace(organization=organization),
    )

    response = inspect.unwrap(separate_evals.GetEvalTemplateNameView.post)(
        separate_evals.GetEvalTemplateNameView(),
        request,
    )

    _assert_sanitized_400(response)


def test_legacy_eval_template_list_sanitizes_unexpected_errors(monkeypatch):
    manager = SimpleNamespace(filter=_raise_private_error)
    monkeypatch.setattr(
        separate_evals,
        "APICallLog",
        SimpleNamespace(objects=manager),
    )
    organization = SimpleNamespace(id="org-1")
    request = SimpleNamespace(
        validated_data={},
        organization=organization,
        workspace=None,
        user=SimpleNamespace(organization=organization),
    )

    response = inspect.unwrap(separate_evals.GetEvalTemplates.post)(
        separate_evals.GetEvalTemplates(),
        request,
    )

    _assert_sanitized_400(response)


@pytest.mark.parametrize(
    ("method_name", "validated_data_attribute"),
    (("get", "validated_query_data"), ("post", "validated_data")),
)
def test_eval_metrics_sanitize_unexpected_errors(
    monkeypatch, method_name, validated_data_attribute
):
    eval_template = SimpleNamespace(id="11111111-1111-4111-8111-111111111111")
    monkeypatch.setattr(
        separate_evals,
        "APICallLog",
        SimpleNamespace(objects=SimpleNamespace(filter=lambda **_kwargs: object())),
    )
    monkeypatch.setattr(
        separate_evals, "_get_eval_metric_template", lambda *_args: eval_template
    )
    monkeypatch.setattr(
        separate_evals, "_bounded_eval_metric_read", lambda _deadline: nullcontext()
    )
    monkeypatch.setattr(separate_evals, "get_eval_metric_data", _raise_private_error)
    organization = SimpleNamespace(id="org-1")
    request_data = {
        "eval_template_id": eval_template.id,
        "filters": [],
    }
    request = SimpleNamespace(
        organization=organization,
        user=SimpleNamespace(organization=organization),
        **{validated_data_attribute: request_data},
    )

    response = inspect.unwrap(getattr(separate_evals.EvalMetricView, method_name))(
        separate_evals.EvalMetricView(),
        request,
    )

    _assert_sanitized_400(response)
    assert response.data["result"] == "Evaluation metrics could not be loaded"


@pytest.mark.parametrize(
    ("method_name", "validated_data_attribute"),
    (("get", "validated_query_data"), ("post", "validated_data")),
)
def test_eval_metrics_preserve_missing_template_bad_request(
    monkeypatch, method_name, validated_data_attribute
):
    monkeypatch.setattr(
        separate_evals,
        "APICallLog",
        SimpleNamespace(objects=SimpleNamespace(filter=lambda **_kwargs: object())),
    )
    monkeypatch.setattr(
        separate_evals, "_get_eval_metric_template", lambda *_args: None
    )
    monkeypatch.setattr(
        separate_evals, "_bounded_eval_metric_read", lambda _deadline: nullcontext()
    )
    organization = SimpleNamespace(id="org-1")
    request = SimpleNamespace(
        organization=organization,
        user=SimpleNamespace(organization=organization),
        **{
            validated_data_attribute: {
                "eval_template_id": "11111111-1111-4111-8111-111111111111",
                "filters": [],
            }
        },
    )

    response = inspect.unwrap(getattr(separate_evals.EvalMetricView, method_name))(
        separate_evals.EvalMetricView(),
        request,
    )

    assert response.status_code == 400
    assert response.data["result"] == "EvalTemplate not found"


def test_legacy_eval_template_worker_error_fails_closed(monkeypatch):
    now = datetime.now(tz=UTC)

    class UsedTemplateQuery:
        def filter(self, *_args, **_kwargs):
            return self

        def exclude(self, *_args, **_kwargs):
            return self

        def values_list(self, *_args, **_kwargs):
            return self

        def distinct(self):
            return ["template-1"]

    class LogManager:
        def filter(self, *_args, **kwargs):
            if "created_at__gte" in kwargs:
                log = {
                    "source_id": "template-1",
                    "created_at": now,
                    "updated_at": now,
                    "status": "success",
                    "config": {},
                }
                return SimpleNamespace(values=lambda *_fields: [log])
            return UsedTemplateQuery()

    monkeypatch.setattr(
        separate_evals,
        "APICallLog",
        SimpleNamespace(objects=LogManager()),
    )
    monkeypatch.setattr(
        separate_evals.SQLQueryHandler,
        "get_all_templates",
        lambda *_args, **_kwargs: [("template-1", "Template 1", 1, now.isoformat(), 1)],
    )
    monkeypatch.setattr(
        separate_evals.EvalTemplate.no_workspace_objects,
        "filter",
        lambda **_kwargs: [SimpleNamespace(id="template-1")],
    )
    monkeypatch.setattr(
        separate_evals,
        "calculate_eval_average",
        _raise_private_error,
    )
    monkeypatch.setattr(separate_evals, "wrap_for_thread", lambda function: function)
    organization = SimpleNamespace(id="org-1")
    request = SimpleNamespace(
        validated_data={},
        organization=organization,
        workspace=None,
        user=SimpleNamespace(organization=organization),
    )

    response = inspect.unwrap(separate_evals.GetEvalTemplates.post)(
        separate_evals.GetEvalTemplates(),
        request,
    )

    _assert_sanitized_400(response)
    assert response.data["result"] == "Evaluation templates could not be loaded"


def test_eval_template_bulk_delete_sanitizes_unexpected_errors(monkeypatch):
    monkeypatch.setattr(separate_evals.transaction, "atomic", _raise_private_error)
    organization = SimpleNamespace(id="org-1")
    request = SimpleNamespace(
        validated_data={"template_ids": ["11111111-1111-4111-8111-111111111111"]},
        organization=organization,
        user=SimpleNamespace(organization=organization),
    )

    response = inspect.unwrap(separate_evals.EvalTemplateBulkDeleteView.post)(
        separate_evals.EvalTemplateBulkDeleteView(),
        request,
    )

    _assert_sanitized_400(response)


def _target_handler_nodes():
    module_path = Path(separate_evals.__file__)
    tree = ast.parse(module_path.read_text())
    classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
    for class_name, name in _TARGET_HANDLERS:
        owner = tree if class_name is None else classes[class_name]
        function = next(
            node
            for node in owner.body
            if isinstance(node, ast.FunctionDef) and node.name == name
        )
        yield class_name or name, function


def test_all_target_unexpected_handlers_preserve_sanitized_400_contract():
    for _, method in _target_handler_nodes():
        outer_try = next(node for node in method.body if isinstance(node, ast.Try))
        handler = next(
            item
            for item in outer_try.handlers
            if isinstance(item.type, ast.Name) and item.type.id == "Exception"
        )

        logger_call = next(
            node
            for statement in handler.body
            for node in ast.walk(statement)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"exception", "error"}
        )
        assert any(keyword.arg == "error_type" for keyword in logger_call.keywords)

        response_calls = [
            node
            for statement in handler.body
            for node in ast.walk(statement)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "bad_request"
        ]
        assert response_calls
        assert not _responds_with_exception(handler)


def _responds_with_exception(handler):
    """Whether a response is built from the exception itself
    (str(exc), an f-string, ...); one of its attributes does not count."""
    for statement in handler.body:
        for call in ast.walk(statement):
            if not (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and ast.unparse(call.func.value) in {"self._gm", "gm"}
            ):
                continue
            for argument in [*call.args, *(k.value for k in call.keywords)]:
                nodes = list(ast.walk(argument))
                owners = {id(n.value) for n in nodes if isinstance(n, ast.Attribute)}
                if any(
                    isinstance(n, ast.Name)
                    and n.id == handler.name
                    and id(n) not in owners
                    for n in nodes
                ):
                    return True
    return False


def test_eval_runs_show_exception_text_only_for_safe_setup_errors():
    """Only backend-authored setup messages may reach the response.

    EvalConfigError and CodeEvalResultError (the fixed "no usable result"
    texts of a code eval) join CodeEvalSetupError as explicit safe types; arbitrary
    ValueError and provider exceptions must still use the private-error boundary.
    UnavailableModelError is safe too: its text is the backend's own catalog-miss
    template, quoting only the model name the caller saved or sent (the prompt
    preview and SDK paths already return the same text).
    """
    run_evals = set()
    for view, method in _target_handler_nodes():
        for node in ast.walk(method):
            if not isinstance(node, ast.Try) or not any(
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Name)
                and call.func.id == "run_eval_func"
                for statement in node.body
                for call in ast.walk(statement)
            ):
                continue
            run_evals.add(view)
            for handler in node.handlers:
                if handler.name and _responds_with_exception(handler):
                    assert isinstance(handler.type, ast.Name) and handler.type.id in {
                        "CodeEvalResultError",
                        "CodeEvalSetupError",
                        "EvalConfigError",
                        "UnavailableModelError",
                    }, f"{view}.{method.name} line {handler.lineno}"
    assert run_evals == {
        "TraceEvalView",
        "_execute_playground_eval",
        "TestEvaluationTemplateAPIView",
    }


def test_trace_eval_failed_result_never_embeds_runtime_exception_text(monkeypatch):
    from structlog.testing import capture_logs

    from model_hub.views.utils import evals as evals_module
    from tracer.models.trace import Trace

    trace_id = "00000000-0000-4000-8000-0000000000b2"
    template = SimpleNamespace(
        id="11111111-1111-4111-8111-111111111111",
        name="trace-boundary-template",
        config={"output": "Pass/Fail", "eval_type_id": "CustomCodeEval"},
    )
    trace = SimpleNamespace(id=trace_id, input={"output": "sample"}, output={})
    organization = SimpleNamespace(id="org-1")

    monkeypatch.setattr(
        separate_evals,
        "_get_accessible_eval_template_for_request",
        lambda *_args, **_kwargs: template,
    )
    monkeypatch.setattr(Trace.objects, "get", lambda **_kwargs: trace)
    monkeypatch.setattr(evals_module, "run_eval_func", _raise_private_error)
    monkeypatch.setattr(
        "evaluations.engine.version_switch.build_from_version_enabled",
        lambda: False,
    )

    request = SimpleNamespace(
        data={"trace_id": trace_id, "model": "turing_large"},
        organization=organization,
    )

    with capture_logs() as logs:
        response = separate_evals.TraceEvalView().post(request, template.id)

    assert response.status_code == 200
    result = response.data["result"]
    assert result["status"] == "failed"
    assert result["reason"] == evals_module.EVALUATION_FAILED_REASON
    assert PRIVATE_ERROR not in repr(response.data)
    assert PRIVATE_ERROR not in repr(logs)
