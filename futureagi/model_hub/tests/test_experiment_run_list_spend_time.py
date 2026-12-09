"""Experiment run list metrics: spend, latency percentiles, and tokens per run."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from model_hub.services.native_run_recording import (
    mark_native_run,
    record_attempt,
    start_attempt,
)
from model_hub.services.results_catalog import catalog_metrics, list_results_runs
from model_hub.tests.test_experiment_run_control_run_ids import native_experiment


def _fake_item(
    run_id,
    *,
    status="completed",
    error=None,
    spend=None,
    latency_ms=None,
    token_usage=None,
    metadata=None,
    score_refs=None,
):
    return SimpleNamespace(
        run_id=run_id,
        status=status,
        error=error,
        cost=spend,
        latency_ms=latency_ms,
        token_usage=token_usage or {},
        metadata=metadata or {},
        score_refs=[] if score_refs is None else score_refs,
    )


def _run_stub(run_id):
    return SimpleNamespace(id=run_id)


def _mock_catalog_items(items):
    qs = MagicMock()
    qs.only.return_value = items
    return qs


def test_catalog_metrics_serves_spend_latency_and_tokens_per_run():
    run = _run_stub("run-1")
    items = [
        _fake_item(
            "run-1",
            spend=0.015,
            latency_ms=1200,
            token_usage={"prompt_tokens": 100, "completion_tokens": 40},
        ),
        _fake_item(
            "run-1",
            spend=0.025,
            latency_ms=2600,
            token_usage={"prompt_tokens": 200, "completion_tokens": 60},
        ),
    ]
    with (
        patch(
            "model_hub.services.results_catalog.ExperimentRunItem.no_workspace_objects.filter",
            return_value=_mock_catalog_items(items),
        ),
        patch("model_hub.services.results_catalog.bounded_list", side_effect=lambda x, _f: list(x)),
        patch("model_hub.services.results_catalog._bindings", return_value={}),
        patch("model_hub.services.results_catalog.comparison_keys", return_value={}),
    ):
        metrics = catalog_metrics([run])["run-1"]

    assert metrics["cost_usd"] == pytest.approx(0.04)
    assert metrics["latency_p50_s"] == pytest.approx(1.2)
    assert metrics["latency_p99_s"] == pytest.approx(2.6)
    assert metrics["tokens"] == {"prompt": 300, "completion": 100}


def test_catalog_metrics_withholds_spend_and_latency_when_any_attempt_missing():
    run = _run_stub("run-2")
    items = [
        _fake_item(
            "run-2",
            spend=0.015,
            latency_ms=1200,
            token_usage={"prompt_tokens": 100, "completion_tokens": 40},
        ),
        _fake_item(
            "run-2",
            spend=None,
            latency_ms=None,
            token_usage={},
        ),
    ]
    with (
        patch(
            "model_hub.services.results_catalog.ExperimentRunItem.no_workspace_objects.filter",
            return_value=_mock_catalog_items(items),
        ),
        patch("model_hub.services.results_catalog.bounded_list", side_effect=lambda x, _f: list(x)),
        patch("model_hub.services.results_catalog._bindings", return_value={}),
        patch("model_hub.services.results_catalog.comparison_keys", return_value={}),
    ):
        metrics = catalog_metrics([run])["run-2"]

    assert "cost_usd" not in metrics
    assert "latency_p50_s" not in metrics
    assert "latency_p99_s" not in metrics
    assert "tokens" not in metrics


def test_catalog_metrics_excludes_carried_items_from_run_totals():
    run = _run_stub("run-3")
    items = [
        _fake_item(
            "run-3",
            spend=0.05,
            latency_ms=900,
            token_usage={"prompt_tokens": 80, "completion_tokens": 20},
            metadata={},
        ),
        _fake_item(
            "run-3",
            spend=0.50,
            latency_ms=8000,
            token_usage={"prompt_tokens": 900, "completion_tokens": 300},
            metadata={"carried": True},
        ),
    ]
    with (
        patch(
            "model_hub.services.results_catalog.ExperimentRunItem.no_workspace_objects.filter",
            return_value=_mock_catalog_items(items),
        ),
        patch("model_hub.services.results_catalog.bounded_list", side_effect=lambda x, _f: list(x)),
        patch("model_hub.services.results_catalog._bindings", return_value={}),
        patch("model_hub.services.results_catalog.comparison_keys", return_value={}),
    ):
        metrics = catalog_metrics([run])["run-3"]

    assert metrics["cost_usd"] == pytest.approx(0.05)
    assert metrics["latency_p50_s"] == pytest.approx(0.9)
    assert metrics["latency_p99_s"] == pytest.approx(0.9)
    assert metrics["tokens"] == {"prompt": 80, "completion": 20}


def test_catalog_metrics_omits_totals_when_every_item_was_carried():
    run = _run_stub("run-4")
    items = [
        _fake_item(
            "run-4",
            spend=0.25,
            latency_ms=1500,
            token_usage={"prompt_tokens": 50, "completion_tokens": 10},
            metadata={"carried": True},
        ),
    ]
    with (
        patch(
            "model_hub.services.results_catalog.ExperimentRunItem.no_workspace_objects.filter",
            return_value=_mock_catalog_items(items),
        ),
        patch("model_hub.services.results_catalog.bounded_list", side_effect=lambda x, _f: list(x)),
        patch("model_hub.services.results_catalog._bindings", return_value={}),
        patch("model_hub.services.results_catalog.comparison_keys", return_value={}),
    ):
        metrics = catalog_metrics([run])["run-4"]

    assert "cost_usd" not in metrics
    assert "latency_p50_s" not in metrics
    assert "latency_p99_s" not in metrics
    assert "tokens" not in metrics


@pytest.fixture
def auth_request(org_and_ws):
    org, ws, user = org_and_ws
    return SimpleNamespace(user=user, organization=org, workspace=ws)


@pytest.mark.django_db
@pytest.mark.usefixtures("urlconf_loaded_without_workspace_context")
def test_run_list_serves_spend_and_latency_per_run(org_and_ws, auth_request):
    org, ws, user = org_and_ws
    env = native_experiment(org, ws, user, name="exp-spend", rows=["a", "b"])
    version_items = list(env["version"].items.filter(deleted=False).order_by("created_at"))
    run = env["run"]

    first = start_attempt(run, version_items[0].example_id)
    record_attempt(
        first,
        status="completed",
        output_text="ok",
        cost=0.015,
        latency_ms=1200,
        token_usage={"prompt_tokens": 100, "completion_tokens": 40},
    )
    second = start_attempt(run, version_items[1].example_id)
    record_attempt(
        second,
        status="completed",
        output_text="ok",
        cost=0.025,
        latency_ms=2600,
        token_usage={"prompt_tokens": 200, "completion_tokens": 60},
    )
    mark_native_run(run, status="completed")

    payload = list_results_runs(auth_request, str(env["dataset"].id), {})
    listed = next(r for r in payload["runs"] if r["run_id"] == str(run.id))
    metrics = listed["metrics"]

    assert metrics["cost_usd"] == pytest.approx(0.04)
    assert metrics["latency_p50_s"] == pytest.approx(1.2)
    assert metrics["latency_p99_s"] == pytest.approx(2.6)
    assert metrics["tokens"] == {"prompt": 300, "completion": 100}


@pytest.mark.django_db
@pytest.mark.usefixtures("urlconf_loaded_without_workspace_context")
def test_run_list_withholds_spend_and_latency_when_an_attempt_recorded_none(
    org_and_ws, auth_request
):
    org, ws, user = org_and_ws
    env = native_experiment(org, ws, user, name="exp-partial", rows=["a", "b"])
    version_items = list(env["version"].items.filter(deleted=False).order_by("created_at"))
    run = env["run"]

    first = start_attempt(run, version_items[0].example_id)
    record_attempt(
        first,
        status="completed",
        output_text="ok",
        cost=0.015,
        latency_ms=1200,
        token_usage={"prompt_tokens": 100, "completion_tokens": 40},
    )
    second = start_attempt(run, version_items[1].example_id)
    record_attempt(second, status="completed", output_text="ok")
    mark_native_run(run, status="completed")

    payload = list_results_runs(auth_request, str(env["dataset"].id), {})
    listed = next(r for r in payload["runs"] if r["run_id"] == str(run.id))
    metrics = listed["metrics"]

    assert "cost_usd" not in metrics
    assert "latency_p50_s" not in metrics
    assert "latency_p99_s" not in metrics
    assert "tokens" not in metrics
