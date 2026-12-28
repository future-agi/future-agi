"""A report over a run's calls runs on the built-in engine, whatever agent is
configured, and is billed as any Insights report is. Only the model's reply
and the embeddings are faked, at the provider client; every stage is real."""

# ruff: noqa: F811 (fixtures are imported and used by name)

from __future__ import annotations

import json
import re
import time
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status

pytest.importorskip("ee.agenthub.insights")

from ee.agenthub.insights import agent, billing, llm, pipeline  # noqa: E402
from ee.usage.schemas.events import CheckResult  # noqa: E402
from simulate.models.test_execution import CallExecution  # noqa: E402
from tracer.models.insights import InsightConfig, InsightRun, InsightUnit  # noqa: E402
from tracer.services.run_insights import PREVIEW_CANDIDATES  # noqa: E402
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
    (a call has no tool results), and answering a question on the report."""

    always_fails: set[str] = set()
    asked: list[str] = []

    def __call__(self, system, prompt, *, tier, **kwargs):
        from ee.agenthub.insights import report

        if system == report._ASK_SYSTEM:
            self.asked.append(prompt)
            return {
                "answer": [
                    {"text": "Orders fail most.", "unit_keys": [], "category_ids": []}
                ],
                "follow_ups": [],
            }
        return super().__call__(system, prompt, tier=tier, **kwargs)

    def extract(self, prompt):
        content = prompt.split("<content>", 1)[1].split("</content>", 1)[0]
        unit_id = re.search(r"unit=(\S+)", content).group(1)
        if unit_id in self.always_fails:
            raise llm.InsightModelError(
                "The analysis model is unavailable.", unavailable=True
            )
        reply = super().extract(prompt)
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

    def test_a_question_on_a_calls_report_beside_an_agent_is_answered_here(
        self, auth_client, execution, agent_is_set, provider
    ):
        """An agent is configured; the report's follow-up question is answered
        by the built-in engine, on the report's calls, and the agent is never
        asked."""
        from tfc.middleware.workspace_context import clear_workspace_context

        provider.asked = []
        themed_calls(execution, order=8, human=8)
        run_id = made(launch(auth_client, execution))["run_id"]
        clear_workspace_context()
        ready = pipeline.prepare(run_id)
        pipeline.extract_batch(run_id, ready)
        pipeline.organise(run_id)
        pipeline.finish(run_id)
        run = InsightRun.objects.get(id=run_id)
        assert run.status == "completed", run.error
        asked = auth_client.post(
            at(execution, f"runs/{run_id}/ask/"),
            {"question": "Which calls fail?"},
            format="json",
        )
        assert asked.status_code == status.HTTP_200_OK, asked.content
        assert [p["text"] for p in asked.json()["result"]["answer"]] == [
            "Orders fail most."
        ]
        assert agent_is_set == []
        (prompt,) = provider.asked
        assert "calls analysed." in prompt
        assert "users" not in prompt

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

    def test_a_preview_without_call_ids_skips_calls_with_no_transcript(
        self, auth_client, execution, agent_is_set, provider
    ):
        empty = [
            chat_call(execution, status=CallExecution.CallStatus.FAILED)
            for _ in range(3)
        ]
        themed = themed_calls(execution, order=3)
        base = timezone.now()
        for idx, call in enumerate(empty + themed):
            CallExecution.objects.filter(id=call.id).update(
                created_at=base + timedelta(seconds=idx)
            )
        preview = auth_client.post(
            at(execution, "preview/"),
            {"config": SPEC},
            format="json",
        )
        assert preview.status_code == status.HTTP_200_OK, preview.content
        units = preview.json()["result"]["units"]
        assert [u["unit_id"] for u in units] == ids_of(themed)
        assert agent_is_set == []

    def test_a_preview_candidate_scan_stops_at_three_and_respects_cap(
        self,
        auth_client,
        execution,
        agent_is_set,
        provider,
        organization,
        workspace,
        user,
        monkeypatch,
    ):
        from simulate.services import call_evidence

        real_read = call_evidence.read_call_evidence
        seen: list[tuple[str, int | None]] = []

        def recording_read(call, kinds, **kwargs):
            shared = kwargs.get("shared")
            seen.append((str(call.id), id(shared) if shared is not None else None))
            return real_read(call, kinds, **kwargs)

        monkeypatch.setattr(call_evidence, "read_call_evidence", recording_read)

        # Case A: PREVIEW_CANDIDATES empty calls before one themed call.
        empty = [
            chat_call(execution, status=CallExecution.CallStatus.FAILED)
            for _ in range(PREVIEW_CANDIDATES)
        ]
        after_cap = themed_calls(execution, order=1)
        base = timezone.now()
        for idx, call in enumerate(empty + after_cap):
            CallExecution.objects.filter(id=call.id).update(
                created_at=base + timedelta(seconds=idx)
            )
        capped = auth_client.post(
            at(execution, "preview/"),
            {"config": SPEC},
            format="json",
        )
        assert capped.status_code == status.HTTP_200_OK, capped.content
        assert capped.json()["result"]["units"] == []
        assert [cid for cid, _ in seen] == ids_of(empty)
        assert len({sid for _, sid in seen}) == 1

        # Case B: two empty calls, four themed calls, then trailing empty calls.
        seen.clear()
        other = make_execution(organization, workspace, user, name="Stop")
        lead_empty = [
            chat_call(other, status=CallExecution.CallStatus.FAILED) for _ in range(2)
        ]
        themed = themed_calls(other, order=4)
        tail_empty = [
            chat_call(other, status=CallExecution.CallStatus.FAILED) for _ in range(2)
        ]
        for idx, call in enumerate(lead_empty + themed + tail_empty):
            CallExecution.objects.filter(id=call.id).update(
                created_at=base + timedelta(seconds=idx)
            )
        stopped = auth_client.post(
            at(other, "preview/"),
            {"config": SPEC},
            format="json",
        )
        assert stopped.status_code == status.HTTP_200_OK, stopped.content
        units = stopped.json()["result"]["units"]
        assert [u["unit_id"] for u in units] == ids_of(themed[:3])
        scanned_ids = [cid for cid, _ in seen]
        assert str(themed[3].id) not in scanned_ids
        assert all(str(c.id) not in scanned_ids for c in tail_empty)
        # First 5 reads are preview_call_ids (2 empty + 3 themed) sharing one memo.
        assert scanned_ids[:5] == ids_of(lead_empty + themed[:3])
        assert len({sid for _, sid in seen[:5]}) == 1

    def test_a_call_that_cannot_be_read_is_counted_apart_from_one_with_no_transcript(
        self, auth_client, execution, provider, monkeypatch
    ):
        from tfc.middleware.workspace_context import clear_workspace_context

        themed_calls(execution, order=7, human=7)
        chat_call(execution)  # no transcript at all
        gone = chat_call(execution, ("user", "help unit=g theme=order"))
        result = made(launch(auth_client, execution))
        # The call is deleted between the launch and the first stage.
        CallExecution.objects.filter(id=gone.id).update(deleted=True)
        clear_workspace_context()
        logged = []
        monkeypatch.setattr(
            pipeline.logger, "info", lambda event, **kw: logged.append((event, kw))
        )
        pipeline.prepare(result["run_id"])
        # One line per prepare, the count for each reason and no call text.
        lines = [kw for event, kw in logged if event == "insight_calls_unread"]
        assert lines == [
            {
                "run_id": result["run_id"],
                "unread": 1,
                "not_found": 1,
                "refused": 0,
                "store_failed": 0,
            }
        ]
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

    def test_what_a_finished_report_serves_adds_up_to_its_sample(
        self, auth_client, execution, provider
    ):
        """A call of each kind: read and kept, read and left out, failed,
        with no transcript, and unreadable. What the detail serves adds up to
        the sample; the stored result keeps Observe's shape (no unread)."""
        from tfc.middleware.workspace_context import clear_workspace_context

        themed_calls(execution, order=8, human=8, quiet=2)
        (broken,) = themed_calls(execution, order=1)
        chat_call(execution)  # no transcript at all
        gone = chat_call(execution, ("user", "help unit=g theme=order"))
        result = made(launch(auth_client, execution))
        CallExecution.objects.filter(id=gone.id).update(deleted=True)
        provider.always_fails = {str(broken.id)}
        clear_workspace_context()
        run_id = result["run_id"]
        ready = pipeline.prepare(run_id)
        pipeline.extract_batch(run_id, ready)
        retry = pipeline.retry_failed(run_id)
        if retry:
            pipeline.extract_batch(run_id, retry)
        pipeline.organise(run_id)
        pipeline.finish(run_id)
        run = InsightRun.objects.get(id=run_id)
        assert run.status == "completed", run.error
        assert run.sample_size == 21
        assert "unread" not in run.result
        assert {"excluded", "failed", "skipped"} <= set(run.result)

        served = auth_client.get(at(execution, f"runs/{run_id}/")).json()["result"]
        counts = {
            name: served[name]
            for name in (
                "analysed_count",
                "excluded_count",
                "failed_count",
                "skipped_count",
                "unread_count",
            )
        }
        assert counts == {
            "analysed_count": 16,
            "excluded_count": 2,
            "failed_count": 1,
            "skipped_count": 1,
            "unread_count": 1,
        }
        assert sum(counts.values()) == served["sample_size"] == 21

    def test_a_report_whose_every_call_is_unreadable_fails_saying_nothing_could_be_read(
        self, auth_client, execution, provider
    ):
        from tfc.middleware.workspace_context import clear_workspace_context

        calls = themed_calls(execution, order=3)
        result = made(launch(auth_client, execution))
        CallExecution.objects.filter(id__in=[c.id for c in calls]).update(deleted=True)
        clear_workspace_context()
        run_id = result["run_id"]
        assert pipeline.prepare(run_id) == []
        with pytest.raises(llm.InsightModelError) as raised:
            pipeline.organise(run_id)
        pipeline.fail(run_id, str(raised.value))
        run = InsightRun.objects.get(id=run_id)
        assert run.status == "failed"
        assert run.error == "Nothing could be read from these items."
        assert run.progress["unread"] == 3
        served = auth_client.get(at(execution, f"runs/{run_id}/")).json()["result"]
        assert served["status"] == "failed"
        assert served["unread_count"] == served["sample_size"] == 3
        assert served["skipped_count"] == 0
        assert "transcript" not in (served["error"] or "")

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

        def sizing(unit, project=None, engine=None, **step):
            asked.append((unit, (engine or {}).get("kind")))
            return real(unit, project, engine, **step)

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

    def test_a_credit_refusal_offers_no_sample_for_a_report_that_reads_every_call(
        self, auth_client, execution, monkeypatch
    ):
        """A run's report reads every call, so a refusal names no smaller
        sample that would fit; it says how to run it instead."""

        def refuse(org_id, event_type, amount=1):
            return CheckResult(
                allowed=False,
                error_code="FREE_TIER_LIMIT",
                reason="refused",
                current_usage=99.0,
                limit=100,
            )

        monkeypatch.setattr("ee.usage.services.metering.check_usage", refuse)
        calls_of(execution, 6)
        estimate = made(auth_client.post(at(execution, "estimate/"), {}, format="json"))
        assert estimate["credit_limited"] is True
        assert "sample" not in estimate["credit_message"].lower()
        assert estimate["credit_message"].endswith(
            "Upgrade your plan in billing to run it."
        )
        refused = launch(auth_client, execution)
        assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.content
        body = json.dumps(refused.json())
        assert "A sample of up to" not in body
        assert "Upgrade your plan in billing to run it." in body

    def test_a_preview_goes_through_the_one_shared_function(self):
        """Observe's preview and a run's are one sequence ending in one
        charge; the run's view only finds its calls."""
        import inspect
        from pathlib import Path

        from tracer.views import insights as observe
        from tracer.views import run_insights

        run_view = inspect.getsource(run_insights.RunInsightPreviewView)
        assert "observe.preview_report(" in run_view
        assert "preview_report(" in inspect.getsource(observe.InsightPreviewView)
        run_source = Path(run_insights.__file__).read_text()
        for step in ("insights_preview", "_charge(", "draft.preview(", "_spend("):
            assert step not in run_view, step
        assert run_source.count("insights_preview") == 0
        observe_source = Path(observe.__file__).read_text()
        assert observe_source.count('"insights_preview"') == 1
        assert observe_source.count("draft.preview(") == 1

    def test_a_question_goes_through_the_one_shared_function(self):
        from tracer.views import insights as observe
        from tracer.views import run_insights

        assert callable(observe.answer_report_question)
        import inspect

        assert "observe.answer_report_question" in inspect.getsource(
            run_insights.RunInsightAskView
        )
        assert "answer_report_question" in inspect.getsource(observe.InsightRunAskView)
