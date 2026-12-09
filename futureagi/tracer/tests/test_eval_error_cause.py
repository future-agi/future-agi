"""A trace eval that failed because the code sandbox could not run it keeps
that cause, as a code and the sandbox's own sentence, so the trace's Evals tab
can say what happened and where to fix it instead of a bare "Error"."""

import pytest

from agentic_eval.core_evals.fi_utils.code_sandbox_cause import (
    code_sandbox_cause,
    code_sandbox_error_code,
)
from agentic_eval.core_evals.fi_utils.exceptions import (
    CodeEvalInternalServiceError,
    CodeEvalSetupError,
    CustomCodeEvalPausedError,
)
from agentic_eval.core_evals.fi_utils.sandbox import (
    EXECUTOR_NO_NODE_MESSAGE,
    EXECUTOR_SANDBOX_REMAP_MESSAGE,
    EXECUTOR_SANDBOX_UNAVAILABLE_MESSAGE,
    EXECUTOR_TOKEN_REFUSED,
    EXECUTOR_TOKEN_SHORT_MESSAGE,
    EXECUTOR_TOKEN_UNSET_MESSAGE,
    EXECUTOR_UNAVAILABLE_MESSAGE,
)
from tracer.models.observation_span import EvalEntryStatus, EvalLogger, EvalTargetType
from tracer.services.clickhouse.v2.query_builders.trace_detail import (
    _eval_error_fields,
)
from tracer.services.eval_tasks.run_entry import run_entry


class TestCodeSandboxCause:
    @pytest.mark.parametrize(
        ("message", "code"),
        [
            (EXECUTOR_UNAVAILABLE_MESSAGE, "EXECUTOR_UNREACHABLE"),
            (EXECUTOR_TOKEN_UNSET_MESSAGE, "API_TOKEN_UNSET"),
            (EXECUTOR_TOKEN_SHORT_MESSAGE, "API_TOKEN_SHORT"),
            (EXECUTOR_SANDBOX_UNAVAILABLE_MESSAGE, "SANDBOX_UNAVAILABLE"),
            (EXECUTOR_SANDBOX_REMAP_MESSAGE, "SANDBOX_UNAVAILABLE"),
            (EXECUTOR_NO_NODE_MESSAGE, "NODE_UNAVAILABLE"),
        ],
    )
    def test_a_sandbox_setup_error_is_named_by_its_code(self, message, code):
        assert code_sandbox_cause(CodeEvalSetupError(message)) == {
            "code": code,
            "reason": message,
        }

    def test_the_cause_is_found_behind_a_wrapping_error(self):
        try:
            try:
                raise CodeEvalSetupError(EXECUTOR_UNAVAILABLE_MESSAGE)
            except CodeEvalSetupError as inner:
                raise ValueError("Evaluation failed") from inner
        except ValueError as outer:
            cause = code_sandbox_cause(outer)
        assert cause == {
            "code": "EXECUTOR_UNREACHABLE",
            "reason": EXECUTOR_UNAVAILABLE_MESSAGE,
        }

    def test_an_executor_that_refuses_this_apps_token_is_a_sandbox_cause(self):
        error = ValueError(
            "Code eval input validation failed: Code executor error: "
            f"{EXECUTOR_TOKEN_REFUSED}"
        )
        assert code_sandbox_cause(error) == {
            "code": "API_TOKEN_REFUSED",
            "reason": EXECUTOR_TOKEN_REFUSED,
        }

    @pytest.mark.parametrize(
        "error",
        [
            ValueError("Code eval input validation failed: division by zero"),
            ValueError(
                "Code eval input validation failed: Runtime error: "
                f"{EXECUTOR_UNAVAILABLE_MESSAGE}"
            ),
            RuntimeError("engine down"),
            CustomCodeEvalPausedError("Custom code evaluations are paused."),
            CodeEvalInternalServiceError(
                f"Calls an internal service. {EXECUTOR_UNAVAILABLE_MESSAGE}"
            ),
        ],
    )
    def test_other_errors_have_no_sandbox_cause(self, error):
        assert code_sandbox_cause(error) is None

    def test_a_stored_message_names_its_code(self):
        stored = f"Error during evaluation: {EXECUTOR_TOKEN_UNSET_MESSAGE}"
        assert code_sandbox_error_code(stored) == "API_TOKEN_UNSET"
        assert code_sandbox_error_code("Error during evaluation: boom") is None
        assert code_sandbox_error_code(None) is None


class TestTraceDetailErrorFields:
    def test_an_errored_row_carries_its_message_and_sandbox_code(self):
        row = {
            "error_message": f"Error during evaluation: {EXECUTOR_UNAVAILABLE_MESSAGE}"
        }
        assert _eval_error_fields(row, None, is_errored=True) == {
            "error_code": "EXECUTOR_UNREACHABLE",
            "error_message": row["error_message"],
        }

    def test_the_code_is_read_from_the_explanation_without_a_message(self):
        explanation = f"Error during evaluation: {EXECUTOR_SANDBOX_REMAP_MESSAGE}"
        assert _eval_error_fields({}, explanation, is_errored=True) == {
            "error_code": "SANDBOX_UNAVAILABLE",
            "error_message": None,
        }

    def test_another_error_keeps_its_message_without_a_code(self):
        row = {"error_message": "Error during evaluation: engine down"}
        assert _eval_error_fields(row, None, is_errored=True) == {
            "error_code": None,
            "error_message": "Error during evaluation: engine down",
        }

    def test_a_row_that_did_not_error_has_neither(self):
        row = {"error_message": EXECUTOR_UNAVAILABLE_MESSAGE}
        assert _eval_error_fields(row, None, is_errored=False) == {
            "error_code": None,
            "error_message": None,
        }


@pytest.mark.integration
@pytest.mark.django_db
class TestRunEntryStoresTheSandboxCause:
    def test_an_unreachable_executor_is_stored_on_the_eval_result(
        self,
        monkeypatch,
        observation_span,
        custom_eval_config,
        eval_task,
        stub_cost_log,
    ):
        entry = EvalLogger.objects.create(
            target_type=EvalTargetType.SPAN,
            observation_span=observation_span,
            trace=observation_span.trace,
            custom_eval_config=custom_eval_config,
            eval_task_id=str(eval_task.id),
            status=EvalEntryStatus.RUNNING,
        )

        def _executor_down(*a, **k):
            try:
                raise CodeEvalSetupError(EXECUTOR_UNAVAILABLE_MESSAGE)
            except CodeEvalSetupError as inner:
                raise RuntimeError("Evaluation failed") from inner

        monkeypatch.setattr(
            "evaluations.engine.run_eval", _executor_down, raising=False
        )
        monkeypatch.setattr(
            "evaluations.engine.runner.run_eval", _executor_down, raising=False
        )
        assert run_entry(entry) == EvalEntryStatus.ERRORED

        stored = (
            EvalLogger.objects.filter(
                observation_span=observation_span,
                custom_eval_config=custom_eval_config,
                error=True,
            )
            .order_by("-created_at")
            .first()
        )
        assert stored is not None
        assert EXECUTOR_UNAVAILABLE_MESSAGE in (stored.error_message or "")
        assert "Evaluation failed" not in (stored.error_message or "")
        assert (stored.output_metadata or {}).get("error_code") == (
            "EXECUTOR_UNREACHABLE"
        )
        assert code_sandbox_error_code(stored.error_message) == "EXECUTOR_UNREACHABLE"
