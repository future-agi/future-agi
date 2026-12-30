"""Unit tests for eval_runner serializers, NativeEvaluationRunner, HTTP cell fencing, and helpers."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from django.test import override_settings

from model_hub.serializers.eval_runner import (
    EvalPlayGroundSerializer,
    ExperimentPreviewSerializer,
    UserEvalSerializer,
)
from model_hub.serializers.eval_runner import (
    TestEvalTemplateSerializer as EvalTemplateTestSerializer,
)
from model_hub.services.experiment_run_writes import _digest
from model_hub.services.http_evaluation_fence import (
    fence_http_evaluation_write,
    http_evaluation_write,
)
from model_hub.services.results_catalog import pinned_choice_scores
from model_hub.utils.eval_version_choices import version_choice_config
from model_hub.utils.evaluation_connections import evaluation_connection_budget
from model_hub.views.eval_runner import (
    EvaluationRunner,
    NativeEvaluationRunner,
    _http_result_cells,
    _managed_judge_settlement,
    _workflow_run,
)


@pytest.mark.django_db
class TestEvalRunnerSerializers:
    def test_user_eval_serializer_allows_blank_model(self):
        ser = UserEvalSerializer(
            data={
                "name": "code-eval-col",
                "template_id": str(uuid.uuid4()),
                "config": {"mapping": {}},
                "model": "",
            }
        )
        assert ser.is_valid(), ser.errors
        assert ser.validated_data["model"] == ""

    def test_experiment_preview_serializer_validates_and_rejects_unknown_fields(self):
        payload = {
            "dataset_id": str(uuid.uuid4()),
            "dataset_version_id": str(uuid.uuid4()),
            "version_item_id": str(uuid.uuid4()),
            "evaluator": {
                "name": "accuracy",
                "template_id": str(uuid.uuid4()),
                "config": {"mapping": {"input": "col-1"}},
            },
            "output": "hello",
        }
        ser = ExperimentPreviewSerializer(data=payload)
        assert ser.is_valid(), ser.errors

        bad = {**payload, "unexpected_extra": True}
        ser_bad = ExperimentPreviewSerializer(data=bad)
        assert not ser_bad.is_valid()

    def test_playground_serializer_experiment_preview_is_exclusive(self):
        preview = {
            "dataset_id": str(uuid.uuid4()),
            "dataset_version_id": str(uuid.uuid4()),
            "version_item_id": str(uuid.uuid4()),
            "evaluator": {
                "name": "accuracy",
                "template_id": str(uuid.uuid4()),
                "config": {"mapping": {}},
            },
            "output": "answer",
        }
        ok = EvalPlayGroundSerializer(data={"experiment_preview": preview})
        assert ok.is_valid(), ok.errors

        conflict = EvalPlayGroundSerializer(
            data={"experiment_preview": preview, "template_id": str(uuid.uuid4())}
        )
        assert not conflict.is_valid()

        missing_tid = EvalPlayGroundSerializer(data={})
        assert not missing_tid.is_valid()

    def test_eval_template_serializer_rejects_conflicting_mappings(self):
        ser = EvalTemplateTestSerializer(
            data={
                "name": "eval-conflict",
                "output_type": "Pass/Fail",
                "eval_type": "llm",
                "mapping": {"input": "a"},
                "config": {"mapping": {"input": "b"}},
            }
        )
        assert not ser.is_valid()
        assert "mapping" in ser.errors


class TestEvalRunnerHelpersAndHttpCells:
    @override_settings(EVAL_BUILD_FROM_VERSION_ENABLED=0)
    def test_pinned_dataset_eval_forwards_resolved_version_when_switch_is_off(
        self, monkeypatch
    ):
        """A persisted dataset pin must reach the engine on the legacy path."""
        runner = EvaluationRunner.__new__(EvaluationRunner)
        version = SimpleNamespace(id=uuid.uuid4(), version_number=2)
        runner.eval_template = SimpleNamespace()
        runner.user_eval_metric = SimpleNamespace(
            pinned_version_id=version.id, config={}
        )
        runner._resolved_version = version
        runner.version_number = 2
        runner.futureagi_eval = False
        runner.optimize = None
        runner.dataset = None
        runner.organization_id = None
        runner.workspace_id = None
        runner.actor_user_id = None
        runner.use_working_copy = False
        runner.eval_class = None
        runner._prepare_template = lambda template: template
        runner._get_effective_eval_config = lambda: {"eval_type_id": "llm"}

        captured = {}

        def fake_create_eval_instance(**kwargs):
            captured.update(kwargs)
            return SimpleNamespace(), None

        monkeypatch.setattr(
            "evaluations.engine.instance.create_eval_instance",
            fake_create_eval_instance,
        )
        runner._create_eval_instance(config={}, eval_class=object)

        assert captured["resolved_version"] is version

    def test_version_choice_config_reads_template_and_version_snapshot(self):
        tpl = SimpleNamespace(
            choice_scores={"yes": 1.0, "no": 0.0},
            choices=["yes", "no"],
            multi_choice=False,
        )
        assert version_choice_config(tpl) == {
            "choice_scores": {"yes": 1.0, "no": 0.0},
            "choices": ["yes", "no"],
            "multi_choice": False,
        }
        ver = SimpleNamespace(
            config_snapshot={
                "choice_scores": {"a": 1.0},
                "choices": ["a"],
                "multi_choice": True,
                "output": "choices",
            },
            choice_scores=None,
            multi_choice=False,
        )
        assert version_choice_config(tpl, ver) == {
            "choice_scores": {"a": 1.0},
            "choices": ["a"],
            "multi_choice": True,
            "output_type": "choices",
        }

    @pytest.mark.parametrize(
        ("template_scores", "expected"),
        [
            # "Good" got another score, "Bad" was removed and "Fair" added since
            # the binding was saved with a copy of the evaluator's scores.
            (
                {"Good": 1.0, "Fair": 0.5, "Poor": 0.0},
                {"Good": 1.0, "Fair": 0.5, "Poor": 0.0},
            ),
            # A choice without a score of its own takes the binding's.
            ({"Fair": 0.5}, {"Fair": 0.5, "Good": 0.9}),
            (None, {"Good": 0.9}),
        ],
    )
    def test_the_evaluators_own_scores_beat_the_bindings_copy(
        self, template_scores, expected
    ):
        runner = EvaluationRunner.__new__(EvaluationRunner)
        runner._get_effective_eval_config = lambda: {}
        runner._saved_choice_version = lambda: None
        runner._runtime_config = {"choice_scores": {"Good": 0.9, "Bad": 0.0}}
        runner.eval_template = SimpleNamespace(
            choice_scores=template_scores,
            choices=["Good", "Fair", "Poor"],
            multi_choice=False,
        )

        assert runner._effective_choice_scores() == expected

    def test_a_changed_choice_score_is_the_same_in_the_run_and_the_cell(self):
        runner = EvaluationRunner.__new__(EvaluationRunner)
        runner._get_effective_eval_config = lambda: {}
        runner._saved_choice_version = lambda: None
        # Saved with the evaluation before "OK" went from 0.5 to 0.7.
        runner._runtime_config = {"run_config": {"choice_scores": {"OK": 0.5}}}
        runner.eval_template = SimpleNamespace(
            choice_scores={"Good": 1.0, "OK": 0.7},
            choices=["Good", "OK"],
            multi_choice=False,
        )

        answer = {"output": "choices", "data": "OK"}
        cell = runner.format_output(answer, row=SimpleNamespace())

        assert cell == {"score": 0.7, "choice": "OK"}
        assert runner._effective_choice_scores()["OK"] == 0.7

    @pytest.mark.parametrize(
        ("saved_scores", "expected"),
        [
            # "Good" got another score and "Bad" was removed since the binding
            # was saved, whatever their scores in it.
            ({"Good": 0.9, "Bad": 0}, {"Good": 1, "Fair": 0.5, "Poor": 0}),
            ({"Good": "x", "Bad": "x"}, {"Good": 1, "Fair": 0.5, "Poor": 0}),
            # A choice without a score of its own takes the binding's.
            ({"Unsure": 0.2}, {"Good": 1, "Fair": 0.5, "Poor": 0, "Unsure": 0.2}),
            ({"Unsure": "x"}, None),
        ],
    )
    def test_results_page_lists_only_the_evaluators_own_choices(
        self, saved_scores, expected
    ):
        pin = {
            "choice_scores": {"Good": 1, "Fair": 0.5, "Poor": 0},
            "config_snapshot": {"choices": ["Good", "Fair", "Poor", "Unsure"]},
            "binding_config": {"choice_scores": saved_scores},
        }

        assert pinned_choice_scores(pin) == expected

    @pytest.mark.parametrize("explicit_pin", [True, False])
    def test_results_page_lists_the_scores_the_run_used(self, explicit_pin):
        """Scores saved with a dataset's evaluation can be an old copy, also in
        the settings of the version it pins: the version's own scores count."""
        own = {"Good": 1.0, "Bad": 0.0}
        edited = {"Good": 0.9, "Bad": 0.0}
        template = SimpleNamespace(
            choice_scores=own, choices=["Good", "Bad"], multi_choice=False
        )
        version = SimpleNamespace(
            pk=uuid.uuid4(),
            config_snapshot={"choice_scores": edited},
            choice_scores=own,
            multi_choice=False,
        )
        metric = SimpleNamespace(
            config={"run_config": {"choice_scores": edited}},
            template=template,
            pinned_version=version,
        )
        runner = EvaluationRunner.__new__(EvaluationRunner)
        runner._get_effective_eval_config = lambda: {}
        runner._saved_choice_version = lambda: version if explicit_pin else None
        runner.user_eval_metric = metric
        runner.eval_template = template
        # What a recorded run of an experiment keeps of its evaluator.
        pin = {
            "evaluator_version_id": str(version.pk),
            "choice_scores": own,
            "binding_config": {"sha256": _digest(metric.config)},
            "explicit_pin": explicit_pin,
        }

        assert runner._effective_choice_scores() == own
        assert pinned_choice_scores(pin, metric) == own

    def test_a_decision_models_own_scores_are_recorded(self, monkeypatch):
        """A decision model scores its answer with the map saved with the
        evaluation: the recorded score is the one in the result cell."""
        monkeypatch.setattr(
            "model_hub.views.eval_runner.read_evaluation_column_types",
            lambda *_args, **_kwargs: {},
        )
        own = {"Good": 1.0, "OK": 0.5}
        config = {"run_config": {"model": "jev-latest", "choice_scores": own}}
        judge = SimpleNamespace(
            _choice_scores=own,
            format_result=lambda response, _template: {
                "score": own[response["data"]],
                "choice": response["data"],
            },
        )
        runner = EvaluationRunner.__new__(EvaluationRunner)
        runner.experiment_dataset = runner.optimize = None
        runner.user_eval_metric = SimpleNamespace(config=config)
        runner.eval_template = SimpleNamespace(
            choice_scores={"Good": 1.0, "OK": 0.7},
            choices=["Good", "OK"],
            multi_choice=False,
        )
        runner._get_effective_eval_config = lambda: {}
        runner._saved_choice_version = lambda: None
        runner.update_config_list_values = lambda *_args: {}
        runner._handle_api_call = lambda *_args: None
        runner._run_evaluation = lambda *_args: (None, None, None, None, judge, None)
        runner._format_response = lambda *_args, **_kwargs: {"data": "OK"}
        runner._emit_cell_usage = lambda *_args: None
        runner._error_localizer_enabled = lambda **_kwargs: False

        _, status, cell = runner._process_eval_result(
            SimpleNamespace(id="row", dataset_id="dataset"), {}
        )

        assert (status, cell) == ("pass", {"score": 0.5, "choice": "OK"})
        assert runner._effective_choice_scores() == own
        pin = {"choice_scores": {"Good": 1.0, "OK": 0.7}, "binding_config": config}
        assert pinned_choice_scores(pin) == own

    def test_error_localizer_enabled_honors_selected_row_override(self):
        runner = EvaluationRunner.__new__(EvaluationRunner)
        runner.user_eval_metric = SimpleNamespace(
            error_localizer=True,
            config={"run_config": {"error_localizer_enabled": False}},
            template=SimpleNamespace(error_localizer_enabled=True),
        )
        assert runner._error_localizer_enabled(selected_row=False) is True
        assert runner._error_localizer_enabled(selected_row=True) is False

    def test_defer_and_commit_http_result_cells(self):
        runner = EvaluationRunner.__new__(EvaluationRunner)
        runner.experiment_dataset = False
        runner.optimize = False
        called = []
        runner._create_reason_cell = lambda *args: called.append(args)

        row = SimpleNamespace(pk=uuid.uuid4())
        ds = SimpleNamespace(pk=uuid.uuid4())
        col = SimpleNamespace(pk=uuid.uuid4())

        assert (
            runner._defer_http_result_cell(
                "_create_reason_cell",
                row,
                (ds, col, row, {"reason": "r"}, "r", "COMPLETED"),
            )
            is False
        )

        token = _http_result_cells.set((runner, row.pk, []))
        try:
            payload = {"reason": "original"}
            assert (
                runner._defer_http_result_cell(
                    "_create_reason_cell",
                    row,
                    (ds, col, row, payload, "original", "COMPLETED"),
                )
                is True
            )
            payload["reason"] = "mutated"
            runner._commit_http_result_cells(ds, row, payload, "COMPLETED")
        finally:
            _http_result_cells.reset(token)

        assert len(called) == 1
        assert called[0][3]["reason"] == "original"

    def test_http_evaluation_fence_noop_without_context(self):
        with http_evaluation_write(None):
            pass

        @fence_http_evaluation_write
        def fn(self):
            return "ok"

        dummy = SimpleNamespace(source_configs={})
        assert fn(dummy) == "ok"

    def test_evaluation_connection_budget_decorator(self):
        @evaluation_connection_budget
        def work(x):
            return x * 2

        assert work(21) == 42

    def test_workflow_run_and_managed_judge_settlement(self):
        assert _workflow_run() is None
        assert _managed_judge_settlement(SimpleNamespace(model_route=None), []) is None
        fake_call = SimpleNamespace(summary=lambda: {"req_id": "1"})
        assert _managed_judge_settlement(
            SimpleNamespace(model_route=None), [fake_call]
        ) == [{"req_id": "1"}]

    def test_native_evaluation_runner_is_subclass_with_preview_helpers(self):
        assert issubclass(NativeEvaluationRunner, EvaluationRunner)
        runner = NativeEvaluationRunner.__new__(NativeEvaluationRunner)
        runner._native_live_pin = False
        runner._resolved_version = None
        runner.version_number = None
        runner._native_values = {"a": "hello world"}
        runner._native_types = {"a": "text"}
        runner.user_eval_metric = SimpleNamespace(pinned_version_id=None)
        assert runner._runs_version(None) is False
        assert runner._saved_choice_version() is None
        assert (
            runner._get_input_token_count(SimpleNamespace(cells={}), {"input": "a"})
            >= 0
        )
        assert runner._replace_dynamic_ids("col-1", {"col-1": "col-2"}) == "col-1"
