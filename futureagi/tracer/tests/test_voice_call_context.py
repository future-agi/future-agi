"""Call context on a task over a voice project: the agent evaluator added with
the drawer's defaults is saved, and its judge gets the call each row stands for."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

# Breaks the tracer.utils.eval <-> model_hub.tasks import cycle, as in test_eval_task_runtime.py.
import model_hub.tasks  # noqa: F401
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import ObservationType
from tracer.models.project import Project, ProjectSourceChoices
from tracer.utils.eval import (
    OBSERVE,
    _execute_evaluation,
    build_call_context,
    span_eval_contexts,
)

PHONE = "+15550100200"
RECORDING = "https://recordings.example.test/call.wav"
VAPI_CALL = {
    "id": "call-abc",
    "type": "inboundPhoneCall",
    "status": "ended",
    "startedAt": "2026-05-27T10:00:00Z",
    "endedAt": "2026-05-27T10:01:00Z",
    "endedReason": "customer-ended-call",
    "summary": "The caller booked a table.",
    "recordingUrl": RECORDING,
    "customer": {"number": PHONE},
    "messages": [
        {"role": "system", "message": "You are helpful"},
        {"role": "bot", "message": "Hello", "time": 1779876000858, "duration": 771},
        {"role": "user", "message": "A table for two", "time": 1779876003000},
    ],
}
SAID = [
    {"speaker": "agent", "content": "Hello"},
    {"speaker": "user", "content": "A table for two"},
]


@pytest.fixture
def voice_project(project):
    Project.objects.filter(id=project.id).update(
        source=ProjectSourceChoices.SIMULATOR.value, trace_type="observe"
    )
    project.refresh_from_db()
    return project


@pytest.fixture
def agent_template(eval_template):
    """A built-in agent evaluator: inputs required, none of them mapped."""
    EvalTemplate.no_workspace_objects.filter(id=eval_template.id).update(
        eval_type="agent",
        config={
            "eval_type_id": "AgentEvaluator",
            "output": "Pass/Fail",
            "rule_prompt": "Was the caller helped? {{conversation}}",
            "required_keys": ["conversation"],
        },
    )
    eval_template.refresh_from_db()
    return eval_template


@pytest.fixture
def call_span(observation_span, voice_project):
    def _with(attributes):
        observation_span.observation_type = ObservationType.CONVERSATION
        observation_span.span_attributes = attributes
        observation_span.save(update_fields=["observation_type", "span_attributes"])
        return observation_span

    return _with


def _add(client, project, template, **run_config):
    """The drawer's request with its defaults (TaskConfigPanel.handleEvalAdded)."""
    return client.post(
        "/tracer/custom-eval-config/",
        {
            "project": str(project.id),
            "eval_template": str(template.id),
            "name": "Caller helped",
            "model": "turing_large",
            "mapping": {},
            "config": {
                "mapping": {},
                "run_config": {
                    "model": "turing_large",
                    "data_injection": {"call_context": True},
                    **run_config,
                },
            },
            "error_localizer": False,
            "pinned_version": None,
        },
        format="json",
    )


@pytest.mark.integration
@pytest.mark.django_db
class TestAddingWithCallContext:
    def test_a_voice_project_takes_it_without_a_mapping(
        self, auth_client, voice_project, agent_template
    ):
        added = _add(auth_client, voice_project, agent_template)
        assert added.status_code == 200, added.content
        saved = CustomEvalConfig.objects.get(id=added.json()["result"]["id"])
        assert saved.mapping == {}
        edited = auth_client.patch(
            f"/tracer/custom-eval-config/{saved.id}/", {"mapping": {}}, format="json"
        )
        assert edited.status_code == 200, edited.content

    def test_a_row_that_is_no_call_still_needs_its_mapping(
        self, auth_client, project, agent_template
    ):
        refused = _add(auth_client, project, agent_template)
        assert refused.status_code == 400
        assert "'conversation'" in json.dumps(refused.json())

    def test_a_decision_model_still_needs_its_mapping(
        self, auth_client, voice_project, agent_template
    ):
        refused = _add(
            auth_client,
            voice_project,
            agent_template,
            model="decision/openrouter/morph/reflex",
        )
        assert refused.status_code == 400


@pytest.mark.integration
@pytest.mark.django_db
class TestTheJudgeGetsTheCall:
    def test_a_run_hands_over_the_conversation(
        self, auth_client, voice_project, agent_template, call_span, stub_run_eval
    ):
        added = _add(auth_client, voice_project, agent_template)
        span = call_span({"raw_log": VAPI_CALL})

        _execute_evaluation(
            observation_span_id=span.id,
            custom_eval_config_id=added.json()["result"]["id"],
            eval_task_id=None,
            type=OBSERVE,
            run_params={},
            observation_span=span,
            project_id=voice_project.id,
        )

        [request] = stub_run_eval.requests
        context = request.inputs["call_context"]
        assert context["transcript"] == SAID
        assert context["ended_reason"] == "customer-ended-call"
        assert context["call_summary"] == "The caller booked a table."
        assert context["duration_seconds"] == 60
        # What the judge has no use for stays out.
        assert PHONE not in json.dumps(context)
        assert RECORDING not in json.dumps(context)

    def test_a_pinned_version_that_names_the_call_is_given_it(
        self, voice_project, agent_template, call_span, stub_run_eval
    ):
        """Today's prompt names no call; the prompt of the pinned version does."""
        pinned = EvalTemplateVersion.objects.create(
            eval_template=agent_template,
            version_number=1,
            organization=agent_template.organization,
            workspace=agent_template.workspace,
            config_snapshot={
                **agent_template.config,
                "rule_prompt": "Was the caller helped? {{call.transcript}}",
            },
        )
        binding = CustomEvalConfig.objects.create(
            name="Pinned",
            project=voice_project,
            eval_template=agent_template,
            pinned_version=pinned,
        )
        span = call_span({"raw_log": VAPI_CALL})
        _execute_evaluation(
            observation_span_id=span.id,
            custom_eval_config_id=binding.id,
            eval_task_id=None,
            type=OBSERVE,
            run_params={},
            observation_span=span,
            project_id=voice_project.id,
        )
        [request] = stub_run_eval.requests
        assert request.inputs["call_context"]["transcript"] == SAID

    @pytest.mark.parametrize(
        "attributes",
        [
            # A pull routed through the collector, which keeps no provider log.
            {
                "fi.conversation.transcript": json.dumps(
                    [
                        {"role": "bot", "content": "Hello"},
                        {"role": "user", "content": "A table for two"},
                    ]
                )
            },
            # An instrumented voice agent.
            {
                "conversation.transcript.0.message.role": "assistant",
                "conversation.transcript.0.message.content": "Hello",
                "conversation.transcript.1.message.role": "user",
                "conversation.transcript.1.message.content": "A table for two",
                "conversation.transcript.2.message.role": "user",
                "conversation.transcript.2.message.content": "  ",
            },
        ],
    )
    def test_a_call_without_a_provider_log_is_read_from_its_transcript(
        self, call_span, attributes
    ):
        assert build_call_context(call_span(attributes))["transcript"] == SAID

    def test_a_span_without_a_conversation_gives_no_call(
        self, call_span, agent_template
    ):
        binding = {"run_config": {"data_injection": {"call_context": True}}}
        silent = call_span({"raw_log": {"id": "call-1"}})
        assert build_call_context(silent) is None
        assert "call_context" not in span_eval_contexts(silent, agent_template, binding)
        silent.observation_type = "llm"
        silent.span_attributes = {"raw_log": VAPI_CALL}
        assert build_call_context(silent) is None

    @pytest.mark.parametrize(
        ("injection", "prompt", "reads"),
        [
            ({"call_context": True}, "Judge it", True),
            ({"variables_only": True}, "Judge it", False),
            ({"variables_only": True}, "Judge {{call.transcript}}", True),
        ],
    )
    def test_only_an_evaluator_that_asks_for_the_call_gets_it(
        self, call_span, injection, prompt, reads
    ):
        template = SimpleNamespace(
            config={"eval_type_id": "AgentEvaluator", "rule_prompt": prompt},
            criteria=None,
            eval_type="agent",
            model="turing_large",
        )
        contexts = span_eval_contexts(
            call_span({"raw_log": VAPI_CALL}),
            template,
            {"run_config": {"data_injection": injection}},
        )
        assert ("call_context" in contexts) is reads
