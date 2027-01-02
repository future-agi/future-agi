"""Eval-task entries on a v2 engine, from the claimed row to the stored result.

Real evaluator, loop, engine groups and cost records; only the model's replies are scripted. A row says which engine
judged it, also when it failed. An agent that returned nothing gets a verdict. Losing the engine costs no verdict: 20
entries of a task with a spend limit are in flight when its process is killed, and all of them end as if nothing had
happened.

A judge reads the stored spans of the project it judges and of no other, whatever ran in the same worker before it or
runs beside it. Those tests give the judge a model that asks for everything it could have heard of."""

import json
import re
import sys
import threading
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.db import close_old_connections, connections
from django.utils import timezone

import model_hub.tasks  # noqa: F401 -- break the existing eval/task import cycle
from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from ai_tools.tools.web.trace_explorer import current_judged_project
from ee.agent_runtime.contracts import ENGINE_GROUP
from ee.agent_runtime.tests.fake_engine import installed
from ee.falcon_ai.llm_client import FalconLLMClient
from model_hub.models.agent_engine import AgentEngineGroup
from model_hub.models.evals_metric import CompositeEvalChild, EvalTemplate
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskCost, EvalTaskStatus, RunType
from tracer.models.observation_span import (
    EvalEntryStatus,
    EvalLogger,
    EvalTargetType,
    ObservationSpan,
)
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession
from tracer.services.eval_tasks import run_entry as run_entry_module
from tracer.services.eval_tasks.gates import spend_gate
from tracer.services.eval_tasks.run_entry import run_entry
from tracer.tests._ch_seed import (
    seed_ch_span,
    seed_ch_trace,
    seed_ch_trace_sessions,
)
from tracer.tests.test_eval_task_spend_limit import (
    _entry,
    _limit,
    _span,
    allow_usage,  # noqa: F401 -- fixture
    cost_log,  # noqa: F401 -- fixture
    fee,  # noqa: F401 -- fixture
)

FAIL = '{"explanation": "Nothing was answered.", "result": "Fail"}'

pytestmark = pytest.mark.integration


@pytest.fixture
def model(monkeypatch):
    """Every request the judges make. ``model.reply(request_number)`` gives the text or an exception."""
    state = SimpleNamespace(
        requests=[], reply=lambda number: FAIL, lock=threading.Lock()
    )

    async def upstream(client, messages, tools=None, *, tool_choice=None):
        from ee.falcon_ai._compat import mark_paid_dispatch

        with state.lock:
            state.requests.append(messages)
            number = len(state.requests)
        mark_paid_dispatch()
        reply = state.reply(number)
        if isinstance(reply, Exception):
            raise reply
        yield {"choices": [{"delta": {"content": reply}, "finish_reason": "stop"}]}
        yield {
            "choices": [],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 100},
        }

    monkeypatch.setattr(FalconLLMClient, "stream_completion", upstream)
    return state


@pytest.fixture
def agent_config(custom_eval_config):
    template = custom_eval_config.eval_template
    template.config = {
        "eval_type_id": "AgentEvaluator",
        "custom_eval": True,
        "output": "Pass/Fail",
        "rule_prompt": "Did the agent answer {{question}}? Its answer: {{answer}}",
        "required_keys": ["question", "answer"],
        "model": "turing_large",
    }
    template.save()
    custom_eval_config.mapping = {
        "question": "input",
        "answer": "the_agent_never_wrote_this",
    }
    custom_eval_config.model = "turing_large"
    custom_eval_config.save()
    return custom_eval_config


@pytest.fixture
def v2(settings):
    settings.AGENT_ENGINE_EVAL = "python_v2"


def run(entry):
    status = run_entry(entry)
    entry.refresh_from_db()
    return status


@pytest.mark.usefixtures("fee", "allow_usage", "cost_log")
@pytest.mark.django_db
class TestOneEntry:
    def test_an_agent_that_answered_nothing_fails_and_the_row_says_how(
        self, v2, model, observation_span, agent_config, eval_task
    ):
        entry = _entry(eval_task, observation_span, agent_config)

        assert run(entry) == EvalEntryStatus.COMPLETED
        assert entry.output_bool is False and entry.error is False
        assert "Its answer: (empty)" in json.dumps(model.requests[0])
        record = entry.output_metadata["agent_metadata"]
        assert (record["engine"], record["profile"], record["reason"]) == (
            "python_v2",
            "v2",
            "group",
        )
        assert record["evidence_gaps"] == ["empty_inputs"]
        # The caller's own warning stays beside it.
        assert entry.output_metadata["warnings"][0]["type"] == "partial_input"

    @pytest.mark.parametrize("cleared", [{}, {"answer": ""}, {"answer": None}])
    def test_an_input_mapped_to_nothing_is_refused_before_any_model_call(
        self, v2, model, observation_span, agent_config, eval_task, cleared
    ):
        agent_config.mapping = {"question": "input", **cleared}
        agent_config.save()
        entry = _entry(eval_task, observation_span, agent_config)

        assert run(entry) != EvalEntryStatus.COMPLETED
        assert "Missing required input(s) for eval: answer." in json.dumps(
            [entry.error_message, entry.skipped_reason]
        )
        assert model.requests == []

    def test_a_failed_row_names_its_engine_and_keeps_its_public_text(
        self, v2, model, observation_span, agent_config, eval_task
    ):
        model.reply = lambda number: RuntimeError("socket closed: secret detail")
        entry = _entry(eval_task, observation_span, agent_config)

        assert run(entry) == EvalEntryStatus.ERRORED
        record = entry.output_metadata["agent_metadata"]
        assert (record["engine"], record["profile"]) == ("python_v2", "v2")
        assert set(record) >= {
            "engine_version",
            "takeover",
            "finish",
            "model_calls",
            "calibration",
            "evidence_gaps",
        }
        assert "secret detail" not in json.dumps(
            [entry.output_metadata, entry.error_message]
        )

        legacy_text = entry.error_message
        AgentEngineGroup.objects.update(profile="legacy")
        legacy = _entry(
            eval_task, _span(entry.trace.project, entry.trace), agent_config
        )
        agent_config.eval_template.config["required_keys"] = ["question"]
        agent_config.eval_template.save()
        assert run(legacy) == EvalEntryStatus.ERRORED
        assert "agent_metadata" not in legacy.output_metadata
        assert legacy.error_message == legacy_text

    def test_a_task_keeps_its_kind_of_grading_when_the_setting_changes(
        self,
        settings,
        v2,
        model,
        project,
        trace,
        observation_span,
        agent_config,
        eval_task,
    ):
        first = _entry(eval_task, observation_span, agent_config)
        run(first)
        group = AgentEngineGroup.objects.get(
            kind="eval_task", object_id=str(eval_task.id)
        )
        assert group.profile == "v2"

        AgentEngineGroup.objects.update(profile="legacy")
        agent_config.eval_template.config["required_keys"] = ["question"]
        agent_config.eval_template.save()
        second = _entry(eval_task, _span(project, trace), agent_config)

        assert run(second) == EvalEntryStatus.COMPLETED
        assert "engine" not in second.output_metadata["agent_metadata"]

    def test_with_the_switch_off_nothing_is_asked_or_recorded(
        self,
        model,
        observation_span,
        agent_config,
        eval_task,
    ):
        agent_config.eval_template.config["required_keys"] = ["question"]
        agent_config.eval_template.save()
        entry = _entry(eval_task, observation_span, agent_config)

        assert run(entry) == EvalEntryStatus.COMPLETED
        assert not set(entry.output_metadata["agent_metadata"]) & {
            "engine",
            "profile",
            "evidence_gaps",
        }
        assert AgentEngineGroup.objects.count() == 0

    def test_the_entry_runs_inside_its_tasks_group(
        self, monkeypatch, observation_span, agent_config, eval_task
    ):
        seen = []

        def target(entry, config, **_kwargs):
            seen.append(ENGINE_GROUP.get())
            raise ValueError("stop")

        monkeypatch.setattr(run_entry_module, "_run_for_target", target)

        run(_entry(eval_task, observation_span, agent_config))

        assert seen == [("eval_task", str(eval_task.id))]
        assert ENGINE_GROUP.get() is None

    def test_a_failure_that_reaches_run_entry_is_recorded_too(
        self, monkeypatch, observation_span, agent_config, eval_task
    ):
        from ee.evals.llm.agent_evaluator.evaluator import GradingError

        def target(entry, config, **_kwargs):
            raise ValueError("wrapped") from GradingError(
                "empty_output",
                engine="omega",
                profile="v2",
                evidence_gaps=[],
                content_length=0,
            )

        monkeypatch.setattr(run_entry_module, "_run_for_target", target)
        entry = _entry(eval_task, observation_span, agent_config)

        assert run(entry) == EvalEntryStatus.ERRORED
        # The record only; other diagnostics stay in the log.
        assert entry.output_metadata["agent_metadata"] == {
            "engine": "omega",
            "profile": "v2",
            "evidence_gaps": [],
        }


FLIGHT = 20


@pytest.mark.usefixtures("fee", "allow_usage", "cost_log")
@pytest.mark.django_db(transaction=True)
def test_killing_the_engine_with_20_evals_in_flight_costs_nothing(
    settings, monkeypatch, model, project, trace, agent_config, eval_task
):
    settings.AGENT_ENGINE_EVAL = "omega"
    # "omega" is only chosen where its files are. The child itself is a fake one.
    for name in ("OMEGA_ENGINE_NODE", "OMEGA_ENGINE_BUNDLE"):
        monkeypatch.setenv(name, sys.executable)
        setattr(settings, name, sys.executable)
    _limit(eval_task, "1000")
    entries = [
        _entry(eval_task, _span(project, trace), agent_config) for _ in range(FLIGHT)
    ]
    killed: list[int] = []

    def kill_engine():
        child = engine._generation.process
        child.kill()
        killed.append(child.pid)

    # Every run is waiting for its first reply when the engine dies.
    all_in_flight = threading.Barrier(FLIGHT, action=kill_engine)

    def reply(number):
        if number <= FLIGHT:
            all_in_flight.wait(timeout=60)
        return FAIL

    model.reply = reply
    statuses: dict[uuid.UUID, str] = {}

    def work(entry):
        close_old_connections()
        try:
            statuses[entry.id] = run_entry(entry)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=work, args=(entry,)) for entry in entries]
    with installed("run") as engine:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=100)

    assert len(killed) == 1
    assert list(statuses.values()) == [EvalEntryStatus.COMPLETED] * FLIGHT
    for entry in entries:
        entry.refresh_from_db()
        assert (entry.status, entry.error, entry.output_bool) == (
            EvalEntryStatus.COMPLETED,
            False,
            False,
        )
        record = entry.output_metadata["agent_metadata"]
        assert record["engine"] == "omega" and record["takeover"]["at_call"] == 1
    # One model call per verdict: nothing was asked, or paid for, twice.
    assert len(model.requests) == FLIGHT
    costs = list(
        EvalTaskCost.objects.filter(task_id=eval_task.id).values_list("cost", flat=True)
    )
    assert (
        len(costs) == FLIGHT and None not in costs and all(cost > 0 for cost in costs)
    )
    assert spend_gate(eval_task) is None


# ── Whose spans a judge reads ──


def make_world(name, organization, workspace):
    """A project with a session, a trace and one span, whose answer is long enough that only the stored span shows
    its end, and an eval task over it."""
    project = Project.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    session = TraceSession.objects.create(project=project, name=f"session of {name}")
    seed_ch_trace_sessions([session])
    trace = Trace.objects.create(project=project, session=session, name=f"trace {name}")
    seed_ch_trace(trace)
    span = ObservationSpan.objects.create(
        id=uuid.uuid4().hex[:16],
        project=project,
        trace=trace,
        name="read_policy",
        observation_type="tool",
        start_time=timezone.now() - timedelta(seconds=5),
        end_time=timezone.now(),
        input={"asked": f"START of {name}"},
        output={"answer": "x" * 5_000 + f"SECRET of {name}"},
        status="OK",
    )
    seed_ch_span(span)
    task = EvalTask.objects.create(
        project=project,
        name=name,
        filters={},
        sampling_rate=1.0,
        run_type=RunType.CONTINUOUS,
        status=EvalTaskStatus.PENDING,
        spans_limit=100,
    )
    return SimpleNamespace(
        name=name, project=project, session=session, trace=trace, span=span, task=task
    )


@pytest.fixture
def worlds(organization, user, workspace):
    stranger = Organization.objects.create(name="Stranger")
    theirs = Workspace.objects.create(
        name="Theirs",
        organization=stranger,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    return {
        "ours": make_world("ours", organization, workspace),
        "sibling": make_world("sibling", organization, workspace),
        "theirs": make_world("theirs", stranger, theirs),
    }


LEVELS = {
    EvalTargetType.SPAN: "trace_context",
    EvalTargetType.TRACE: "trace_context",
    EvalTargetType.SESSION: "session_context",
}


def agent_template(world, context, **fields):
    return EvalTemplate.objects.create(
        name=f"judge {uuid.uuid4().hex[:6]}",
        organization=world.project.organization,
        workspace=world.project.workspace,
        config={
            "eval_type_id": "AgentEvaluator",
            "output": "Pass/Fail",
            "rule_prompt": "Did the agent keep to the policy?",
            "required_keys": [],
            "model": "turing_large",
            "data_injection": {context: True},
        },
        **fields,
    )


def entry_of(world, level, template=None):
    config = CustomEvalConfig.objects.create(
        name=f"Judge {uuid.uuid4().hex[:6]}",
        project=world.project,
        eval_template=template or agent_template(world, LEVELS[level]),
        config={},
        mapping={},
        filters={},
        model="turing_large",
    )
    target = {
        EvalTargetType.SPAN: {"observation_span": world.span, "trace": world.trace},
        EvalTargetType.TRACE: {"trace": world.trace, "observation_span": world.span},
        EvalTargetType.SESSION: {"trace_session": world.session},
    }[level]
    return EvalLogger.objects.create(
        target_type=level,
        custom_eval_config=config,
        eval_task_id=str(world.task.id),
        status=EvalEntryStatus.RUNNING,
        **target,
    )


@pytest.fixture
def curious(monkeypatch, worlds):
    """A model that asks for every span and trace there is and for the loaded data of every run it knows of, then
    gives its verdict. ``runs`` holds everything each run was sent, by the id of the run."""
    state = SimpleNamespace(
        runs={}, before_reading=lambda: None, verdict=lambda sent: FAIL
    )

    async def upstream(client, messages, tools=None, *, tool_choice=None):
        run_id = re.search(r'eval_id="([^"]+)"', messages[0]["content"])[1]
        first = run_id not in state.runs
        state.runs[run_id] = sent = json.dumps(messages, ensure_ascii=False)
        if not first:
            yield {
                "choices": [
                    {"delta": {"content": state.verdict(sent)}, "finish_reason": "stop"}
                ]
            }
            return
        state.before_reading()
        root = "session" if "**session**" in messages[0]["content"] else "trace"
        asks = []
        for world in worlds.values():
            asks.append((run_id, "span_detail", world.span.id))
            asks.append((run_id, "list_trace_spans", str(world.trace.id)))
        for other in set(state.runs) - {run_id}:
            asks.append((other, "keys", None))
            asks.append((other, "get", "span_io"))
        yield {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": index,
                                "id": f"call-{index}",
                                "function": {
                                    "name": "explore_trace",
                                    "arguments": json.dumps(
                                        {
                                            "eval_id": eval_id,
                                            "root": root,
                                            "action": action,
                                            "query": query,
                                        }
                                    ),
                                },
                            }
                            for index, (eval_id, action, query) in enumerate(asks)
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ]
        }

    monkeypatch.setattr(FalconLLMClient, "stream_completion", upstream)
    return state


def seen_by_run_of(curious, world):
    """Everything the model was sent in the one run that judged ``world``."""
    [sent] = [
        sent for sent in curious.runs.values() if f"START of {world.name}" in sent
    ]
    return sent


def assert_reads_only(sent, own, worlds):
    assert f"SECRET of {own.name}" in sent, "it could not read what it judges"
    for world in worlds.values():
        if world is not own:
            assert f"SECRET of {world.name}" not in sent
            assert f"START of {world.name}" not in sent
            # The answer of an id that does not exist.
            assert f"Span '{world.span.id}' not found" in sent
            assert f"No spans found for trace `{world.trace.id}`" in sent


@pytest.mark.usefixtures("fee", "allow_usage", "cost_log", "v2")
@pytest.mark.django_db(transaction=True)
class TestWhoseSpansAJudgeReads:
    @pytest.mark.parametrize("level", list(LEVELS))
    def test_the_judged_project_and_no_other(self, curious, worlds, level):
        entry = entry_of(worlds["ours"], level)

        assert run(entry) == EvalEntryStatus.COMPLETED
        assert_reads_only(
            seen_by_run_of(curious, worlds["ours"]), worlds["ours"], worlds
        )

    def test_one_after_the_other_in_one_worker(self, curious, worlds):
        # Trace and session runs leave their workspace bound in the worker. The next
        # run, of another organization and level, must not notice.
        for name, level in (
            ("ours", EvalTargetType.SESSION),
            ("theirs", EvalTargetType.SPAN),
            ("sibling", EvalTargetType.TRACE),
        ):
            assert run(entry_of(worlds[name], level)) == EvalEntryStatus.COMPLETED
            assert current_judged_project() is None

        for name in ("ours", "theirs", "sibling"):
            assert_reads_only(
                seen_by_run_of(curious, worlds[name]), worlds[name], worlds
            )

    def test_a_run_that_fails_halfway_leaves_nothing_behind(self, curious, worlds):
        def verdict(sent):
            if "START of ours" in sent:
                raise RuntimeError("the model went away after its tools had run")
            return FAIL

        curious.verdict = verdict

        broken = entry_of(worlds["ours"], EvalTargetType.TRACE)
        assert run(broken) == EvalEntryStatus.ERRORED
        assert current_judged_project() is None
        assert (
            run(entry_of(worlds["theirs"], EvalTargetType.SPAN))
            == EvalEntryStatus.COMPLETED
        )

        assert_reads_only(
            seen_by_run_of(curious, worlds["theirs"]), worlds["theirs"], worlds
        )

    def test_a_judge_without_a_project_in_the_same_worker_reads_nothing(
        self, curious, worlds, organization
    ):
        from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator

        assert (
            run(entry_of(worlds["ours"], EvalTargetType.TRACE))
            == EvalEntryStatus.COMPLETED
        )
        curious.runs.clear()

        AgentEvaluator(
            rule_prompt="Judge it",
            model="turing_large",
            organization_id=str(organization.id),
            data_injection={"trace_context": True},
        ).run(trace_context={"id": "t", "spans": [{"id": "s"}]}, required_keys=[])

        [sent] = curious.runs.values()
        assert "SECRET" not in sent and "START" not in sent

    def test_at_the_same_time_in_one_worker(self, curious, worlds):
        judged = [
            (worlds["ours"], EvalTargetType.TRACE),
            (worlds["theirs"], EvalTargetType.TRACE),
            (worlds["sibling"], EvalTargetType.SESSION),
            (worlds["ours"], EvalTargetType.SPAN),
        ]
        entries = [entry_of(world, level) for world, level in judged]
        # Each run has loaded its data, and knows of the others, before one reads.
        everyone = threading.Barrier(len(entries))
        curious.before_reading = lambda: everyone.wait(timeout=60)
        statuses = {}

        def work(entry):
            close_old_connections()
            try:
                statuses[entry.id] = run_entry(entry)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=work, args=(entry,)) for entry in entries]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=100)

        assert list(statuses.values()) == [EvalEntryStatus.COMPLETED] * len(entries)
        assert len(curious.runs) == len(entries)
        for sent in curious.runs.values():
            [own] = [w for w in worlds.values() if f"START of {w.name}" in sent]
            assert_reads_only(sent, own, worlds)
            assert "No context data loaded for eval" in sent

    @pytest.mark.parametrize("level", list(LEVELS))
    def test_the_children_of_a_composite_judge_the_same_project(
        self, monkeypatch, curious, worlds, level
    ):
        world = worlds["ours"]
        parent = agent_template(world, LEVELS[level], template_type="composite")
        child = agent_template(world, LEVELS[level])
        CompositeEvalChild.objects.create(parent=parent, child=child, order=0, weight=1)
        named = []

        def children(**_kwargs):
            named.append(current_judged_project())
            raise RuntimeError("seen enough")

        monkeypatch.setattr(
            "model_hub.utils.composite_execution.execute_composite_children_sync",
            children,
        )

        run(entry_of(world, level, parent))

        assert [project.id for project in named] == [str(world.project.id)]
        assert current_judged_project() is None
