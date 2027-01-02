"""A v2 judge reads the same evidence in an eval task as in Test Evaluation, whatever the task setting says.

With AGENT_EVAL_CONTEXT_DIGEST_TASKS off, a task hands its judge the ids of the spans and nothing of their content. The
builders below and the evaluator ask for the engine separately, so they must come to the same answer."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

import model_hub.tasks  # noqa: F401 -- break the existing eval/task import cycle
from ee.agent_runtime.contracts import EngineChoice
from tracer.tests.test_eval_native_cost_coverage import START
from tracer.tests.test_eval_task_context_digest import (
    ALL_FLAGS,
    ORG,
    PROJECT,
    SESSION,
    TRACES,
    _eval_span,
    _project,
    _template,
    digest_off,  # noqa: F401 -- fixture
    digest_on,  # noqa: F401 -- fixture
    reader,  # noqa: F401 -- fixture
)
from tracer.utils.eval import (
    SPAN_CONTEXT_IO_MAX_CHARS,
    session_eval_contexts,
    span_eval_contexts,
    task_context_digest_enabled,
    trace_eval_contexts,
)

pytestmark = pytest.mark.unit

ASK = "model_hub.services.agent_engine_groups.engine_for_eval"
V2 = EngineChoice(name="python_v2", reason="setting")


@pytest.fixture
def engine():
    with patch(ASK, return_value=V2) as asked:
        yield asked


def _trace():
    return SimpleNamespace(
        id=TRACES[0],
        project_id=PROJECT,
        project=_project(),
        name="checkout",
        created_at=START,
        session=None,
    )


def _session():
    return SimpleNamespace(
        id=SESSION,
        project_id=PROJECT,
        project=_project(),
        name="synthetic",
        bookmarked=False,
        created_at=START,
    )


@pytest.mark.usefixtures("digest_off")
def test_a_v2_judge_turns_the_digest_on_for_its_organization(engine):
    assert task_context_digest_enabled(ORG) is True
    engine.assert_called_once_with(ORG)
    # Nobody named: the setting alone decides, as before.
    assert task_context_digest_enabled() is False


@pytest.mark.usefixtures("digest_off")
def test_a_legacy_judge_leaves_the_setting_alone(engine):
    engine.return_value = EngineChoice()

    assert task_context_digest_enabled(ORG) is False


@pytest.mark.usefixtures("digest_on")
def test_with_the_setting_on_no_engine_is_asked(engine):
    assert task_context_digest_enabled(ORG) is True
    engine.assert_not_called()


@pytest.mark.usefixtures("digest_off")
def test_a_build_without_the_agent_runtime_follows_the_setting(engine):
    with patch.dict("sys.modules", {"ee.agent_runtime.selection": None}):
        assert task_context_digest_enabled(ORG) is False
    engine.assert_not_called()


@pytest.mark.usefixtures("reader", "digest_off")
def test_every_level_carries_the_evidence_for_a_v2_judge(engine):
    span = span_eval_contexts(_eval_span(0), _template(), ALL_FLAGS)
    trace = trace_eval_contexts(_trace(), _eval_span(0), _template(), ALL_FLAGS)
    session = session_eval_contexts(_session(), _template(), ALL_FLAGS)

    for contexts in (span, trace):
        assert contexts["span_context"]["output"] == "It is complete."
        assert "span_io" in contexts["trace_context"]
    assert all(
        "span_io" in contexts["session_context"] for contexts in (span, trace, session)
    )
    assert {call.args for call in engine.call_args_list} == {(ORG,)}


@pytest.mark.usefixtures("reader", "digest_off")
def test_a_legacy_task_still_gets_ids_only(engine):
    engine.return_value = EngineChoice()

    contexts = span_eval_contexts(_eval_span(0), _template(), ALL_FLAGS)

    assert contexts["trace_context"] == {"id": TRACES[0], "span_id": "reply-0-0"}
    assert "output" not in contexts["span_context"]


@pytest.mark.usefixtures("reader", "digest_off")
def test_only_agent_evals_have_an_engine(engine):
    llm_judge = SimpleNamespace(
        config={"eval_type_id": "CustomPromptEvaluator"}, criteria=None
    )

    contexts = span_eval_contexts(_eval_span(0), llm_judge, ALL_FLAGS)

    assert contexts["trace_context"] == {"id": TRACES[0], "span_id": "reply-0-0"}
    engine.assert_not_called()


@pytest.mark.usefixtures("reader", "digest_on")
@pytest.mark.parametrize("choice, whole", [(V2, True), (EngineChoice(), False)])
def test_the_judged_span_is_whole_for_a_v2_judge_only(engine, choice, whole):
    engine.return_value = choice
    span = _eval_span(0)
    span.output = "x" * 12_416 + "the decisive line" + "y" * 12_000

    for contexts in (
        span_eval_contexts(span, _template(), ALL_FLAGS),
        trace_eval_contexts(_trace(), span, _template(), ALL_FLAGS),
    ):
        output = contexts["span_context"]["output"]
        if whole:
            assert output == span.output
        else:
            assert output.startswith("x" * SPAN_CONTEXT_IO_MAX_CHARS + " [clipped, ")
