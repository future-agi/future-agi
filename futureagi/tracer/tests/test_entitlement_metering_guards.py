"""Unit tests for entitlement, metering, and org-wide limit guards."""

import asyncio
import contextlib
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate
from temporalio.exceptions import ApplicationError

from accounts.authentication import custom_exception_handler
from agentcc.views.shadow_experiments import AgentccShadowExperimentViewSet
from ee.usage.schemas.event_types import BillingEventType
from ee.usage.schemas.events import CheckResult
from model_hub.views.dataset_result_reviews import DatasetResultReviewsView
from tfc.ee_gating import EEFeature, EEResource, FeatureUnavailable
from tfc.temporal.imagine.activities import (
    _imagine_analysis_event_id,
    run_llm_analysis,
)
from tfc.temporal.imagine.types import RunAnalysisInput
from tracer.tasks import trace_scanner as scanner_tasks
from tracer.types.scan_types import ScanConfig, TraceData
from tracer.utils import trace_scanner as scanner_utils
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
            scanner_tasks, "check_scanner_admission", return_value=False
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


@pytest.mark.unit
def test_sweep_skips_refused_orgs_and_advances_watermark():
    now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
    upper = now - timedelta(seconds=scanner_tasks._SWEEP_GRACE_SECONDS)
    old_wm = now - timedelta(hours=2)

    reader = MagicMock()
    reader.ch_now.return_value = now
    reader.root_trace_candidates.return_value = [("t-ok", now - timedelta(minutes=5))]
    cm = MagicMock()
    cm.__enter__.return_value = reader
    cm.__exit__.return_value = False

    rows = [
        {
            "project_id": "proj-paused-1",
            "project__organization_id": "org-paused",
            "sampling_rate": 1.0,
            "last_swept_at": old_wm,
        },
        {
            "project_id": "proj-paused-2",
            "project__organization_id": "org-paused",
            "sampling_rate": 1.0,
            "last_swept_at": old_wm,
        },
        {
            "project_id": "proj-ok",
            "project__organization_id": "org-ok",
            "sampling_rate": 1.0,
            "last_swept_at": old_wm,
        },
    ]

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
        admit = stack.enter_context(
            patch.object(
                scanner_tasks,
                "check_scanner_admission",
                side_effect=lambda org_id, **_: org_id == "org-ok",
            )
        )
        task = stack.enter_context(patch.object(scanner_tasks, "scan_traces_task"))
        scanner_tasks.sweep_scannable_traces._original_func()

    # Refused org checked once across its two projects, never queried in CH,
    # never dispatched, and both project watermarks advanced to upper.
    assert admit.call_count == 2
    reader.root_trace_candidates.assert_called_once_with("proj-ok", old_wm, upper)
    task.apply_async.assert_called_once_with(args=(["t-ok"], "proj-ok", True))
    assert updated_watermarks["proj-paused-1"] == {"last_swept_at": upper}
    assert updated_watermarks["proj-paused-2"] == {"last_swept_at": upper}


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
def test_imagine_analysis_activity_drains_cost_and_emits_deterministic_usage():
    allowed = CheckResult(allowed=True)
    emitted = []

    class _FakeFalconClient:
        model = "claude-sonnet-4-6"

        def __init__(self):
            self._gateway_cost = 0.0

        async def stream_completion(self, messages, tools=None):
            yield {
                "choices": [{"delta": {"content": "Hello "}, "finish_reason": None}],
            }
            yield {
                "choices": [{"delta": {"content": "world"}, "finish_reason": "stop"}],
            }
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
    with (
        patch("tfc.ee_gating.check_ee_feature", return_value=None),
        patch("ee.usage.services.metering.check_usage", return_value=allowed),
        patch("ee.falcon_ai.llm_client.FalconLLMClient", _FakeFalconClient),
        patch(
            "tfc.temporal.imagine.activities._current_activity_attempt", return_value=2
        ),
        patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
    ):
        content = asyncio.run(run_llm_analysis(inp))

    assert content == "Hello world"
    assert len(emitted) == 1
    ev = emitted[0]
    assert ev.org_id == "org-1"
    assert ev.event_type == BillingEventType.FALCON_AI_CHAT
    assert ev.event_id == _imagine_analysis_event_id("analysis-abc", 2)
    assert ev.event_id != _imagine_analysis_event_id("analysis-abc", 1)
    assert ev.amount > 0
    assert ev.properties["source"] == "imagine_analysis"
    assert ev.properties["source_id"] == "analysis-abc"
    assert ev.properties["attempt"] == 2
    assert ev.properties["input_tokens"] == 120
    assert ev.properties["output_tokens"] == 45
    assert float(ev.properties["gateway_cost_usd"]) == pytest.approx(0.0125)


# ---------------------------------------------------------------------------
# Experiment reviews annotation queue creation cap
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_dataset_result_reviews_enforces_annotation_queue_limit():
    org = MagicMock(id=uuid.uuid4())
    ws = MagicMock(id=uuid.uuid4())
    dataset = MagicMock(id=uuid.uuid4(), organization=org)
    run = MagicMock(id=uuid.uuid4(), dataset_version=MagicMock())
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
