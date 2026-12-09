"""Only a charge-capable engine phase may leave an unknown task charge."""
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

import model_hub.tasks  # noqa: F401 -- resolve the eval/task import cycle
from evaluations.engine import runner
from tracer.services.eval_tasks.entries import writing_onto_entry
from tracer.utils.eval import _run_eval_with_cost


@pytest.mark.parametrize("failure_point", ["registry", "provider_key", "params", "provider", "format"])
def test_setup_failure_is_not_unknown_spend(monkeypatch, failure_point):
    from agentic_eval.core_evals.run_prompt.litellm_models import MissingProviderKeyError

    evaluator = SimpleNamespace(run=Mock(return_value=object()), cost={"total_cost": 0})
    monkeypatch.setattr(runner, "get_eval_class", Mock(return_value=object))
    monkeypatch.setattr(runner, "create_eval_instance", Mock(return_value=(evaluator, None)))
    monkeypatch.setattr(runner, "prepare_run_params", Mock(return_value={}))
    monkeypatch.setattr("evaluations.engine.preprocessing.preprocess_inputs", lambda _name, inputs: inputs)
    monkeypatch.setattr(runner, "extract_raw_result", Mock(return_value={}))
    error = RuntimeError("failed phase")
    if failure_point == "registry":
        runner.get_eval_class.side_effect = error
    elif failure_point == "provider_key":
        error = MissingProviderKeyError("missing provider key")
        runner.create_eval_instance.side_effect = error
    elif failure_point == "params":
        runner.prepare_run_params.side_effect = error
    elif failure_point == "provider":
        evaluator.run.side_effect = error
    else:
        runner.extract_raw_result.side_effect = error

    request = runner.EvalRequest(
        eval_template=SimpleNamespace(name="test", config={"eval_type_id": "test"}), inputs={},
    )
    with writing_onto_entry("entry", task_id="task", config_hash="hash"), patch(
        "tracer.services.eval_tasks.costs.record_eval_cost"
    ) as record:
        with pytest.raises(type(error), match=str(error)):
            _run_eval_with_cost(
                runner.run_eval, request, target_type="span", target_id="span",
                custom_eval_config=SimpleNamespace(id="cfg"),
            )
    if failure_point in {"registry", "provider_key", "params"}:
        evaluator.run.assert_not_called()
        record.assert_not_called()
    else:
        evaluator.run.assert_called_once()
        record.assert_called_once()
        assert record.call_args.args[0] is None


@pytest.mark.parametrize("path", ["primary", "composite_child"])
@pytest.mark.parametrize("failure_point", ["serving_unavailable", "after_embedding", "evaluator_validation", "provider"])
def test_model_dispatch_boundary(monkeypatch, path, failure_point):
    """The same error before and after model dispatch has different spend."""
    from agentic_eval.core.embeddings.embedding_manager import model_manager
    from agentic_eval.core.embeddings.serving_client import ModelServingClient
    from evaluations.engine import preprocessing
    from model_hub.views.utils import evals

    error = RuntimeError("model dispatch boundary")
    embedding = Mock(return_value=Mock(status_code=200, json=lambda: {"embeddings": [[0.5]]}))
    is_clip = failure_point in {"serving_unavailable", "after_embedding"}
    if failure_point == "serving_unavailable":
        error = preprocessing.ServingUnavailableError("model dispatch boundary")
    monkeypatch.setattr(preprocessing, "require_serving", Mock(
        side_effect=error if failure_point == "serving_unavailable" else None,
    ))
    client = ModelServingClient(base_url="http://unused.invalid")
    monkeypatch.setattr(client, "_require_serving", Mock())
    monkeypatch.setattr(client, "_send", embedding)
    monkeypatch.setattr(model_manager, "_serving_client", client)

    class Evaluator:
        paid_call_started = False

        def run(self, **kwargs):
            if failure_point == "provider":
                self.paid_call_started = True
            raise error

    evaluator = Evaluator()
    inputs = {"text": "text", "images": "data:image/png;base64,AA=="}
    template = SimpleNamespace(
        name="clip_score" if is_clip else "test", id="child", eval_type="code",
        config={"eval_type_id": "Contains"},
    )
    if path == "primary":
        monkeypatch.setattr(runner, "get_eval_class", Mock(return_value=Evaluator))
        monkeypatch.setattr(runner, "create_eval_instance", Mock(return_value=(evaluator, None)))
        request = runner.EvalRequest(template, inputs, skip_params_preparation=True)

        def execute():
            _run_eval_with_cost(runner.run_eval, request, target_type="span", target_id="span",
                                custom_eval_config=SimpleNamespace(id="cfg"))
    else:
        fake_runner = Mock()
        fake_runner._create_eval_instance.return_value = evaluator
        fake_runner.map_fields.return_value = dict(inputs)
        monkeypatch.setattr(evals, "EvaluationRunner", Mock(return_value=fake_runner))
        monkeypatch.setattr(evals, "log_and_deduct_cost_for_api_request", None)
        monkeypatch.setattr(evals.GroundTruthService, "inject_context", Mock())
        monkeypatch.setattr("ee.usage.services.metering.check_usage", Mock(return_value=SimpleNamespace(allowed=True)))
        validate = Mock(return_value=(None, inputs))
        if failure_point == "after_embedding":
            validate.side_effect = error  # Preprocessing has already dispatched CLIP.
        monkeypatch.setattr("model_hub.utils.eval_input_validation.validate_eval_inputs", validate)

        def execute():
            evals.run_eval_func({}, inputs, template, SimpleNamespace(id="org"),
                                source="tracer_composite", resolved_version=SimpleNamespace(id="v", version_number=1))

    with writing_onto_entry("entry", task_id="task", config_hash="hash"), patch(
        "tracer.services.eval_tasks.costs.record_eval_cost"
    ) as record:
        with pytest.raises(type(error), match="model dispatch boundary"):
            execute()
    assert embedding.call_count == (2 if failure_point == "after_embedding" else 0)
    if failure_point in {"after_embedding", "provider"}:
        record.assert_called_once()
        assert record.call_args.args[0] is None
    else:
        record.assert_not_called()
