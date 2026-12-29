"""
Conftest for tracer app tests.
Provides fixtures specific to tracer models and test data.
"""

import importlib.util
import json
import os
import sys
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from django.utils import timezone

from model_hub.models.ai_model import AIModel
from model_hub.models.evals_metric import EvalTemplate
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType
from tracer.models.monitor import UserAlertMonitor, UserAlertMonitorLog
from tracer.models.observation_span import EndUser, ObservationSpan
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession
from tracer.tests._ch_seed import (
    _ensure_ch_eval_logger_table,
    _get_ch_client,
    seed_ch_span,
    seed_ch_spans,
    seed_ch_trace_sessions,
    truncate_ch_spans,
)


def _load_suite_paths():
    if "suite_paths" in sys.modules:
        return sys.modules["suite_paths"]
    path = Path(__file__).resolve().parents[2] / ".ci" / "suite_paths.py"
    spec = importlib.util.spec_from_file_location("suite_paths", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["suite_paths"] = module
    spec.loader.exec_module(module)
    return module


_SUITE_PATHS = _load_suite_paths()
_BACKEND_ROOT = Path(__file__).resolve().parents[2]
# Single source of truth lives in futureagi/.ci/suite_paths.py so collection
# pruning and marker assignment cannot drift apart.
METRICS_SUITE_MODULES = _SUITE_PATHS.METRICS_SUITE_MODULES
NOT_METRICS_SUITE_MODULES = _SUITE_PATHS.NOT_METRICS_SUITE_MODULES


def is_metrics_suite_module(path: Path) -> bool:
    return _SUITE_PATHS.is_metrics_module(path, _BACKEND_ROOT)


_TRACER_TESTS = Path(__file__).resolve().parent

# Attachment modules that run only in their own Backend CI jobs, each with a
# dedicated database. The value is the variable that job sets.
ISOLATED_ATTACHMENT_MODULES = {
    "test_attachment_simplify_review_schema_postgres.py": "ATT_SCHEMA_REVIEW_ISOLATED",
    "test_attachment_completed_import_binding_postgres.py": "ATT_SCHEMA_REVIEW_ISOLATED",
    "test_attachment_simplify_combined_review.py": "ATT_COMBINED_REVIEW",
    "test_attachment_simplify_review_imports_db.py": "ATT_REVIEW_IMPORTS",
}


def pytest_ignore_collect(collection_path, config):
    """Collect an isolated attachment module only in the job that sets its
    variable, instead of skipping it at collection in every shard."""
    path = Path(collection_path)
    gate = ISOLATED_ATTACHMENT_MODULES.get(path.name)
    if gate is None or path.resolve().parent != _TRACER_TESTS:
        return None
    return None if os.environ.get(gate) == "1" else True


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config, items):
    """Mark the Metrics suite before -m deselects and pytest-split shards."""

    modules = {}
    for item in items:
        path = Path(item.path)
        if path not in modules:
            modules[path] = is_metrics_suite_module(path.resolve())
        if modules[path]:
            item.add_marker(pytest.mark.metrics)


@pytest.fixture(autouse=True)
def _metric_schema_installed(monkeypatch):
    """Scenario fixtures create only the ClickHouse tables they read, so the
    deployment readiness probe would refuse them. test_metric_schema_install
    resets this to exercise the probe itself."""
    from tracer.services.derived_metrics import schema_install

    monkeypatch.setattr(schema_install._cache, "installed", True)


@pytest.fixture(autouse=True)
def _attachment_gate_trace_store(monkeypatch):
    """The attachment reads' recording gate reads every physical row of the
    traces it decides from the trace store (the evidence read). Here each
    statement of that read finds no row, unless a test stands in for it with
    spans of its own (test_attachment_recording_gate)."""
    from tracer.services.attachments import recording_gate

    monkeypatch.setattr(
        recording_gate,
        "execute_evidence",
        lambda sql, params, settings, timeout_ms: [],
    )


@pytest.fixture
def _debug_failures_readable(monkeypatch):
    """Lets a one- or two-call run past Debug failures' minimum-calls-and-a-failure
    rule, for modules that test the job mechanics on such runs. A module opts in
    with ``pytest.mark.usefixtures``; test_simulation_investigation_rule.py and
    simulate/tests/test_debug_analysis_refusals.py read the rule for real."""
    from tracer.services import simulation_investigation

    monkeypatch.setattr(
        simulation_investigation,
        "connected_call_count",
        lambda _: simulation_investigation.MIN_CONNECTED_CALLS,
    )
    monkeypatch.setattr(simulation_investigation, "failing_call_count", lambda _: 1)


@pytest.fixture(autouse=True)
def _stub_session_tombstone_task(monkeypatch):
    """A CH-only session delete queues ClickHouse tombstones on commit
    whenever ClickHouse is configured (test settings default it on); keep
    transactional session-delete tests from reaching the Temporal server.
    Tests that check the queueing patch ``apply_async`` themselves."""
    from tracer.tasks import span_tombstones

    monkeypatch.setattr(
        span_tombstones.tombstone_session_spans_task,
        "apply_async",
        lambda *args, **kwargs: None,
    )


@pytest.fixture(autouse=True)
def _no_stored_provider_calls(monkeypatch):
    """A provider poll first reads which of its calls were deleted and which
    carry saved tags whenever ClickHouse is configured (test settings default
    it on). Here no call was stored before, unless a test patches these two
    reads itself."""
    from tracer.services import trace_tags
    from tracer.services.clickhouse.v2 import collector_tombstones

    monkeypatch.setattr(
        collector_tombstones, "deleted_trace_ids", lambda *args, **kwargs: set()
    )
    monkeypatch.setattr(
        trace_tags, "collector_trace_tag_names", lambda *args, **kwargs: {}
    )


@pytest.fixture(autouse=True)
def _no_deleted_picker_sessions(monkeypatch):
    """The session pickers read the Postgres deletion markers of each page.
    Many picker tests fake every read and use no database; here no session was
    deleted, unless a test patches this read itself."""
    from tracer.services.attachments import session_deletion

    monkeypatch.setattr(
        session_deletion, "deleted_survivor_ids", lambda *args, **kwargs: set()
    )


@pytest.fixture(autouse=True)
def _stub_eval_task_workflow(monkeypatch):
    """Keep eval-task create/edit views and tools from connecting to Temporal."""

    def _fake_start(task, **kwargs):
        return f"eval-task-{task.id}"

    monkeypatch.setattr(
        "tfc.temporal.eval_tasks.client.start_eval_task_workflow_sync",
        _fake_start,
        raising=False,
    )
    monkeypatch.setattr(
        "tracer.views.eval_task.start_eval_task_workflow_sync",
        _fake_start,
        raising=False,
    )

    # pause_eval_task fires a best-effort Temporal signal; stub it too so the
    # view doesn't try to reach the Temporal server in tests.
    def _fake_signal(*args, **kwargs):
        return None

    monkeypatch.setattr(
        "tfc.temporal.eval_tasks.client.signal_pause_eval_task_workflow",
        _fake_signal,
        raising=False,
    )
    monkeypatch.setattr(
        "tracer.views.eval_task.signal_pause_eval_task_workflow",
        _fake_signal,
        raising=False,
    )


@pytest.fixture
def trace_write_client(user, workspace):
    from rest_framework.test import APIClient

    from accounts.authentication import generate_encrypted_message
    from accounts.models.auth_token import AuthToken, AuthTokenType

    token = AuthToken.objects.create(
        user=user, auth_type=AuthTokenType.ACCESS.value, last_used_at=timezone.now()
    )
    bearer = generate_encrypted_message({"user_id": str(user.pk), "id": str(token.pk)})
    client = APIClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {bearer}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.pk),
    )
    return client


@pytest.fixture
def enabled_metrics(settings):
    """Opt enabled-feature scenarios in without changing the test-wide default."""
    settings.METRICS_ENABLED = 1


@pytest.fixture
def retained_metrics_source_policy(workspace, monkeypatch):
    """Give read/run contract fixtures a real, authoritative retained policy."""
    from ee.usage.models.usage import PlanEntitlement
    from tfc.capabilities import retention as policy_adapter
    from tfc.licensing.types import DeploymentFlavor

    monkeypatch.setattr(
        policy_adapter, "get_deployment_flavor", lambda: DeploymentFlavor.CLOUD
    )
    policy, _ = PlanEntitlement.objects.update_or_create(
        organization=workspace.organization,
        plan="free",
        feature="retention_traces_days",
        defaults={"value_int": 900},
    )
    return policy


@pytest.fixture(scope="module")
def ch_eval_logger_table():
    """Create the legacy CDC ``tracer_eval_logger`` table if it is absent.

    The v2 schema apply does not create it, but ``CH25_EVAL_LOGGER_TABLE``
    defaults to it. Request this fixture instead of relying on an earlier test
    to have created it. Module scope re-checks after a test drops the table.
    """
    client = _get_ch_client()
    try:
        _ensure_ch_eval_logger_table(client)
    finally:
        client.close()


@pytest.fixture
def ch_seed():
    """Seed ObservationSpan rows directly into the CH ``spans`` table.

    Tests that exercise CH-backed endpoints can request ``ch_seed`` and call
    ``ch_seed(span)`` or ``ch_seed([span1, span2])``. The fixture wipes the
    CH ``spans`` table after the test to keep cross-test state from leaking.

    Use this when the test creates spans via ``ObservationSpan.objects.create``
    and then hits an endpoint that reads from CH — without seeding CH, the
    endpoint sees an empty table even though PG is populated.
    """

    def _seed(spans_or_span):
        if hasattr(spans_or_span, "__iter__") and not hasattr(spans_or_span, "id"):
            return seed_ch_spans(spans_or_span)
        seed_ch_span(spans_or_span)
        return 1

    yield _seed
    truncate_ch_spans()


@pytest.fixture(autouse=True)
def set_workspace_context_fixture(request):
    """Ensure workspace context is set for each test via thread-local storage.

    Only applies to tests that use the workspace and organization fixtures.
    """
    clear_workspace_context()

    if "workspace" in request.fixturenames and "organization" in request.fixturenames:
        workspace = request.getfixturevalue("workspace")
        organization = request.getfixturevalue("organization")
        set_workspace_context(workspace=workspace, organization=organization)
        yield
        clear_workspace_context()
    else:
        yield
        clear_workspace_context()


@pytest.fixture
def project(db, organization, workspace):
    """Create a test project for experiment type."""
    return Project.objects.create(
        name="Test Project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="experiment",
        metadata={"key": "value"},
        config=[
            {"id": "input", "name": "Input", "is_visible": True},
            {"id": "output", "name": "Output", "is_visible": True},
        ],
    )


@pytest.fixture
def observe_project(db, organization, workspace):
    """Create a test project for observe type."""
    return Project.objects.create(
        name="Test Observe Project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={"key": "value"},
        session_config=[
            {"id": "session_input", "name": "Session Input", "is_visible": True},
        ],
    )


@pytest.fixture
def project_version(db, project):
    """Create a test project version."""
    return ProjectVersion.objects.create(
        project=project,
        name="Test Run",
        version="v1",
        metadata={"experiment": "test"},
    )


@pytest.fixture
def trace(db, project, project_version):
    """Create a test trace."""
    return Trace.objects.create(
        project=project,
        project_version=project_version,
        name="Test Trace",
        metadata={"trace_key": "trace_value"},
        input={"prompt": "Hello"},
        output={"response": "World"},
    )


@pytest.fixture
def trace_session(db, observe_project):
    """Create a test trace session."""
    return TraceSession.objects.create(
        project=observe_project,
        name="Test Session",
        bookmarked=False,
    )


@pytest.fixture
def session_trace(db, observe_project, trace_session):
    """Create a trace associated with a session."""
    return Trace.objects.create(
        project=observe_project,
        session=trace_session,
        name="Session Trace",
        metadata={"session_trace": True},
        input={"prompt": "Session input"},
        output={"response": "Session output"},
    )


@pytest.fixture
def observation_span(db, project, trace):
    """Create a test observation span. Auto-seeds CH so endpoints that read
    from the CH ``spans`` table see the row alongside PG."""
    span_id = f"span_{uuid.uuid4().hex[:16]}"
    span = ObservationSpan.objects.create(
        id=span_id,
        project=project,
        trace=trace,
        name="Test Span",
        observation_type="llm",
        start_time=timezone.now() - timedelta(seconds=5),
        end_time=timezone.now(),
        input={"messages": [{"role": "user", "content": "Hello"}]},
        output={"choices": [{"message": {"content": "Hi there"}}]},
        model="gpt-4",
        prompt_tokens=10,
        completion_tokens=5,
        total_tokens=15,
        cost=0.001,
        latency_ms=500,
        status="OK",
        metadata={"key": "value"},
    )
    seed_ch_span(span)
    return span


@pytest.fixture
def child_span(db, project, trace, observation_span):
    """Create a child observation span. Auto-seeds CH so the parent/child
    chain is visible to endpoints that walk via parent_span_id in CH."""
    span_id = f"child_span_{uuid.uuid4().hex[:16]}"
    span = ObservationSpan.objects.create(
        id=span_id,
        project=project,
        trace=trace,
        parent_span_id=observation_span.id,
        name="Child Span",
        observation_type="tool",
        start_time=timezone.now() - timedelta(seconds=3),
        end_time=timezone.now() - timedelta(seconds=1),
        input={"tool": "search"},
        output={"result": "found"},
        latency_ms=200,
        status="OK",
    )
    seed_ch_span(span)
    return span


@pytest.fixture
def end_user(db, organization, workspace, project):
    """Create a test end user."""
    return EndUser.objects.create(
        organization=organization,
        workspace=workspace,
        project=project,
        user_id="test-user@example.com",
        user_id_type="email",
        metadata={"plan": "premium"},
    )


@pytest.fixture
def eval_template(db, organization, workspace):
    """Create a test eval template."""
    return EvalTemplate.objects.create(
        name="Test Eval Template",
        description="A test evaluation template",
        organization=organization,
        workspace=workspace,
        config={
            "type": "pass_fail",
            "criteria": "Test criteria",
        },
    )


@pytest.fixture
def custom_eval_config(db, project, eval_template):
    """Create a test custom eval config."""
    return CustomEvalConfig.objects.create(
        name="Test Custom Eval",
        project=project,
        eval_template=eval_template,
        config={"threshold": 0.8},
        mapping={"input": "input", "output": "output"},
        filters={},
    )


@pytest.fixture
def eval_task(db, project, custom_eval_config):
    """Create a test eval task."""
    task = EvalTask.objects.create(
        project=project,
        name="Test Eval Task",
        filters={},
        sampling_rate=1.0,
        run_type=RunType.CONTINUOUS,
        status=EvalTaskStatus.PENDING,
        spans_limit=100,
    )
    task.evals.add(custom_eval_config)
    return task


@pytest.fixture
def user_alert_monitor(db, organization, workspace, observe_project):
    """Create a test user alert monitor."""
    return UserAlertMonitor.objects.create(
        organization=organization,
        workspace=workspace,
        project=observe_project,
        name="Test Alert",
        metric_type="count_of_errors",
        threshold_operator="greater_than",
        threshold_type="static",
        critical_threshold_value=0.1,
        alert_frequency=60,
        is_mute=False,
        slack_webhook_url="https://hooks.slack.com/services/T000/B000/fixture",
    )


@pytest.fixture
def user_alert_log(db, user_alert_monitor):
    """Create a test alert log."""
    return UserAlertMonitorLog.objects.create(
        alert=user_alert_monitor,
        type="critical",
        message="Error rate exceeded threshold",
        resolved=False,
    )


@pytest.fixture
def multiple_traces(db, project, project_version):
    """Create multiple traces for testing pagination."""
    traces = []
    for i in range(15):
        trace = Trace.objects.create(
            project=project,
            project_version=project_version,
            name=f"Trace {i}",
            metadata={"index": i},
            input={"prompt": f"Input {i}"},
            output={"response": f"Output {i}"},
        )
        traces.append(trace)
    return traces


@pytest.fixture
def multiple_spans(db, project, trace):
    """Create multiple observation spans for testing."""
    spans = []
    for i in range(10):
        span_id = f"span_{i}_{uuid.uuid4().hex[:8]}"
        span = ObservationSpan.objects.create(
            id=span_id,
            project=project,
            trace=trace,
            name=f"Span {i}",
            observation_type="llm" if i % 2 == 0 else "tool",
            start_time=timezone.now() - timedelta(seconds=10 - i),
            end_time=timezone.now() - timedelta(seconds=9 - i),
            input={"index": i},
            output={"result": f"Output {i}"},
            model="gpt-4" if i % 2 == 0 else None,
            prompt_tokens=10 * (i + 1) if i % 2 == 0 else None,
            completion_tokens=5 * (i + 1) if i % 2 == 0 else None,
            total_tokens=15 * (i + 1) if i % 2 == 0 else None,
            cost=0.001 * (i + 1) if i % 2 == 0 else None,
            latency_ms=100 * (i + 1),
            status="OK",
        )
        spans.append(span)
    return spans


# ── PR1 fixtures: stubs for eval-task runtime tests ──
#
# These let tests drive `process_eval_task` end-to-end against real Postgres
# without hitting the eval engine, the billing/cost layer, or Temporal.
# Each one is opt-in (no autouse) — pull only the ones a given test needs.


@pytest.fixture
def stub_run_eval(monkeypatch):
    """Stub `evaluations.engine.run_eval` to a deterministic ``EvalResult``.

    Returns a callable ``set_result(value=..., reason=..., failure=...)`` so
    tests can flip pass/fail or simulate engine-side failures without
    re-patching. Default outcome is a passing eval. The callable also carries
    ``.requests``: every ``EvalRequest`` the engine was handed, in order.

    Patched at the package re-export (``evaluations.engine.run_eval``) AND at
    the underlying definition (``evaluations.engine.runner.run_eval``) because
    callers import both paths in different code locations.
    """
    from evaluations.engine.runner import EvalResult

    state = {"value": True, "reason": "stubbed pass", "failure": None}
    requests = []

    def _make_result():
        return EvalResult(
            value=state["value"],
            data={"stub": True},
            reason=state["reason"],
            failure=state["failure"],
            runtime=0.001,
            model_used="stub-model",
            metrics=None,
            metadata={"stub": True},
            output_type="Pass/Fail",
            start_time=0.0,
            end_time=0.001,
            duration=0.001,
            cost={"total_cost": 0.0},
            token_usage={"prompt_tokens": 0, "completion_tokens": 0},
        )

    def _stub(_request):
        requests.append(_request)
        return _make_result()

    monkeypatch.setattr("evaluations.engine.run_eval", _stub, raising=False)
    monkeypatch.setattr("evaluations.engine.runner.run_eval", _stub, raising=False)

    def set_result(*, value=True, reason="stubbed pass", failure=None):
        state["value"] = value
        state["reason"] = reason
        state["failure"] = failure

    set_result.requests = requests
    return set_result


@pytest.fixture
def stub_cost_log(monkeypatch):
    """Stub ``log_and_deduct_cost_for_api_request`` so tests skip billing.

    Returns a stub object that satisfies the contract ``_execute_evaluation``
    expects: ``.status``, mutable ``.config``, ``.log_id``, and ``.save()``.
    """
    try:
        from tfc.constants.api_calls import APICallStatusChoices

        processing_status = APICallStatusChoices.PROCESSING.value
    except ImportError:
        processing_status = "processing"

    class _StubCostLog:
        def __init__(self, config):
            self.status = processing_status
            self.config = json.dumps(config) if not isinstance(config, str) else config
            self.log_id = uuid.uuid4()

        def save(self):
            pass

    def _stub(
        *, organization, api_call_type, source, source_id, config, workspace, **kwargs
    ):
        return _StubCostLog(config)

    monkeypatch.setattr(
        "tracer.utils.eval.log_and_deduct_cost_for_api_request",
        _stub,
    )
    return _stub


@pytest.fixture
def inline_temporal(monkeypatch):
    """Replace ``.delay`` with the raw underlying function on eval activities so
    the dispatcher executes them inline (no Temporal worker needed).

    We use ``._original_func`` rather than ``.run_sync`` because ``run_sync``
    wraps the call in ``close_old_connections()`` (the temporal_activity
    decorator's DB-lifecycle hook), which closes pytest-django's TestCase
    transaction connection mid-test and surfaces as ``OperationalError: the
    connection is closed``. ``._original_func`` is the raw Python function
    -- no DB lifecycle management, plays nicely with the test transaction.

    Forward-compatible: each patch is gated by ``hasattr`` so activities
    introduced in later PRs (PR4 adds ``evaluate_trace_observe`` and
    ``evaluate_trace_session_observe``) are auto-patched once they exist.
    Today only ``evaluate_observation_span_observe`` gets patched.
    """
    import tracer.utils.eval as eval_module

    activity_names = (
        "evaluate_observation_span_observe",
        "evaluate_trace_observe",
        "evaluate_trace_session_observe",
    )
    for name in activity_names:
        if hasattr(eval_module, name):
            activity = getattr(eval_module, name)
            monkeypatch.setattr(activity, "delay", activity._original_func)


@pytest.fixture
def track_eval_dispatch(monkeypatch):
    """Spy on ``.delay`` calls without executing the activity.

    Returns a list that the test inspects after running the dispatcher to
    assert which (entity_id, eval_config_id, eval_task_id) tuples were
    fanned out. Use this when you want to test dispatcher behaviour without
    incurring the cost of running each activity inline.
    """
    import tracer.utils.eval as eval_module

    calls = []

    def _make_recorder(activity_name):
        def _record(*args, **kwargs):
            calls.append((activity_name, args, kwargs))

        return _record

    activity_names = (
        "evaluate_observation_span_observe",
        "evaluate_trace_observe",
        "evaluate_trace_session_observe",
    )
    for name in activity_names:
        if hasattr(eval_module, name):
            activity = getattr(eval_module, name)
            monkeypatch.setattr(activity, "delay", _make_recorder(name))

    return calls


@pytest.fixture
def populated_observe_project(db, observe_project):
    """Build a small, realistic graph for end-to-end task tests.

    2 sessions × 2 traces × 3 spans. Each trace's first span (sp_idx=0) is
    its root (``parent_span_id IS NULL``); the others have it as parent.
    Span types alternate between ``llm`` and ``tool``. Returns a dict so
    tests can grab specific entities without re-querying.
    """
    sessions = []
    traces = []
    spans = []

    for s_idx in range(2):
        session = TraceSession.objects.create(
            project=observe_project,
            name=f"Session {s_idx}",
            bookmarked=False,
        )
        sessions.append(session)

        for t_idx in range(2):
            trace = Trace.objects.create(
                project=observe_project,
                session=session,
                name=f"Trace s{s_idx}t{t_idx}",
                input={"prompt": f"input s{s_idx}t{t_idx}"},
                output={"response": f"output s{s_idx}t{t_idx}"},
                metadata={"session_idx": s_idx, "trace_idx": t_idx},
            )
            traces.append(trace)

            root_span_id = f"span_s{s_idx}t{t_idx}_0"
            for sp_idx in range(3):
                span_id = f"span_s{s_idx}t{t_idx}_{sp_idx}"
                ObservationSpan.objects.create(
                    id=span_id,
                    project=observe_project,
                    trace=trace,
                    parent_span_id=None if sp_idx == 0 else root_span_id,
                    name=f"Span s{s_idx}t{t_idx}_{sp_idx}",
                    observation_type="llm" if sp_idx % 2 == 0 else "tool",
                    start_time=timezone.now() - timedelta(seconds=10 - sp_idx),
                    end_time=timezone.now() - timedelta(seconds=9 - sp_idx),
                    input={
                        "messages": [
                            {"role": "user", "content": f"hi s{s_idx}t{t_idx}_{sp_idx}"}
                        ]
                    },
                    output={
                        "choices": [
                            {"message": {"content": f"reply s{s_idx}t{t_idx}_{sp_idx}"}}
                        ]
                    },
                    span_attributes={
                        "input": f"hi s{s_idx}t{t_idx}_{sp_idx}",
                        "output": f"reply s{s_idx}t{t_idx}_{sp_idx}",
                        "model_name": "gpt-4",
                        "provider_name": "openai",
                        "operation": "chat",
                        "prompt_tokens": "10",
                        "completion_tokens": "5",
                    },
                    model="gpt-4",
                    status="OK",
                )
            spans.extend(list(trace.observation_spans.order_by("start_time")))

    # Seed CH so endpoints that read from ClickHouse see the rows. Spans carry
    # the analytics; the curated `trace_sessions` rows back the post-P3c session
    # reads (resolve_session_fields) — ingestion dual-writes them in prod, so the
    # PG-direct fixture must seed them too or session reads resolve to "does not
    # exist".
    seed_ch_spans(spans)
    seed_ch_trace_sessions(sessions)

    return {
        "project": observe_project,
        "sessions": sessions,
        "traces": traces,
        "spans": spans,
    }
