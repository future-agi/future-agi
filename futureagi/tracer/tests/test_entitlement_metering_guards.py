"""Unit tests for entitlement, metering, and org-wide limit guards."""

import asyncio
import contextlib
import dataclasses
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.db.utils import OperationalError
from redis.exceptions import ConnectionError as RedisConnectionError
from rest_framework.test import APIRequestFactory, force_authenticate
from temporalio.exceptions import ActivityError, ApplicationError
from temporalio.testing import ActivityEnvironment

from accounts.authentication import custom_exception_handler
from agentcc.views.shadow_experiments import AgentccShadowExperimentViewSet
from ee.usage.schemas.event_types import BillingEventType
from ee.usage.schemas.events import CheckResult
from model_hub.views.dataset_result_reviews import DatasetResultReviewsView
from tfc.capabilities.errors import CapabilityDenied
from tfc.ee_gating import EEFeature, EEResource, FeatureUnavailable
from tfc.temporal.imagine.activities import run_llm_analysis
from tfc.temporal.imagine.types import ImagineAnalysisInput, RunAnalysisInput
from tfc.temporal.imagine.workflows import ImagineAnalysisWorkflow
from tracer.tasks import trace_scanner as scanner_tasks
from tracer.types.scan_types import ScanConfig, TraceData
from tracer.utils import trace_scanner as scanner_utils
from tracer.utils.trace_scanner import ScannerAdmission
from tracer.views.imagine_analysis import ImagineAnalysisView

# ---------------------------------------------------------------------------
# Error Feed scanner admission & sweep watermark
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_scan_and_write_skips_when_error_feed_feature_denied():
    tids = [str(uuid.uuid4())]
    with (
        patch.object(
            scanner_utils,
            "get_scan_config",
            return_value=ScanConfig(
                sampling_rate=1.0, scan_version="v7.2", enabled=True, org_id="org-1"
            ),
        ),
        patch.object(scanner_utils, "apply_sampling", side_effect=lambda x, r: x),
        patch.object(scanner_utils, "filter_already_scanned", side_effect=lambda x: x),
        patch(
            "tfc.ee_gating.check_ee_feature",
            side_effect=FeatureUnavailable(EEFeature.ERROR_FEED, detail="not enabled"),
        ) as feat_check,
        patch("ee.usage.services.metering.check_usage") as usage_check,
        patch.object(scanner_utils, "fetch_trace_data") as fetch,
        patch.object(scanner_utils, "TraceScanner") as scanner_cls,
    ):
        res = scanner_utils.scan_and_write(tids, "proj-1")

    assert res == []
    feat_check.assert_called_once_with(EEFeature.ERROR_FEED, org_id="org-1")
    usage_check.assert_not_called()
    fetch.assert_not_called()
    scanner_cls.assert_not_called()


@pytest.mark.unit
def test_scan_and_write_skips_when_usage_paused_or_exhausted():
    tids = [str(uuid.uuid4())]
    denied = CheckResult(
        allowed=False,
        error_code="BUDGET_PAUSED",
        reason="Usage is paused",
        dimension="total_spend",
    )
    with (
        patch.object(
            scanner_utils,
            "get_scan_config",
            return_value=ScanConfig(
                sampling_rate=1.0, scan_version="v7.2", enabled=True, org_id="org-1"
            ),
        ),
        patch.object(scanner_utils, "apply_sampling", side_effect=lambda x, r: x),
        patch.object(scanner_utils, "filter_already_scanned", side_effect=lambda x: x),
        patch("tfc.ee_gating.check_ee_feature", return_value=None),
        patch("ee.usage.services.metering.check_usage", return_value=denied) as chk,
        patch.object(scanner_utils, "fetch_trace_data") as fetch,
        patch.object(scanner_utils, "TraceScanner") as scanner_cls,
    ):
        res = scanner_utils.scan_and_write(tids, "proj-1")

    assert res == []
    chk.assert_called_once_with("org-1", BillingEventType.TRACE_ERROR_ANALYSIS.value)
    fetch.assert_not_called()
    scanner_cls.assert_not_called()


@pytest.mark.unit
def test_scan_and_write_rechecks_admission_before_each_subchunk():
    tids = [str(uuid.uuid4()) for _ in range(7)]
    allowed = CheckResult(allowed=True)
    denied = CheckResult(
        allowed=False,
        error_code="BUDGET_PAUSED",
        reason="Usage is paused",
        dimension="total_spend",
    )
    scanned_chunks = []

    class _FakeScanner:
        def scan_batch(self, batch):
            scanned_chunks.append(len(batch))
            return [
                SimpleNamespace(trace_id=b["trace_id"], issues=[], error=None)
                for b in batch
            ]

    with (
        patch.object(
            scanner_utils,
            "get_scan_config",
            return_value=ScanConfig(
                sampling_rate=1.0, scan_version="v7.2", enabled=True, org_id="org-1"
            ),
        ),
        patch.object(scanner_utils, "apply_sampling", side_effect=lambda x, r: x),
        patch.object(scanner_utils, "filter_already_scanned", side_effect=lambda x: x),
        patch("tfc.ee_gating.check_ee_feature", return_value=None),
        patch(
            "ee.usage.services.metering.check_usage", side_effect=[allowed, denied]
        ) as chk,
        patch.object(
            scanner_utils,
            "fetch_trace_data",
            return_value=[TraceData(trace_id=t, spans=[]) for t in tids],
        ),
        patch.object(scanner_utils, "TraceScanner", _FakeScanner),
        patch.object(scanner_utils, "write_scan_results", return_value=5),
        patch.object(scanner_utils, "_emit_scanner_billing"),
    ):
        res = scanner_utils.scan_and_write(tids, "proj-1")

    assert scanned_chunks == [5]
    assert len(res) == 5
    assert chk.call_count == 2


@pytest.mark.unit
def test_scan_traces_task_skips_refused_org_before_sleep_and_embed():
    with (
        patch.object(
            scanner_tasks,
            "get_scan_config",
            return_value=ScanConfig(
                sampling_rate=1.0, scan_version="v7.2", enabled=True, org_id="org-1"
            ),
        ),
        patch.object(
            scanner_tasks,
            "check_scanner_admission",
            return_value=ScannerAdmission.DENIED,
        ) as admit,
        patch.object(scanner_tasks.time, "sleep") as sleep_fn,
        patch.object(scanner_tasks, "scan_and_write") as scan_fn,
        patch.object(scanner_tasks, "embed_trace_inputs_task") as embed_task,
    ):
        scanner_tasks.scan_traces_task._original_func(["t1"], "proj-1")

    admit.assert_called_once_with("org-1", project_id="proj-1")
    sleep_fn.assert_not_called()
    scan_fn.assert_not_called()
    embed_task.apply_async.assert_not_called()


_SWEEP_NOW = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
_SWEEP_UPPER = _SWEEP_NOW - timedelta(seconds=scanner_tasks._SWEEP_GRACE_SECONDS)
_OLD_WATERMARK = _SWEEP_NOW - timedelta(hours=2)


def _sweep_row(project_id, org_id):
    return {
        "project_id": project_id,
        "project__organization_id": org_id,
        "sampling_rate": 1.0,
        "last_swept_at": _OLD_WATERMARK,
    }


def _sweep(rows, *patches):
    """Run one sweep over ``rows`` with one pending trace per project. Returns
    the reader, the scan task and the watermark written per project."""
    now = _SWEEP_NOW
    reader = MagicMock()
    reader.ch_now.return_value = now
    reader.root_trace_candidates.return_value = [("t-ok", now - timedelta(minutes=5))]
    cm = MagicMock()
    cm.__enter__.return_value = reader
    cm.__exit__.return_value = False

    cfg_model = MagicMock()
    cfg_model.no_workspace_objects.filter.return_value.order_by.return_value.values.return_value = rows
    updated_watermarks = {}

    def _filter_side_effect(*args, **kwargs):
        if "project_id" in kwargs:
            proj = kwargs["project_id"]
            m = MagicMock()
            m.update.side_effect = lambda **u: updated_watermarks.setdefault(proj, u)
            return m
        return cfg_model.no_workspace_objects.filter.return_value

    cfg_model.no_workspace_objects.filter.side_effect = _filter_side_effect

    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(scanner_tasks, "get_reader", return_value=cm))
        stack.enter_context(patch.object(scanner_tasks, "TraceScanConfig", cfg_model))
        stack.enter_context(
            patch.object(
                scanner_tasks, "filter_already_scanned", side_effect=lambda x: x
            )
        )
        stack.enter_context(
            patch.object(
                scanner_tasks, "is_trace_sampled", side_effect=lambda tid, r: True
            )
        )
        for extra in patches:
            stack.enter_context(extra)
        task = stack.enter_context(patch.object(scanner_tasks, "scan_traces_task"))
        scanner_tasks.sweep_scannable_traces._original_func()
    return reader, task, updated_watermarks


@pytest.mark.unit
def test_sweep_skips_refused_orgs_and_advances_watermark():
    admit = MagicMock(
        side_effect=lambda org_id, **_: (
            ScannerAdmission.ALLOWED if org_id == "org-ok" else ScannerAdmission.DENIED
        )
    )
    reader, task, watermarks = _sweep(
        [
            _sweep_row("proj-paused-1", "org-paused"),
            _sweep_row("proj-paused-2", "org-paused"),
            _sweep_row("proj-ok", "org-ok"),
        ],
        patch.object(scanner_tasks, "check_scanner_admission", admit),
    )

    # Refused org checked once across its two projects, never queried in CH,
    # never dispatched, and both project watermarks advanced to upper.
    assert admit.call_count == 2
    reader.root_trace_candidates.assert_called_once_with(
        "proj-ok", _OLD_WATERMARK, _SWEEP_UPPER
    )
    task.apply_async.assert_called_once_with(args=(["t-ok"], "proj-ok", True))
    assert watermarks["proj-paused-1"] == {"last_swept_at": _SWEEP_UPPER}
    assert watermarks["proj-paused-2"] == {"last_swept_at": _SWEEP_UPPER}


def _usage_refusal(error_code):
    return {
        "return_value": CheckResult(
            allowed=False, error_code=error_code, reason=error_code
        )
    }


_ANSWERED = {"return_value": None}
_USABLE = {"return_value": CheckResult(allowed=True)}

_ADMISSION_CASES = [
    pytest.param(_ANSWERED, _USABLE, ScannerAdmission.ALLOWED, id="allowed"),
    pytest.param(
        {"side_effect": FeatureUnavailable(EEFeature.ERROR_FEED, detail="not enabled")},
        _USABLE,
        ScannerAdmission.DENIED,
        id="feature-not-in-plan",
    ),
    *(
        pytest.param(_ANSWERED, _usage_refusal(code), ScannerAdmission.DENIED, id=code)
        for code in (
            "BUDGET_PAUSED",
            "PAYMENT_REQUIRED",
            "FREE_TIER_LIMIT",
            "BALANCE_EXHAUSTED",
        )
    ),
    *(
        pytest.param(_ANSWERED, _usage_refusal(code), ScannerAdmission.ERROR, id=code)
        for code in ("BUDGET_CHECK_UNAVAILABLE", "PAUSE_CHECK_UNAVAILABLE")
    ),
    pytest.param(
        {
            "side_effect": FeatureUnavailable(
                EEFeature.ERROR_FEED,
                detail="Feature entitlement service is unavailable.",
            )
        },
        _USABLE,
        ScannerAdmission.ERROR,
        id="entitlement-service-down",
    ),
    pytest.param(
        {
            "side_effect": CapabilityDenied(
                feature_id="error_feed", reason_code="RESOLVER_UNAVAILABLE"
            )
        },
        _USABLE,
        ScannerAdmission.ERROR,
        id="resolver-unavailable",
    ),
    pytest.param(
        {"side_effect": OperationalError("database is away")},
        _USABLE,
        ScannerAdmission.ERROR,
        id="feature-check-raises",
    ),
    pytest.param(
        _ANSWERED,
        {"side_effect": RedisConnectionError("redis is away")},
        ScannerAdmission.ERROR,
        id="usage-check-raises",
    ),
]


@pytest.mark.unit
@pytest.mark.parametrize(("feature", "usage", "expected"), _ADMISSION_CASES)
def test_sweep_moves_the_watermark_only_for_an_answered_check(feature, usage, expected):
    """The real admission decides: a refusal skips the window for good, a check
    that failed leaves the watermark, so the traces are still due next tick."""
    with (
        patch("tfc.ee_gating.check_ee_feature", **feature),
        patch("ee.usage.services.metering.check_usage", **usage),
    ):
        assert (
            scanner_utils.check_scanner_admission("org-1", project_id="proj-1")
            is expected
        )
        reader, task, watermarks = _sweep([_sweep_row("proj-1", "org-1")])

    if expected is ScannerAdmission.ALLOWED:
        task.apply_async.assert_called_once_with(args=(["t-ok"], "proj-1", True))
        assert watermarks == {
            "proj-1": {"last_swept_at": _SWEEP_NOW - timedelta(minutes=5)}
        }
        return
    task.apply_async.assert_not_called()
    reader.root_trace_candidates.assert_not_called()
    if expected is ScannerAdmission.DENIED:
        assert watermarks == {"proj-1": {"last_swept_at": _SWEEP_UPPER}}
    else:
        assert watermarks == {}


@pytest.mark.unit
def test_sweep_scans_the_window_of_a_redis_outage_on_the_next_tick():
    """Through the real usage check: Redis is away for one tick, then back."""
    redis = MagicMock()
    redis.get.side_effect = RedisConnectionError("redis is away")
    row = _sweep_row("proj-1", "org-1")
    with (
        patch("tfc.ee_gating.check_ee_feature", return_value=None),
        patch("ee.usage.services.metering.get_redis", return_value=redis),
    ):
        _, task, watermarks = _sweep([row])
    task.apply_async.assert_not_called()
    assert watermarks == {}

    with (
        patch("tfc.ee_gating.check_ee_feature", return_value=None),
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=CheckResult(allowed=True),
        ),
    ):
        reader, task, _ = _sweep([row])
    reader.root_trace_candidates.assert_called_once_with(
        "proj-1", _OLD_WATERMARK, _SWEEP_UPPER
    )
    task.apply_async.assert_called_once_with(args=(["t-ok"], "proj-1", True))


# ---------------------------------------------------------------------------
# Trace-view AI analysis (ImagineAnalysisView + run_llm_analysis activity)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_imagine_analysis_view_returns_402_when_usage_denied():
    org = MagicMock(id=uuid.uuid4())
    user = MagicMock(id=uuid.uuid4(), is_authenticated=True, organization=org)
    user.can_write_to_workspace.return_value = True
    saved_view = MagicMock(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        workspace=MagicMock(),
        created_by_id=user.id,
        config={"widgets": []},
    )
    denied = CheckResult(
        allowed=False,
        error_code="BUDGET_PAUSED",
        reason="Usage is paused because monthly spend cap was reached.",
        dimension="total_spend",
    )

    factory = APIRequestFactory()
    req = factory.post(
        "/tracer/imagine-analysis/",
        data={
            "saved_view_id": str(saved_view.id),
            "project_id": str(saved_view.project_id),
            "trace_id": str(uuid.uuid4()),
            "rerun": True,
            "widgets": [{"widget_id": "w1", "prompt": "Summarize"}],
        },
        format="json",
    )
    force_authenticate(req, user=user)
    req.organization = org

    existing_qs = MagicMock()
    existing_qs.__iter__.return_value = iter([])

    with (
        patch.object(
            ImagineAnalysisView, "_get_scoped_saved_view", return_value=saved_view
        ),
        patch.object(ImagineAnalysisView, "_trace_in_saved_view", return_value=True),
        patch(
            "tracer.views.imagine_analysis.ImagineAnalysis.objects.filter",
            return_value=existing_qs,
        ),
        patch(
            "tracer.views.imagine_analysis.ImagineAnalysis.objects.get_or_create"
        ) as get_or_create,
        patch("tfc.ee_gating.check_ee_feature", return_value=None),
        patch("ee.usage.services.metering.check_usage", return_value=denied) as chk,
        patch("tfc.temporal.imagine.client.start_imagine_analysis") as start_wf,
    ):
        resp = ImagineAnalysisView.as_view()(req)

    assert resp.status_code == 402
    chk.assert_called_once_with(str(org.id), BillingEventType.FALCON_AI_CHAT)
    get_or_create.assert_not_called()
    start_wf.assert_not_called()


@pytest.mark.unit
def test_imagine_analysis_activity_blocks_before_llm_when_usage_denied():
    denied = CheckResult(
        allowed=False,
        error_code="BUDGET_PAUSED",
        reason="Usage is paused",
        dimension="total_spend",
    )
    inp = RunAnalysisInput(
        prompt="Summarize",
        trace_context="Trace ID: t1",
        org_id="org-1",
        analysis_id="analysis-123",
    )
    with (
        patch("tfc.ee_gating.check_ee_feature", return_value=None),
        patch("ee.usage.services.metering.check_usage", return_value=denied) as chk,
        patch("ee.falcon_ai.llm_client.FalconLLMClient") as llm_cls,
    ):
        with pytest.raises(ApplicationError) as exc_info:
            asyncio.run(run_llm_analysis(inp))

    assert exc_info.value.type == "UsageLimitExceeded"
    assert exc_info.value.non_retryable is True
    chk.assert_called_once_with("org-1", BillingEventType.FALCON_AI_CHAT)
    llm_cls.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize(
    ("cause", "shown"),
    [
        (
            ApplicationError("Usage is paused", type="UsageLimitExceeded"),
            "Usage is paused",
        ),
        (
            ApplicationError("Falcon AI is not enabled", type="FeatureUnavailable"),
            "Falcon AI is not enabled",
        ),
        (
            ApplicationError("bedrock: secret detail", type="ThrottlingException"),
            "LLM analysis failed after retries",
        ),
    ],
)
def test_imagine_workflow_saves_why_the_analysis_failed(cause, shown):
    failure = ActivityError(
        "Activity task failed",
        scheduled_event_id=1,
        started_event_id=2,
        identity="worker",
        activity_type="run_llm_analysis",
        activity_id="1",
        retry_state=None,
    )
    failure.__cause__ = cause
    saved = []

    async def execute_activity(name, arg, **_kwargs):
        if name == "fetch_trace_data":
            return "Trace ID: t1"
        if name == "run_llm_analysis":
            raise failure
        saved.append(arg)

    with patch("temporalio.workflow.execute_activity", side_effect=execute_activity):
        with pytest.raises(ActivityError) as raised:
            asyncio.run(
                ImagineAnalysisWorkflow().run(
                    ImagineAnalysisInput(
                        analysis_id="analysis-123",
                        trace_id="t1",
                        project_id="project-1",
                        prompt="Summarize",
                        org_id="org-1",
                    )
                )
            )

    assert raised.value is failure
    assert [(row.analysis_id, row.status, row.error) for row in saved] == [
        ("analysis-123", "failed", shown)
    ]


def _run_imagine_activity(*, run_id="run-1", attempt=1, reply=("Hello ", "world")):
    """Run the activity as one attempt of one workflow run of the same analysis.
    Returns its content (None when it failed) and the usage events it emitted."""
    allowed = CheckResult(allowed=True)
    emitted = []

    class _FakeFalconClient:
        model = "claude-sonnet-4-6"

        def __init__(self):
            self._gateway_cost = 0.0

        async def stream_completion(self, messages, tools=None):
            for text in reply:
                yield {"choices": [{"delta": {"content": text}}]}
            yield {"choices": [{"delta": {}, "finish_reason": "stop"}]}
            # Final metadata frame arrives AFTER finish_reason == "stop".
            self._gateway_cost += 0.0125
            yield {
                "choices": [],
                "usage": {"prompt_tokens": 120, "completion_tokens": 45},
            }

    inp = RunAnalysisInput(
        prompt="Summarize",
        trace_context="Trace ID: t1",
        org_id="org-1",
        analysis_id="analysis-abc",
    )
    env = ActivityEnvironment()
    env.info = dataclasses.replace(
        env.info,
        workflow_id="imagine-analysis-analysis-abc",
        workflow_run_id=run_id,
        activity_id="2",
        attempt=attempt,
    )
    content = None
    with (
        patch("tfc.ee_gating.check_ee_feature", return_value=None),
        patch("ee.usage.services.metering.check_usage", return_value=allowed),
        patch("ee.falcon_ai.llm_client.FalconLLMClient", _FakeFalconClient),
        patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
        contextlib.nullcontext()
        if any(reply)
        else pytest.raises(Exception, match="LLM returned empty response"),
    ):
        content = asyncio.run(env.run(run_llm_analysis, inp))
    return content, emitted


@pytest.mark.unit
def test_imagine_analysis_activity_drains_cost_and_emits_usage():
    content, emitted = _run_imagine_activity(attempt=2)

    assert content == "Hello world"
    assert len(emitted) == 1
    ev = emitted[0]
    assert ev.org_id == "org-1"
    assert ev.event_type == BillingEventType.FALCON_AI_CHAT
    # Given, not generated: ``emit`` keeps only such an event while Redis is away.
    assert "event_id" in ev.model_fields_set
    assert ev.amount > 0
    assert ev.properties["source"] == "imagine_analysis"
    assert ev.properties["source_id"] == "analysis-abc"
    assert ev.properties["attempt"] == 2
    assert ev.properties["input_tokens"] == 120
    assert ev.properties["output_tokens"] == 45
    assert float(ev.properties["gateway_cost_usd"]) == pytest.approx(0.0125)


@pytest.mark.unit
def test_imagine_analysis_retries_of_one_run_are_billed_once():
    """The consumer keeps one event per id, so every attempt has to share it,
    also those that paid for an empty reply before the one that worked."""
    events = []
    for attempt in range(1, 5):
        content, emitted = _run_imagine_activity(attempt=attempt, reply=())
        assert content is None
        events += emitted
    content, emitted = _run_imagine_activity(attempt=5)
    assert content == "Hello world"
    events += emitted

    assert [ev.properties["attempt"] for ev in events] == [1, 2, 3, 4, 5]
    assert len({ev.event_id for ev in events}) == 1


@pytest.mark.unit
def test_imagine_analysis_rerun_is_billed_again():
    """A rerun reuses the analysis row and its workflow id, but is a new run."""
    _, first = _run_imagine_activity(run_id="run-1")
    _, rerun = _run_imagine_activity(run_id="run-2")

    assert first[0].properties["source_id"] == rerun[0].properties["source_id"]
    assert first[0].event_id != rerun[0].event_id


# ---------------------------------------------------------------------------
# Experiment reviews annotation queue creation cap
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_dataset_result_reviews_enforces_annotation_queue_limit():
    org = MagicMock(id=uuid.uuid4())
    ws = MagicMock(id=uuid.uuid4())
    dataset = MagicMock(id=uuid.uuid4(), organization=org)
    # No captured version: the examples are shown as they are stored.
    run = MagicMock(
        id=uuid.uuid4(), dataset_version=MagicMock(), dataset_version_id=None
    )
    ex_id = uuid.uuid4()
    label_id = uuid.uuid4()
    example = SimpleNamespace(
        example_id=ex_id, input={"q": "hi"}, expected="ok", legacy_row=MagicMock()
    )
    run_item = SimpleNamespace(example_id=ex_id, output="ans")
    label = SimpleNamespace(id=label_id, settings={})

    view = DatasetResultReviewsView()
    view.can_edit = True
    view.dataset = dataset
    view.workspace = ws
    view.lock_dataset = MagicMock()

    req = MagicMock()
    req.user = MagicMock(id=uuid.uuid4())
    req.validated_data = {
        "mode": "rubric",
        "name": "q4",
        "instructions": "",
        "run_id": run.id,
        "example_ids": [ex_id],
        "label_ids": [label_id],
        "blind": False,
    }

    existing_name_qs = MagicMock()
    existing_name_qs.exists.return_value = False

    limit_exc = FeatureUnavailable(
        EEResource.ANNOTATION_QUEUES, detail="Annotation queue limit reached"
    )

    post_fn = DatasetResultReviewsView.post.__wrapped__.__wrapped__.__wrapped__
    with (
        patch("model_hub.views.dataset_result_reviews.live_runs") as live_runs_mock,
        patch(
            "model_hub.views.dataset_result_reviews.DatasetVersionItem.no_workspace_objects.filter",
            return_value=[example],
        ),
        patch(
            "model_hub.views.dataset_result_reviews.ExperimentRunItem.no_workspace_objects.filter",
            return_value=[run_item],
        ),
        patch(
            "model_hub.views.dataset_result_reviews.AnnotationsLabels.no_workspace_objects.filter",
            return_value=[label],
        ),
        patch(
            "model_hub.views.dataset_result_reviews.AnnotationQueue.no_workspace_objects.filter",
            return_value=existing_name_qs,
        ),
        patch(
            "model_hub.views.annotation_queues._check_annotation_queue_create_limit",
            side_effect=limit_exc,
        ) as check_limit,
        patch(
            "model_hub.views.dataset_result_reviews.AnnotationQueue.objects.create"
        ) as queue_create,
    ):
        live_runs_mock.return_value.filter.return_value.first.return_value = run
        with pytest.raises(FeatureUnavailable) as exc_info:
            post_fn(view, req, str(dataset.id))

    check_limit.assert_called_once_with(org, ws)
    queue_create.assert_not_called()
    resp = custom_exception_handler(exc_info.value, {"request": req})
    assert resp.status_code == 402


# ---------------------------------------------------------------------------
# Shadow experiments org-wide cap (no_workspace_objects)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_shadow_experiment_create_counts_org_wide_across_workspaces():
    org = MagicMock(id=uuid.uuid4())
    req = MagicMock()
    req.organization = org
    req.user = MagicMock(id=uuid.uuid4())
    req.data = {}

    view = AgentccShadowExperimentViewSet()
    org_wide_qs = MagicMock()
    org_wide_qs.count.return_value = 3
    limit_exc = FeatureUnavailable(
        EEResource.SHADOW_EXPERIMENTS, detail="Shadow experiments limit reached"
    )

    with (
        patch(
            "agentcc.models.shadow_experiment.AgentccShadowExperiment.no_workspace_objects.filter",
            return_value=org_wide_qs,
        ) as no_ws_filter,
        patch(
            "agentcc.models.shadow_experiment.AgentccShadowExperiment.objects.filter"
        ) as ws_filter,
        patch(
            "tfc.ee_gating.check_ee_can_create", side_effect=limit_exc
        ) as check_create,
    ):
        with pytest.raises(FeatureUnavailable) as exc_info:
            view.create(req)

    no_ws_filter.assert_called_once_with(organization=org, deleted=False)
    ws_filter.assert_not_called()
    check_create.assert_called_once_with(
        EEResource.SHADOW_EXPERIMENTS,
        org_id=str(org.id),
        current_count=3,
    )
    resp = custom_exception_handler(exc_info.value, {"request": req})
    assert resp.status_code == 402
