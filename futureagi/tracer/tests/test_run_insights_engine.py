"""A report over a run's calls runs on the built-in engine, whatever agent is
configured, and is billed as any Insights report is. Only the model's reply
and the embeddings are faked, at the provider client; every stage is real."""

# ruff: noqa: F811 (fixtures are imported and used by name)

from __future__ import annotations

import json
import re
import time

import pytest
from rest_framework import status

pytest.importorskip("ee.agenthub.insights")

from ee.agenthub.insights import agent, billing, llm, pipeline  # noqa: E402
from ee.usage.schemas.events import CheckResult  # noqa: E402
from simulate.models.test_execution import CallExecution  # noqa: E402
from tracer.models.insights import InsightConfig, InsightRun, InsightUnit  # noqa: E402
from tracer.tests.run_insight_support import (  # noqa: E402, F401
    chat_call,
    execution,
    make_execution,
    say,
)
from tracer.tests.test_insights_api import insight_enabled  # noqa: E402, F401
from tracer.tests.test_insights_billing import billing_config  # noqa: E402, F401
from tracer.tests.test_insights_pipeline import (  # noqa: E402
    FakeModel,
    fake_embeddings,
)
from tracer.tests.test_run_insights import SPEC, at, calls_of, launch, made  # noqa: E402


class CallModel(FakeModel):
    """The fake model of the pipeline tests, quoting only what a customer said
    (a call has no tool results)."""

    def extract(self, prompt):
        reply = super().extract(prompt)
        content = prompt.split("<content>", 1)[1].split("</content>", 1)[0]
        unit_id = re.search(r"unit=(\S+)", content).group(1)
        theme = re.search(r"theme=(\w+)", content).group(1)
        if reply["evidence"]:
            reply["failure_basis"] = "shown"
            reply["evidence"] = [
                {"quote": f"help unit={unit_id}", "supports": "summary"},
                {"quote": f"theme={theme}", "supports": "failure"},
            ]
        return reply


@pytest.fixture
def agent_is_set(settings, monkeypatch):
    """An agent's address is configured, and any call to it fails the test."""
    settings.INSIGHTS_AGENT_URL = "http://agent.invalid"
    asked = []

    def refuse(*args, **kwargs):
        asked.append(args[:2])
        raise AssertionError("the agent was called")

    for name in ("_send", "_send_cancellable", "_post", "_health"):
        monkeypatch.setattr(agent, name, refuse)
    monkeypatch.setattr("httpx.stream", refuse)
    monkeypatch.setattr("httpx.Client", refuse)
    assert agent.enabled()
    return asked


@pytest.fixture
def provider(monkeypatch):
    """The model at the provider client: replies as JSON, priced at nothing."""
    from agentic_eval.core.embeddings import serving_client

    model = CallModel()

    def complete(messages, model_name, max_tokens, temperature):
        reply = model(messages[0]["content"], messages[1]["content"], tier="x")
        return json.dumps(reply), 0.0, 10, 5

    monkeypatch.setattr(llm, "_complete", complete)
    monkeypatch.setattr(pipeline, "check_setup", lambda: None)
    monkeypatch.setattr(serving_client, "serving_available", lambda: True)
    monkeypatch.setattr("tracer.queries.eval_clustering.embed_texts", fake_embeddings)
    return model


def themed_calls(execution, **counts):
    made_ = []
    for theme, count in counts.items():
        for _ in range(count):
            call = chat_call(execution)
            say(call, "user", f"help unit={call.id} theme={theme}")
            say(call, "assistant", "Let me look into that.")
            made_.append(call)
    return made_


def ids_of(calls):
    return [str(c.id) for c in calls]


@pytest.mark.django_db(transaction=True)
class TestBuiltInEngine:
    def test_a_report_finishes_on_the_built_in_engine_beside_an_agent(
        self, auth_client, execution, agent_is_set, provider, insight_enabled
    ):
        from tfc.middleware.workspace_context import clear_workspace_context

        calls = themed_calls(execution, order=8, human=8)
        result = made(launch(auth_client, execution))
        run = InsightRun.objects.get(id=result["run_id"])
        assert run.settings["engine"] == {"kind": "builtin", "version": "builtin/v1"}
        assert insight_enabled == [run.id]
        clear_workspace_context()
        run_id = str(run.id)
        ready = pipeline.prepare(run_id)
        pipeline.extract_batch(run_id, ready)
        retry = pipeline.retry_failed(run_id)
        if retry:
            pipeline.extract_batch(run_id, retry)
        pipeline.organise(run_id)
        pipeline.finish(run_id)
        run.refresh_from_db()
        assert run.status == "completed", run.error
        assert run.result["engine"] == {"kind": "builtin", "version": "builtin/v1"}
        assert run.analysed_count == 16
        assert {u.unit_id for u in InsightUnit.objects.filter(run=run)} == set(
            ids_of(calls)
        )
        # The agent was never asked, at any stage.
        assert agent_is_set == []
        # Findings quote the customer's own words, and only those.
        for finding in run.result["summary"]["findings"]:
            for quote in finding.get("evidence", []):
                unit = InsightUnit.objects.get(run=run, unit_id=quote["unit_id"])
                assert quote["quote"] in unit.content
        # The unit text is what the engine reads: User and Assistant lines.
        sample = InsightUnit.objects.filter(run=run).first()
        assert sample.content.startswith("User: help unit=")
        assert [x for x in sample.content.splitlines() if x][1] == (
            "Assistant: Let me look into that."
        )
        assert sample.metrics["calls"] == 1

        served = auth_client.get(at(execution, f"runs/{run.id}/"))
        assert served.status_code == status.HTTP_200_OK
        assert served.json()["result"]["unread_count"] == 0
        assert served.json()["result"]["unit"] == "calls"

    def test_a_preview_and_a_question_make_no_agent_call(
        self, auth_client, execution, agent_is_set, provider
    ):
        calls = themed_calls(execution, order=3)
        preview = auth_client.post(
            at(execution, "preview/"),
            {"config": SPEC, "call_ids": ids_of(calls)[:2]},
            format="json",
        )
        assert preview.status_code == status.HTTP_200_OK, preview.content
        assert len(preview.json()["result"]["units"]) == 2
        assert agent_is_set == []

    def test_a_call_that_cannot_be_read_is_counted_apart_from_one_with_no_transcript(
        self, auth_client, execution, provider
    ):
        from tfc.middleware.workspace_context import clear_workspace_context

        themed_calls(execution, order=7, human=7)
        chat_call(execution)  # no transcript at all
        gone = chat_call(execution, ("user", "help unit=g theme=order"))
        result = made(launch(auth_client, execution))
        # The call is deleted between the launch and the first stage.
        CallExecution.objects.filter(id=gone.id).update(deleted=True)
        clear_workspace_context()
        pipeline.prepare(result["run_id"])
        states = {
            u.unit_id: u.status
            for u in InsightUnit.objects.filter(run_id=result["run_id"])
        }
        empty = [k for k, v in states.items() if v == "skipped"]
        assert len(empty) == 1
        assert states[str(gone.id)] == "unread"
        run = InsightRun.objects.get(id=result["run_id"])
        assert run.progress["unread"] == 1
        detail = auth_client.get(at(execution, f"runs/{run.id}/")).json()["result"]
        assert detail["unread_count"] == 1
        assert detail["skipped_count"] == 1

    def test_prepare_reads_calls_through_their_run_and_observe_as_before(
        self, auth_client, execution, observe_project, monkeypatch
    ):
        from tfc.middleware.workspace_context import clear_workspace_context

        seen = []

        def load(unit, project_id, unit_ids, since, until, **options):
            seen.append((unit, {"since": since, "until": until, **options}))
            return {}

        monkeypatch.setattr(pipeline, "load_units", load)
        monkeypatch.setattr(pipeline, "check_setup", lambda: None)
        calls_of(execution, 2)
        run_id = made(launch(auth_client, execution))["run_id"]
        config = InsightConfig.objects.create(
            project=observe_project,
            organization=observe_project.organization,
            workspace=observe_project.workspace,
            name="o",
            unit="sessions",
            lens="failures",
            question="Why?",
            sample_size=5,
        )
        observed = pipeline.create_run(
            config=config,
            scope={},
            population=[{"id": "s1"}],
            sample_size=1,
            user=None,
            engine={"kind": "builtin", "version": "builtin/v1"},
            retention_cutoff=None,
        )
        clear_workspace_context()
        pipeline.prepare(run_id)
        pipeline.prepare(str(observed.id))
        by_unit = dict(seen)
        assert by_unit["calls"]["test_execution_id"] == str(execution.id)
        assert set(by_unit["sessions"]) == {"since", "until"}

    def test_prepare_for_five_hundred_calls_takes_far_less_than_its_bound(
        self, auth_client, execution, provider
    ):
        from tfc.middleware.workspace_context import clear_workspace_context

        for _ in range(500):
            call = chat_call(execution)
            for turn in range(10):
                say(
                    call,
                    "user" if turn % 2 == 0 else "assistant",
                    f"unit={call.id} message {turn} of a conversation",
                )
        result = made(launch(auth_client, execution))
        clear_workspace_context()
        started = time.monotonic()
        ready = pipeline.prepare(result["run_id"])
        elapsed = time.monotonic() - started
        print(f"PREPARE_500_CALLS_SECONDS={elapsed:.1f}")
        assert len(ready) == 500
        # The stage's bound is 5 minutes; half of it is the line.
        assert elapsed < 150


@pytest.mark.django_db
@pytest.mark.usefixtures("billing_config")
class TestEstimateAndBilling:
    @pytest.fixture(autouse=True)
    def on_cloud(self, monkeypatch):
        from ee.usage.deployment import DeploymentMode

        monkeypatch.setattr(DeploymentMode, "is_cloud", staticmethod(lambda: True))
        monkeypatch.setattr(
            "ee.usage.services.metering.check_usage",
            lambda org_id, event_type, amount=1: CheckResult(allowed=True),
        )

    def test_the_estimate_is_the_launch_check_for_the_same_engine(
        self, auth_client, execution, agent_is_set, monkeypatch
    ):
        from tracer.views import insights as observe

        asked = []
        real = observe._sizing

        def sizing(unit, project=None, engine=None):
            asked.append((unit, (engine or {}).get("kind")))
            return real(unit, project, engine)

        monkeypatch.setattr(observe, "_sizing", sizing)
        calls_of(execution, 6)
        auth_client.post(at(execution, "estimate/"), {}, format="json")
        auth_client.post(at(execution, "runs/"), {"config": SPEC}, format="json")
        # Both sized for the built-in engine, with an agent configured.
        assert set(asked) == {("calls", "builtin")}
        assert len(asked) >= 2

    def test_a_report_is_charged_as_an_observe_report_once(
        self, auth_client, execution, monkeypatch
    ):
        emitted = []
        monkeypatch.setattr("ee.usage.services.emitter.emit", emitted.append)
        calls_of(execution, 2)
        run = InsightRun.objects.get(id=made(launch(auth_client, execution))["run_id"])
        InsightRun.objects.filter(id=run.id).update(cost_usd=0.42)
        run.refresh_from_db()
        assert billing.charge_run(run) == billing.credits(0.42)
        billing.charge_run(run)
        first, again = emitted
        assert first.event_type == "insights_report"
        assert first.properties["source"] == "insights_report"
        assert first.properties["source_id"] == str(run.id)
        assert first.event_id == again.event_id

    def test_a_question_goes_through_the_one_shared_function(self):
        from tracer.views import insights as observe
        from tracer.views import run_insights

        assert callable(observe.answer_report_question)
        import inspect

        assert "observe.answer_report_question" in inspect.getsource(
            run_insights.RunInsightAskView
        )
        assert "answer_report_question" in inspect.getsource(observe.InsightRunAskView)
