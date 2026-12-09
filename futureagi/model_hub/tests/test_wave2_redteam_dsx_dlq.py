"""Operation Shatterproof Wave-2 regression suite for Future AGI Backend.

Covers DSX P0-5, P0-6, P1-2, P1-3, P1-4, P1-5, P1-6, P2-3, P2-4, P2-5
and Deployment Journey DJ-106 without requiring an external Postgres instance.
"""

from __future__ import annotations

import io
import json
import math
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest


# ---------------------------------------------------------------------------
# DSX P1-2 & P2-5: FileProcessor & normalize_cell_value hardening
# ---------------------------------------------------------------------------


def _named_bytes(name: str, data: bytes) -> io.BytesIO:
    buf = io.BytesIO(data)
    buf.name = name
    return buf


def test_wave2_p1_2_utf8_bom_csv_and_json():
    from model_hub.utils.file_reader import FileProcessor

    bom_csv = _named_bytes("bom.csv", b"\xef\xbb\xbfinput,output\nhello,world\n")
    df, err = FileProcessor.process_file(bom_csv)
    assert err is None
    assert list(df.columns) == ["input", "output"]
    assert "\ufeff" not in df.columns[0]

    bom_json = _named_bytes(
        "bom.json", b'\xef\xbb\xbf{"a": [1, 2], "b": [1, 2, 3]}'
    )
    df_j, err_j = FileProcessor.process_file(bom_json)
    assert err_j is None
    assert len(df_j) == 1
    assert list(df_j.columns) == ["a", "b"]


def test_wave2_p1_2_unclosed_quote_csv_rejected():
    from model_hub.utils.file_reader import FileProcessor

    malformed = _named_bytes("unclosed.csv", b'a,b\n1,"unclosed\n2,3\n4,5\n')
    df, err = FileProcessor.process_file(malformed)
    assert df is None
    assert err is not None
    assert "unclosed" in err.lower() or "quote" in err.lower()


def test_wave2_p1_2_deduplicate_columns_no_collision():
    from model_hub.utils.file_reader import FileProcessor

    deduped = FileProcessor._deduplicate_columns(["a", "a_1", "a", "a_2", "a"])
    assert len(deduped) == len(set(deduped))
    assert deduped == ["a", "a_1", "a_2", "a_2_1", "a_3"]


def test_wave2_p1_2_nul_bytes_rejected():
    from model_hub.utils.file_reader import FileProcessor

    nul_csv = _named_bytes("nul.csv", b"a,b\nhello\x00world,ok\n")
    df, err = FileProcessor.process_file(nul_csv)
    assert df is None and err is not None and "nul" in err.lower()

    nul_jsonl = _named_bytes("nul.jsonl", b'{"a":"ok\\u0000bad"}\n')
    df_j, err_j = FileProcessor.process_file(nul_jsonl)
    assert df_j is None and err_j is not None and "nul" in err_j.lower()


def test_wave2_p1_2_nested_nan_rejected_and_normalized_safely():
    from model_hub.utils.file_reader import FileProcessor
    from model_hub.views.datasets.create.file_upload import normalize_cell_value

    nan_json = _named_bytes("nan.json", b'[{"a": {"x": NaN}}]')
    df, err = FileProcessor.process_file(nan_json)
    assert df is None and err is not None

    # Defense-in-depth inside normalize_cell_value: never crash on nested NaN/Inf/NUL.
    out = normalize_cell_value({"x": float("nan"), "y": float("inf"), "s": "hi\x00there"})
    parsed = json.loads(out)
    assert parsed == {"x": None, "y": None, "s": "hithere"}


def test_wave2_p2_5_empty_0_byte_csv_clean_error():
    from model_hub.utils.file_reader import FileProcessor

    empty = _named_bytes("empty.csv", b"")
    df, err = FileProcessor.process_file(empty)
    assert df is None
    assert err == "The file contains no data"


# ---------------------------------------------------------------------------
# DSX P0-6 & P2-3: Frozen Experiment Results Provenance & Mixed-Unit Diff
# ---------------------------------------------------------------------------


def test_wave2_p0_6_frozen_results_blocks_forged_rows_under_real_run_id():
    from model_hub.services.experiment_frozen_results import (
        FrozenResultsError,
        MAX_FROZEN_ROWS,
        freeze_experiment_results,
    )
    from model_hub.views.experiment_frozen_results import (
        ExperimentFrozenResultsListView,
    )
    from model_hub.utils.json_parser import BoundedJSONParser

    assert BoundedJSONParser in ExperimentFrozenResultsListView.parser_classes

    exp_id = uuid4()
    exp = SimpleNamespace(id=exp_id, run_metadata={})
    failing_run = SimpleNamespace(
        id=uuid4(),
        experiment_id=exp_id,
        dataset_version_id=uuid4(),
    )

    # Attempting to forge 100% metrics under a real run_id must be rejected with 400.
    with pytest.raises(FrozenResultsError) as exc_info:
        freeze_experiment_results(
            exp,
            failing_run,
            label="Forged Prod Gate",
            rows=[{"example_id": "ex-1", "scores": {"accuracy": 1.0}}],
            persist=False,
        )
    assert exc_info.value.status_code == 400

    # Unbounded row count DoS must be rejected.
    too_many = [{"example_id": f"ex-{i}", "scores": {"a": 1.0}} for i in range(MAX_FROZEN_ROWS + 1)]
    with pytest.raises(FrozenResultsError) as exc_rows:
        freeze_experiment_results(exp, None, rows=too_many, persist=False)
    assert exc_rows.value.status_code == 400


def test_wave2_p2_3_mixed_direction_row_delta_is_null():
    from model_hub.services.experiment_frozen_results import (
        diff_against_frozen_snapshot,
        freeze_experiment_results,
    )

    exp = SimpleNamespace(id=uuid4(), run_metadata={})
    snap = freeze_experiment_results(
        exp,
        None,
        rows=[
            {
                "example_id": "ex-1",
                "scores": {
                    "accuracy": {"value": 0.5},
                    "latency_ms": {"value": 200.0},
                },
            }
        ],
        metrics={
            "accuracy": {"score": 0.5, "direction": "higher"},
            "latency_ms": {"score": 200.0, "direction": "lower"},
        },
        persist=False,
    )
    diff = diff_against_frozen_snapshot(
        snap,
        candidate_rows=[
            {
                "example_id": "ex-1",
                "scores": {
                    "accuracy": {"value": 0.9},
                    "latency_ms": {"value": 100.0},
                },
            }
        ],
        candidate_metrics={
            "accuracy": {"score": 0.9, "direction": "higher"},
            "latency_ms": {"score": 100.0, "direction": "lower"},
        },
    )
    row_diff = diff["row_diffs"][0]
    assert row_diff["regression_status"] == "improved"
    assert row_diff["delta"] is None
    assert row_diff["score_deltas"]["accuracy"] == pytest.approx(0.4)
    assert row_diff["score_deltas"]["latency_ms"] == pytest.approx(-100.0)


# ---------------------------------------------------------------------------
# DSX P0-5, P1-5, P2-4: Dataset Permissions & Viewer Comparison Guard
# ---------------------------------------------------------------------------


def test_wave2_p0_5_p1_5_p2_4_permissions_and_readonly_ranking():
    from model_hub.services import dataset_permissions
    from model_hub.views.experiments import (
        _can_persist_experiment_comparison,
        rank_and_persist_comparisons,
    )

    # P1-5: evaluation mapped in PARENTS.
    assert dataset_permissions.PARENTS["evaluation"] == ("UserEvalMetric", "dataset_id")

    # P2-4: ExperimentDelete* require "manage", not "run".
    for view_name in ("ExperimentDeleteView", "ExperimentDeleteV2View"):
        assert view_name not in dataset_permissions.RUN_ACTIONS
        assert view_name in dataset_permissions.MANAGE_ACTIONS
        fake_view = type(view_name, (), {})()
        fake_req = SimpleNamespace(method="DELETE")
        assert dataset_permissions.operation_permission(fake_req, fake_view) == "manage"

    # P0-5: viewer cannot persist comparison rankings.
    viewer_user = SimpleNamespace(can_write_to_workspace=lambda ws: False)
    viewer_req = SimpleNamespace(user=viewer_user, workspace=SimpleNamespace(id=1))
    exp = SimpleNamespace(dataset=None)
    assert _can_persist_experiment_comparison(viewer_req, exp) is False

    metrics = [
        {
            "dataset_id": str(uuid4()),
            "avg_completion_tokens": 10,
            "avg_total_tokens": 20,
            "avg_response_time": 0.5,
            "avg_score": 0.9,
        },
        {
            "dataset_id": str(uuid4()),
            "avg_completion_tokens": 20,
            "avg_total_tokens": 40,
            "avg_response_time": 1.0,
            "avg_score": 0.5,
        },
    ]
    with patch("model_hub.views.experiments.ExperimentComparison.objects.update_or_create") as mock_write:
        rank_and_persist_comparisons(
            str(uuid4()),
            metrics,
            {"response_time": 1, "total_tokens": 1, "completion_tokens": 1},
            persist=False,
        )
        mock_write.assert_not_called()
    assert metrics[0]["rank"] == 1
    assert metrics[1]["rank"] == 2


# ---------------------------------------------------------------------------
# DSX P1-4: Percentiles, Numeric Score Parsing & experiment_run_read NaN Guards
# ---------------------------------------------------------------------------


def test_wave2_p1_4_percentiles_and_run_read_nan_guards():
    from model_hub.services.experiment_run_read import _score_ref
    from tfc.utils.functions import _parse_finite_float, calculate_percentiles

    pcts = calculate_percentiles([0.9, 0.8, float("nan"), float("inf"), float("-inf")])
    assert pcts
    assert all(math.isfinite(v) for v in pcts.values())
    assert pcts["p50"] == pytest.approx(0.85)

    # Negative and scientific-notation scores preserved; malformed & non-finite rejected.
    assert _parse_finite_float(-0.5) == -0.5
    assert _parse_finite_float("1e-05") == pytest.approx(1e-5)
    assert _parse_finite_float("1.2.3") is None
    assert _parse_finite_float(float("nan")) is None
    assert _parse_finite_float(True) is None

    # _score_ref strips NaN/Infinity instead of leaking non-JSON floats.
    assert _score_ref({"value": float("nan")})["value"] is None
    assert _score_ref({"value": float("inf")})["value"] is None
    assert _score_ref({"value": 0.75})["value"] == 0.75


# ---------------------------------------------------------------------------
# Deploy DJ-106: Inbound Static-Secret Hardening & Outbound Timestamp Signature
# ---------------------------------------------------------------------------


def test_wave2_dj106_static_secret_default_off_and_outbound_signed_timestamp():
    import importlib
    import os
    from agentcc.services import webhook_delivery
    from agentcc.views import webhook as webhook_view

    # Default (when env var unset) must be False.
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("AGENTCC_WEBHOOK_STATIC_SECRET_ALLOWED", None)
        importlib.reload(webhook_view)
        assert webhook_view.STATIC_SECRET_ALLOWED is False

    # Outbound signed_request emits X-Agentcc-Timestamp + X-Agentcc-Signature-V2 + legacy sig.
    fake_material = SimpleNamespace(secret="super-secret-key", headers={})
    with patch.object(
        webhook_delivery, "load_delivery_material", return_value=fake_material
    ):
        body, headers = webhook_delivery.signed_request({"event": "test"}, object())
    assert "X-Agentcc-Signature" in headers
    assert "X-Agentcc-Timestamp" in headers
    assert headers["X-Agentcc-Timestamp"].isdigit()
    assert headers["X-Agentcc-Signature-V2"].startswith("sha256=")
    assert json.loads(body) == {"event": "test"}


def test_wave2_p1_3_weighted_avg_denominator_and_no_double_division_and_none_usage():
    from model_hub.views.experiments import (
        ExperimentDatasetComparisonV2View,
        ExperimentDatasetComparisonView,
    )

    # V1 & V2 weighted average: two evals scoring 1.0 with weights 0.8 and 0.2 -> 1.0 (NOT 0.5!).
    v1 = ExperimentDatasetComparisonView()
    v1.weights = {"eval_a": 0.8, "eval_b": 0.2}
    ds = SimpleNamespace(
        id=uuid4(),
        name="exp1",
        columns=SimpleNamespace(all=lambda: ["c1", "c2"]),
    )
    fake_metrics = [
        {
            "column_id": "1",
            "column_name": "eval_a-exp1",
            "avg_completion_tokens": 100,
            "avg_total_tokens": 200,
            "avg_response_time": 1.0,
            "avg_score": {"average": 1.0},
        },
        {
            "column_id": "2",
            "column_name": "eval_b-exp1",
            "avg_completion_tokens": 100,
            "avg_total_tokens": 200,
            "avg_response_time": 1.0,
            "avg_score": {"average": 1.0},
        },
    ]
    with patch.object(v1, "_calculate_column_metrics", side_effect=fake_metrics):
        res = v1._calculate_dataset_metrics(ds)
    assert res["avg_score"] == pytest.approx(1.0)

    # Explicit None in usage JSON must coalesce to 0 instead of dropping cell with TypeError.
    v2 = ExperimentDatasetComparisonV2View()
    cell_with_null_usage = SimpleNamespace(
        value_infos=json.dumps(
            {
                "metadata": {
                    "usage": {
                        "completion_tokens": None,
                        "total_tokens": 50,
                    },
                    "response_time": None,
                }
            }
        )
    )
    fake_col = SimpleNamespace(
        id=uuid4(),
        name="out",
        cell_set=SimpleNamespace(filter=lambda **kw: [cell_with_null_usage]),
    )
    with patch("model_hub.views.experiments.calculate_column_average", return_value=None):
        col_m = v2._calculate_column_metrics(fake_col)
    assert col_m["avg_total_tokens"] == 50.0
    assert col_m["avg_completion_tokens"] == 0.0
    assert col_m["avg_response_time"] == 0.0


def test_wave2_p1_6_get_compare_dataset_row_returns_202_nonblocking(tmp_path):
    from model_hub.views.develop_dataset import GetCompareDatasetRow

    meta_file = tmp_path / "meta.json"
    meta_file.write_text(json.dumps({"status": "processing", "file_row_ids": {}}))

    view = GetCompareDatasetRow()
    req = SimpleNamespace(
        query_params={},
        user=SimpleNamespace(is_authenticated=False),
    )
    with (
        patch(
            "model_hub.views.develop_dataset.get_compare_metadata_path",
            return_value=str(meta_file),
        ),
        patch("model_hub.views.develop_dataset.require_comparison_metadata"),
    ):
        resp = view.get(req, compare_id="cmp-1", row_id="row-1")
    assert resp.status_code == 202
    assert resp.headers.get("Retry-After") == "2"
    assert resp.data["result"]["status"] == "processing"


def test_wave2_dj106_retry_refuses_active_lease_and_inactive_webhook():
    from agentcc.models.webhook import AgentccWebhookEvent
    from agentcc.views.webhook_outbound import AgentccWebhookEventViewSet

    view = AgentccWebhookEventViewSet()
    inactive_event = SimpleNamespace(
        id=uuid4(),
        status=AgentccWebhookEvent.FAILED,
        webhook=SimpleNamespace(is_active=False, deleted=False),
    )
    with (
        patch.object(view, "get_object", return_value=inactive_event),
        patch("agentcc.views.webhook_outbound.transaction.atomic") as mock_atomic,
    ):
        mock_atomic.return_value.__enter__.return_value = None
        mock_atomic.return_value.__exit__.return_value = False
        resp = view.retry(SimpleNamespace(), pk=str(inactive_event.id))
    assert resp.status_code == 400

    active_leased_event = SimpleNamespace(
        id=uuid4(),
        status=AgentccWebhookEvent.PENDING,
        webhook=SimpleNamespace(is_active=True, deleted=False),
    )
    mock_qs = MagicMock()
    mock_qs.filter.return_value = mock_qs
    mock_qs.update.return_value = 0  # conditional update rejected active lease!
    with (
        patch.object(view, "get_object", return_value=active_leased_event),
        patch("agentcc.views.webhook_outbound.transaction.atomic") as mock_atomic,
        patch(
            "agentcc.views.webhook_outbound.AgentccWebhookEvent.no_workspace_objects.filter",
            return_value=mock_qs,
        ),
    ):
        mock_atomic.return_value.__enter__.return_value = None
        mock_atomic.return_value.__exit__.return_value = False
        resp2 = view.retry(SimpleNamespace(), pk=str(active_leased_event.id))
    assert resp2.status_code == 409

