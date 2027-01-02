"""Simulate eval bindings pass the knowledge base's ID so evals load KB files.

``SimulateEvalConfig.kb_id`` is a ForeignKey to ``KnowledgeBaseFile``, whose
``__str__`` returns its display ``name`` rather than its UUID. Passing the ORM
instance as ``kb_id`` causes downstream evaluator setup to stringify the name
instead of the ID and miss every file stored under ``knowledge-base/<uuid>/``.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest
from django.conf import settings

import model_hub.views.utils.evals as evals_module
from model_hub.models.choices import DatasetSourceChoices, StatusType
from model_hub.models.develop_dataset import Dataset, Files, KnowledgeBaseFile
from model_hub.models.evals_metric import EvalTemplate
from simulate.models import AgentDefinition, Scenarios
from simulate.models.agent_version import AgentVersion
from simulate.models.eval_config import SimulateEvalConfig, resolve_eval_config_kb_id
from simulate.models.run_test import RunTest
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import CallExecution, TestExecution
from simulate.services import test_executor as executor_module
from simulate.temporal.activities import xl as xl_module
from tfc.constants.api_calls import APICallStatusChoices
from tfc.settings.settings import UPLOAD_BUCKET_NAME
from tfc.utils.storage_client import get_object_url

TRANSCRIPT = "Customer: Please escalate my billing issue. Agent: Escalated."
KB_DISPLAY_NAME = "Billing Escalation Policy"


class _FakeKBStorageClient:
    """In-memory storage stub exposing objects only under their exact prefix."""

    def __init__(self, object_keys: list[str]) -> None:
        self._object_keys = list(object_keys)
        self.listed_prefixes: list[str] = []

    def bucket_exists(self, _bucket_name: str) -> bool:
        return True

    def list_objects(
        self,
        _bucket_name: str,
        *,
        prefix: str = "",
        recursive: bool = False,
    ) -> list[SimpleNamespace]:
        del recursive
        self.listed_prefixes.append(prefix)
        return [
            SimpleNamespace(object_name=key)
            for key in self._object_keys
            if key.startswith(prefix)
        ]


@pytest.fixture
def agent_definition(db, organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="KB Binding Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+15551230001",
        inbound=True,
        description="Agent under test for KB binding",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def agent_version(db, agent_definition, organization, workspace):
    return AgentVersion.objects.create(
        agent_definition=agent_definition,
        organization=organization,
        workspace=workspace,
        version_number=1,
        version_name="v1",
        configuration_snapshot={
            "description": "Follow the billing escalation policy.",
            "assistant_id": "kb-binding-assistant",
        },
    )


@pytest.fixture
def simulator_agent(db, organization, workspace):
    return SimulatorAgent.objects.create(
        name="KB Binding Simulator",
        prompt="You are a customer asking about billing.",
        voice_provider="elevenlabs",
        voice_name="marissa",
        model="gpt-4",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def dataset_for_scenario(db, organization, user, workspace):
    return Dataset.no_workspace_objects.create(
        name="KB Binding Dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.SCENARIO.value,
    )


@pytest.fixture
def scenario(db, organization, workspace, dataset_for_scenario, agent_definition):
    return Scenarios.objects.create(
        name="KB Binding Scenario",
        description="Scenario for KB binding",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        dataset=dataset_for_scenario,
        agent_definition=agent_definition,
        status=StatusType.COMPLETED.value,
    )


@pytest.fixture
def run_test(db, organization, workspace, agent_definition, scenario, simulator_agent):
    rt = RunTest.objects.create(
        name="KB Binding Run",
        description="Run test with bound KB",
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    rt.scenarios.add(scenario)
    return rt


@pytest.fixture
def test_execution(
    db, run_test, simulator_agent, agent_definition, agent_version, scenario
):
    return TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        simulator_agent=simulator_agent,
        agent_definition=agent_definition,
        agent_version=agent_version,
        scenario_ids=[str(scenario.id)],
    )


@pytest.fixture
def call_execution(db, test_execution, scenario, agent_version):
    return CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        phone_number="+15551230001",
        status=CallExecution.CallStatus.COMPLETED,
        agent_version=agent_version,
        recording_url="s3://bucket/kb-rec.mp3",
        call_summary="Customer asked for a billing escalation.",
        ended_reason="customer-ended-call",
        duration_seconds=45,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
    )


@pytest.fixture
def transcript_data():
    return {
        "transcript": TRANSCRIPT,
        "voice_recording": "s3://bucket/kb-rec.mp3",
        "assistant_recording": "s3://bucket/kb-asst.mp3",
        "customer_recording": "s3://bucket/kb-cust.mp3",
        "stereo_recording": "s3://bucket/kb-stereo.mp3",
        "user_chat_transcript": "",
        "assistant_chat_transcript": "",
    }


@pytest.fixture
def knowledge_base(db, organization, workspace):
    kb = KnowledgeBaseFile.objects.create(
        name=KB_DISPLAY_NAME,
        organization=organization,
        workspace=workspace,
        status=StatusType.COMPLETED.value,
        created_by="test-user",
    )
    kb.files.add(
        Files.objects.create(name="policy.pdf", status=StatusType.COMPLETED.value)
    )
    assert str(kb) == KB_DISPLAY_NAME
    assert str(kb) != str(kb.id)
    return kb


@pytest.fixture
def grading_runtime(monkeypatch):
    """Stub billing, metering, and DB connection cleanup for real eval runs."""
    logged_configs: list[dict] = []

    def _fake_log_and_deduct(organization, api_call_type, config=None, **_kw):
        del organization, api_call_type
        logged_configs.append(dict(config or {}))
        return SimpleNamespace(
            log_id="kb-binding-log-001",
            config=json.dumps(config or {}, default=str),
            status=APICallStatusChoices.PROCESSING.value,
            input_token_count=0,
            save=MagicMock(),
        )

    monkeypatch.setattr(
        evals_module,
        "log_and_deduct_cost_for_api_request",
        _fake_log_and_deduct,
    )
    try:
        import ee.usage.services.metering as metering_module

        monkeypatch.setattr(
            metering_module,
            "check_usage",
            lambda *_args, **_kwargs: SimpleNamespace(allowed=True),
        )
    except ImportError:
        pass
    monkeypatch.setattr(
        "model_hub.views.eval_runner.EvaluationRunner._feedback_examples",
        lambda *_args, **_kwargs: [],
    )
    monkeypatch.setattr(executor_module, "close_old_connections", lambda: None)
    monkeypatch.setattr(xl_module, "close_old_connections", lambda: None)
    monkeypatch.setattr(settings, "USAGE_EVENTS_ENABLED", False)
    return logged_configs


def _run_simulate_eval(runner_name: str, eval_config, call_execution, transcript_data):
    if runner_name == "native":
        return executor_module.TestExecutor()._run_single_simulate_evaluation(
            eval_config, call_execution, transcript_data
        )
    return xl_module._run_single_evaluation(
        eval_config, call_execution, transcript_data
    )


@pytest.mark.django_db
@pytest.mark.parametrize("runner_name", ["native", "activity"])
def test_simulate_eval_binding_passes_kb_uuid_not_name(
    runner_name,
    monkeypatch,
    organization,
    workspace,
    run_test,
    call_execution,
    transcript_data,
    knowledge_base,
    grading_runtime,
):
    """Both simulate graders forward the bound KB's UUID string, never its name."""
    template = EvalTemplate.objects.create(
        name=f"kb-uuid-check-{runner_name}",
        organization=organization,
        workspace=workspace,
        eval_type="llm",
        model="turing_large",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "rule_prompt": "Check {{transcript}} against policy.",
            "required_keys": ["transcript"],
            "output": "Pass/Fail",
            "config": {},
        },
    )
    eval_config = SimulateEvalConfig.objects.create(
        name=f"Bound KB eval ({runner_name})",
        eval_template=template,
        run_test=run_test,
        config={"config": {}},
        mapping={"transcript": "call.transcript"},
        kb_id=knowledge_base,
        model="turing_large",
        status=StatusType.QUEUED.value,
    )

    seen_kwargs: list[dict] = []

    class _SpyEvaluator:
        cost = {"total_cost": 0}
        token_usage = {}
        _evaluate = None  # run() answers for it

        def __init__(self, **kwargs):
            seen_kwargs.append(dict(kwargs))

        def run(self, **_kwargs):
            return SimpleNamespace(
                eval_results=[
                    {
                        "data": {"result": "Passed"},
                        "failure": False,
                        "reason": "Followed policy.",
                        "runtime": 0.01,
                        "model": "turing_large",
                        "metrics": None,
                        "metadata": None,
                    }
                ]
            )

    monkeypatch.setattr(evals_module, "CustomPromptEvaluator", _SpyEvaluator)

    _run_simulate_eval(runner_name, eval_config, call_execution, transcript_data)

    assert len(seen_kwargs) == 1
    assert seen_kwargs[0]["knowledge_base_id"] == str(knowledge_base.id)
    assert seen_kwargs[0]["knowledge_base_id"] != knowledge_base.name
    assert grading_runtime[-1]["kb_id"] == str(knowledge_base.id)

    call_execution.refresh_from_db()
    eval_config.refresh_from_db()
    stored = call_execution.eval_outputs[str(eval_config.id)]
    assert eval_config.status == StatusType.COMPLETED.value
    assert stored["output"] == "Passed"


@pytest.mark.django_db
@pytest.mark.parametrize("runner_name", ["native", "activity"])
def test_unbound_simulate_eval_passes_no_kb_id(
    runner_name,
    monkeypatch,
    organization,
    workspace,
    run_test,
    call_execution,
    transcript_data,
    grading_runtime,
):
    """An eval binding with no knowledge base leaves knowledge_base_id unset."""
    template = EvalTemplate.objects.create(
        name=f"kb-unbound-check-{runner_name}",
        organization=organization,
        workspace=workspace,
        eval_type="llm",
        model="turing_large",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "rule_prompt": "Check {{transcript}}.",
            "required_keys": ["transcript"],
            "output": "Pass/Fail",
            "config": {},
        },
    )
    eval_config = SimulateEvalConfig.objects.create(
        name=f"Unbound KB eval ({runner_name})",
        eval_template=template,
        run_test=run_test,
        config={"config": {}},
        mapping={"transcript": "call.transcript"},
        kb_id=None,
        model="turing_large",
        status=StatusType.QUEUED.value,
    )

    seen_kwargs: list[dict] = []

    class _SpyEvaluator:
        cost = {"total_cost": 0}
        token_usage = {}
        _evaluate = None  # run() answers for it

        def __init__(self, **kwargs):
            seen_kwargs.append(dict(kwargs))

        def run(self, **_kwargs):
            return SimpleNamespace(
                eval_results=[
                    {
                        "data": {"result": "Passed"},
                        "failure": False,
                        "reason": "ok",
                        "runtime": 0.01,
                        "model": "turing_large",
                        "metrics": None,
                        "metadata": None,
                    }
                ]
            )

    monkeypatch.setattr(evals_module, "CustomPromptEvaluator", _SpyEvaluator)

    _run_simulate_eval(runner_name, eval_config, call_execution, transcript_data)

    assert len(seen_kwargs) == 1
    assert seen_kwargs[0].get("knowledge_base_id") is None
    assert "kb_id" not in grading_runtime[-1]


@pytest.mark.django_db
def test_resolve_eval_config_kb_id_avoids_extra_query_and_handles_variants(
    django_assert_num_queries,
    organization,
    workspace,
    run_test,
    knowledge_base,
):
    """Resolving a loaded SimulateEvalConfig reads kb_id_id with zero queries."""
    template = EvalTemplate.objects.create(
        name="kb-helper-template",
        organization=organization,
        workspace=workspace,
        config={"eval_type_id": "CustomPromptEvaluator"},
    )
    bound = SimulateEvalConfig.objects.create(
        name="Bound",
        eval_template=template,
        run_test=run_test,
        kb_id=knowledge_base,
    )
    unbound = SimulateEvalConfig.objects.create(
        name="Unbound",
        eval_template=template,
        run_test=run_test,
        kb_id=None,
    )

    reloaded_bound = SimulateEvalConfig.objects.get(id=bound.id)
    reloaded_unbound = SimulateEvalConfig.objects.get(id=unbound.id)
    with django_assert_num_queries(0):
        assert resolve_eval_config_kb_id(reloaded_bound) == str(knowledge_base.id)
        assert resolve_eval_config_kb_id(reloaded_unbound) is None

    deferred_bound = SimulateEvalConfig.objects.defer("kb_id").get(id=bound.id)
    assert resolve_eval_config_kb_id(deferred_bound) == str(knowledge_base.id)

    kb_uuid = str(knowledge_base.id)
    assert resolve_eval_config_kb_id(SimpleNamespace(kb_id=knowledge_base)) == kb_uuid
    assert resolve_eval_config_kb_id(SimpleNamespace(kb_id=kb_uuid)) == kb_uuid
    assert resolve_eval_config_kb_id(SimpleNamespace(kb_id=None)) is None
    assert resolve_eval_config_kb_id(SimpleNamespace()) is None
    assert resolve_eval_config_kb_id(None) is None


@pytest.mark.django_db
@pytest.mark.requires_ee
@pytest.mark.parametrize("runner_name", ["native", "activity"])
def test_deterministic_simulate_eval_receives_bound_kb_files(
    runner_name,
    monkeypatch,
    organization,
    workspace,
    run_test,
    call_execution,
    transcript_data,
    knowledge_base,
    grading_runtime,
):
    """A simulate eval bound to a KB loads that KB's files from storage."""
    from ee.agenthub.deterministic_agent.deterministic_agent import DeterministicAgent

    del grading_runtime
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    file_id = knowledge_base.files.get().id
    expected_key = f"knowledge-base/{knowledge_base.id}/{file_id}.pdf"
    expected_url = get_object_url(UPLOAD_BUCKET_NAME, expected_key)
    fake_storage = _FakeKBStorageClient([expected_key])
    monkeypatch.setattr("tfc.utils.storage.get_storage_client", lambda: fake_storage)

    captured_messages: list[list[dict]] = []

    def _fake_call_llm(self, messages, response_format=None, model=None, stage="", **_):
        del self, response_format, model
        captured_messages.append(messages)
        if stage == "planning":
            return "Check the transcript against the supplied policy PDF."
        if stage == "analysis":
            return "The agent escalated as required. Category: Passed."
        return json.dumps(
            {"choices": ["Passed"], "explanation": "Followed policy PDF."}
        )

    monkeypatch.setattr(DeterministicAgent, "_call_llm", _fake_call_llm)
    monkeypatch.setattr(
        "agentic_eval.core.llm.llm.LLM._init_client",
        lambda self, *_args, **_kwargs: None,
    )

    template = EvalTemplate.objects.create(
        name=f"kb-files-deterministic-{runner_name}",
        organization=organization,
        workspace=workspace,
        eval_type="llm",
        model="turing_large",
        criteria="Check whether the call followed the billing escalation policy.",
        choices=["Passed", "Failed"],
        config={
            "eval_type_id": "DeterministicEvaluator",
            "required_keys": ["input"],
            "output": "Pass/Fail",
        },
    )
    eval_config = SimulateEvalConfig.objects.create(
        name=f"Policy check ({runner_name})",
        eval_template=template,
        run_test=run_test,
        config={"config": {}},
        mapping={"input": "call.transcript"},
        kb_id=knowledge_base,
        model="turing_large",
        status=StatusType.QUEUED.value,
    )

    _run_simulate_eval(runner_name, eval_config, call_execution, transcript_data)

    assert fake_storage.listed_prefixes == [f"knowledge-base/{knowledge_base.id}/"]
    assert captured_messages
    planning_content = captured_messages[0][0]["content"]
    file_blocks = [block for block in planning_content if block.get("type") == "file"]
    assert file_blocks == [
        {
            "type": "file",
            "file": {"file_id": expected_url, "format": "application/pdf"},
        }
    ]

    call_execution.refresh_from_db()
    eval_config.refresh_from_db()
    stored = call_execution.eval_outputs[str(eval_config.id)]
    assert eval_config.status == StatusType.COMPLETED.value
    assert stored["output"] == "Passed"


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_simulation_evaluator_passes_kb_uuid_for_model_and_proxy(
    organization,
    workspace,
    run_test,
    knowledge_base,
):
    """Fix-your-agent SimulationEvaluator passes the KB UUID for ORM and proxy rows."""
    pytest.importorskip("optuna")
    from ee.agenthub.fix_your_agent.fix_your_agent import SimulationEvaluator
    from tfc.temporal.agent_prompt_optimiser.eval_activities import EvalConfigProxy

    template = EvalTemplate.objects.create(
        name="optimiser-kb-check",
        organization=organization,
        workspace=workspace,
        eval_type="llm",
        model="turing_large",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "rule_prompt": "Check {{input}}.",
            "required_keys": ["input"],
            "output": "Pass/Fail",
            "config": {},
        },
    )
    eval_config = SimulateEvalConfig.objects.create(
        name="Optimiser bound KB",
        eval_template=template,
        run_test=run_test,
        config={"config": {}},
        mapping={"input": "transcript"},
        kb_id=knowledge_base,
        model="turing_large",
    )
    proxy_config = EvalConfigProxy(
        {
            "id": str(eval_config.id),
            "name": eval_config.name,
            "config": {"config": {}},
            "mapping": {"input": "transcript"},
            "model": "turing_large",
            "error_localizer": False,
            "kb_id": str(knowledge_base.id),
            "eval_template": {
                "id": str(template.id),
                "name": template.name,
                "type_id": "CustomPromptEvaluator",
                "config": dict(template.config),
                "model": template.model,
            },
        }
    )

    evaluator = SimulationEvaluator.__new__(SimulationEvaluator)
    evaluator.organization = organization
    evaluator.workspace = workspace
    evaluator.eval_source = "fix_your_agent"
    evaluator.eval_lookup = {}
    evaluator._eval_template_cache = {}

    for candidate in (eval_config, proxy_config):
        engine = Mock(return_value={"output": "Passed", "reason": "ok"})
        with (
            patch("django.db.close_old_connections"),
            patch("ee.agenthub.fix_your_agent.fix_your_agent.run_eval_func", engine),
        ):
            evaluator._run_eval_with_config(candidate, TRANSCRIPT, "prompt", {})
        assert engine.call_count == 1
        assert engine.call_args.kwargs["kb_id"] == str(knowledge_base.id)
        assert isinstance(engine.call_args.kwargs["kb_id"], str)
