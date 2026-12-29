"""Regression unit tests for individual hosted-harness scenario names across surfaces."""

from __future__ import annotations

import csv
import io
import uuid
from contextlib import ExitStack
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import override_settings
from rest_framework.test import APIRequestFactory

from simulate.models import CallExecution, Scenarios
from simulate.services.harness_environment import _scenarios
from simulate.services.run_results_v3 import (
    _shared_columns,
    build_call_rows,
    row_level_columns,
)
from simulate.services.run_results_v3_page import COMPARE_FACTS_SHAPE
from simulate.views.run_results_v3 import _csv_rows, build_call_execution_detail
from simulate.views.run_test import CSVExportView, _export_scenario_names


def _shared_dataset_scenario(name: str = "Starter Environment") -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        name=name,
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        dataset_id=uuid.uuid4(),
        metadata={"origin": "alk_grouped_scenarios"},
        prompt=None,
        use_case=None,
    )


def _script_scenario(name: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        name=name,
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
        dataset_id=None,
        metadata={},
        prompt=None,
        use_case=None,
    )


def _fake_call(
    *,
    scenario: SimpleNamespace,
    call_metadata: dict | None = None,
    row_id: uuid.UUID | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        row_id=row_id,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        status=CallExecution.CallStatus.COMPLETED,
        call_metadata=call_metadata if call_metadata is not None else {},
        scenario=scenario,
        scenario_id=scenario.id,
        eval_outputs={},
        overall_score=None,
        conversation_metrics_data={},
        avg_agent_latency_ms=None,
        avg_stop_time_after_interruption_ms=None,
        ai_interruption_count=None,
        created_at=datetime(2026, 12, 20, 12, 0, tzinfo=UTC),
        started_at=datetime(2026, 12, 20, 12, 0, tzinfo=UTC),
        ended_at=datetime(2026, 12, 20, 12, 1, tzinfo=UTC),
        completed_at=datetime(2026, 12, 20, 12, 1, tzinfo=UTC),
        duration_seconds=60.0,
        customer_cost_cents=None,
        stt_cost_cents=None,
        llm_cost_cents=None,
        tts_cost_cents=None,
        storage_cost_cents=None,
        ended_reason="completed",
        error_message=None,
        provider_call_data={},
        test_execution=SimpleNamespace(
            run_test_id=uuid.uuid4(),
            status="completed",
            agent_definition=None,
        ),
    )


def _harness_scenario(
    *,
    key: str,
    name: str,
    dataset_row_id: uuid.UUID | None = None,
    suite_doc: dict | None = None,
) -> SimpleNamespace:
    obj = SimpleNamespace(
        id=uuid.uuid4(),
        scenario_key=key,
        name=name,
        dataset_row_id=dataset_row_id,
        background_noise="",
        instruction="",
        tests="",
        persona=None,
        sub_goals=[],
        branch=None,
    )
    if suite_doc is not None:
        obj._suite_doc = suite_doc
    return obj


# --- Environment Detail (_scenarios) ---


def test_environment_detail_scenarios_prefer_individual_names_over_shared_dataset():
    shared = _shared_dataset_scenario("Starter Environment")
    reg_doc = SimpleNamespace(
        id=uuid.uuid4(),
        scenario_id=shared.id,
        scenario_key="check-order-status",
        name="Check Order Status",
        scenario=shared,
        dataset_row_id=uuid.uuid4(),
        call_execution_id=None,
    )
    reg_machine = SimpleNamespace(
        id=uuid.uuid4(),
        scenario_id=shared.id,
        scenario_key="evidence-5c9e632b011d",
        name="evidence-5c9e632b011d",
        scenario=shared,
        dataset_row_id=uuid.uuid4(),
        call_execution_id=None,
    )
    reg_key_only = SimpleNamespace(
        id=uuid.uuid4(),
        scenario_id=shared.id,
        scenario_key="cancel-within-window",
        name="",
        scenario=shared,
        dataset_row_id=uuid.uuid4(),
        call_execution_id=None,
    )
    reg_from_index = SimpleNamespace(
        id=uuid.uuid4(),
        scenario_id=shared.id,
        scenario_key="refund-damaged-item",
        name="Refund Damaged Item",
        scenario=shared,
        dataset_row_id=uuid.uuid4(),
        call_execution_id=None,
    )
    docs = [
        {
            "scenario_key": "check-order-status",
            "name": "Check Order Status (Draft)",
            "instruction": "Ask about order status.",
        },
        {
            "scenario_key": "evidence-5c9e632b011d",
            "name": "evidence-5c9e632b011d",
            "title": "Deliver billing receipt",
        },
        {
            "scenario_key": "cancel-within-window",
        },
    ]

    projected = _scenarios(
        [reg_doc, reg_machine, reg_key_only, reg_from_index],
        docs,
        {},
        {},
        {},
        targets=None,
        actor_cast=[],
    )
    by_key = {row["scenario_key"]: row["name"] for row in projected}

    assert by_key == {
        "check-order-status": "Check Order Status (Draft)",
        "evidence-5c9e632b011d": "Deliver billing receipt",
        "cancel-within-window": "cancel-within-window",
        "refund-damaged-item": "Refund Damaged Item",
    }
    assert "Starter Environment" not in by_key.values()


def test_environment_detail_scenarios_preserve_custom_script_name_and_handle_machine_doc():
    custom_script = _script_scenario("Edited Custom Script Title")
    shared = _shared_dataset_scenario("Starter Environment")
    reg_script = SimpleNamespace(
        id=uuid.uuid4(),
        scenario_id=custom_script.id,
        scenario_key="refund-case",
        name="Original Refund Case",
        scenario=custom_script,
        dataset_row_id=None,
        call_execution_id=None,
    )
    reg_machine_doc = SimpleNamespace(
        id=uuid.uuid4(),
        scenario_id=shared.id,
        scenario_key="case-1",
        name="Human Indexed Name",
        scenario=shared,
        dataset_row_id=uuid.uuid4(),
        call_execution_id=None,
    )
    reg_unprovisioned = SimpleNamespace(
        id=uuid.uuid4(),
        scenario_id=None,
        scenario_key="unprovisioned-case",
        name="",
        scenario=None,
        dataset_row_id=None,
        call_execution_id=None,
    )
    docs = [
        {"scenario_key": "refund-case", "name": "Original Refund Case"},
        {"scenario_key": "case-1", "name": "case-1"},
        {"scenario_key": "unprovisioned-case", "name": "Unprovisioned Scenario"},
    ]

    projected = _scenarios(
        [reg_script, reg_machine_doc, reg_unprovisioned],
        docs,
        {},
        {},
        {},
        targets=None,
        actor_cast=[],
    )
    by_key = {row["scenario_key"]: row["name"] for row in projected}

    assert by_key == {
        "refund-case": "Edited Custom Script Title",
        "case-1": "Human Indexed Name",
        "unprovisioned-case": "Unprovisioned Scenario",
    }


# --- Run Detail Calls, Compare Runs & CSV Export with Live View flag OFF ---


@override_settings(
    SIMULATE_LIVE_VIEW_ENABLED=False,
    SIMULATE_LIVE_VIEW_ORG_IDS=frozenset(),
)
def test_build_call_rows_resolves_individual_scenario_names_with_live_view_off():
    shared = _shared_dataset_scenario("Starter Environment")
    custom_script = _script_scenario("Edited Script Scenario")
    classic_dataset = _shared_dataset_scenario("Classic Voice Billing Refund")

    call_a = _fake_call(
        scenario=shared,
        call_metadata={"harness_scenario_key": "check-order"},
    )
    call_b = _fake_call(
        scenario=shared,
        call_metadata={
            "harness_scenario_key": "evidence-5c9e632b011d",
            "use_case": "Billing Receipts",
        },
    )
    call_script = _fake_call(
        scenario=custom_script,
        call_metadata={"harness_scenario_key": "edited-script"},
    )
    call_classic = _fake_call(scenario=classic_dataset, call_metadata={})

    harness_map = {
        str(call_a.id): _harness_scenario(
            key="check-order",
            name="Check Order Status",
            dataset_row_id=uuid.uuid4(),
        ),
        str(call_b.id): _harness_scenario(
            key="evidence-5c9e632b011d",
            name="evidence-5c9e632b011d",
            dataset_row_id=uuid.uuid4(),
            suite_doc={"title": "Deliver Billing Receipt"},
        ),
        str(call_script.id): _harness_scenario(
            key="edited-script",
            name="Original Script Name",
        ),
    }

    execution = SimpleNamespace(run_test_id=uuid.uuid4(), status="completed")
    with (
        patch("simulate.services.run_results_v3._authored_branches", return_value={}),
        patch(
            "simulate.services.run_results_v3.call_agent_provider",
            return_value="http",
        ),
        patch(
            "simulate.services.run_results_v3.derive_call_scoring",
            return_value=SimpleNamespace(
                status="scored",
                csat_status="scored",
                csat_reason=None,
                evals={},
                missing=(),
            ),
        ),
    ):
        rows, _ = build_call_rows(
            execution,
            calls=[call_a, call_b, call_script, call_classic],
            columns=[],
            live_eval_ids=set(),
            live_evals={},
            runnable_ids=set(),
            scenario_sources=(harness_map, {}),
        )

    by_id = {row["id"]: row for row in rows}
    # Hosted shared-dataset calls resolve individual scenario names and goal fallback.
    assert by_id[str(call_a.id)]["scenario"] == "Check Order Status"
    assert by_id[str(call_a.id)]["goal"] == "Check Order Status"
    assert by_id[str(call_b.id)]["scenario"] == "Deliver Billing Receipt"
    assert by_id[str(call_b.id)]["goal"] == "Billing Receipts"
    # Custom SCRIPT scenarios keep their custom platform name.
    assert by_id[str(call_script.id)]["scenario"] == "Edited Script Scenario"
    # Non-hosted dataset scenarios preserve their own dataset scenario name.
    assert by_id[str(call_classic.id)]["scenario"] == "Classic Voice Billing Refund"


@override_settings(
    SIMULATE_LIVE_VIEW_ENABLED=False,
    SIMULATE_LIVE_VIEW_ORG_IDS=frozenset(),
)
def test_compare_runs_row_level_columns_resolve_individual_names_with_live_view_off():
    shared = _shared_dataset_scenario("Starter Environment")
    call_one = _fake_call(
        scenario=shared, call_metadata={"harness_scenario_key": "s-one"}
    )
    call_two = _fake_call(
        scenario=shared, call_metadata={"harness_scenario_key": "s-two"}
    )
    harness_map = {
        str(call_one.id): _harness_scenario(
            key="s-one", name="Track Shipment", dataset_row_id=uuid.uuid4()
        ),
        str(call_two.id): _harness_scenario(
            key="s-two", name="Update Shipping Address", dataset_row_id=uuid.uuid4()
        ),
    }

    cols_one = row_level_columns(call_one, harness_map, {})
    cols_two = row_level_columns(call_two, harness_map, {})

    assert cols_one["scenario"] == "Track Shipment"
    assert cols_one["goal"] == "Track Shipment"
    assert cols_two["scenario"] == "Update Shipping Address"
    assert cols_two["goal"] == "Update Shipping Address"
    assert COMPARE_FACTS_SHAPE == "compare-facts:v9"


@override_settings(
    SIMULATE_LIVE_VIEW_ENABLED=False,
    SIMULATE_LIVE_VIEW_ORG_IDS=frozenset(),
)
def test_call_detail_returns_resolved_scenario_name_and_respects_redaction():
    shared = _shared_dataset_scenario("Starter Environment")
    call = _fake_call(
        scenario=shared,
        call_metadata={"harness_scenario_key": "check-order"},
    )
    harness_map = {
        str(call.id): _harness_scenario(
            key="check-order",
            name="Check Order Status",
            dataset_row_id=uuid.uuid4(),
        )
    }

    def _run_detail(serializer_scenario):
        eval_qs = MagicMock()
        eval_qs.select_related.return_value = []
        patches = [
            patch(
                "simulate.services.run_results_v3.build_evaluation_catalog",
                return_value=([], set()),
            ),
            patch(
                "simulate.services.run_results_v3.runnable_eval_config_ids",
                return_value=set(),
            ),
            patch(
                "simulate.services.run_results_v3.SimulateEvalConfig.objects.filter",
                return_value=eval_qs,
            ),
            patch(
                "simulate.services.run_results_v3.call_scenario_sources",
                return_value=(harness_map, {}),
            ),
            patch(
                "simulate.services.run_results_v3._authored_branches",
                return_value={},
            ),
            patch(
                "simulate.services.run_results_v3.call_agent_provider",
                return_value="http",
            ),
            patch(
                "simulate.services.run_results_v3.derive_call_scoring",
                return_value=SimpleNamespace(
                    status="scored",
                    csat_status="scored",
                    csat_reason=None,
                    evals={},
                    missing=(),
                ),
            ),
            patch(
                "simulate.views.run_results_v3.build_eval_configs_map",
                return_value={},
            ),
            patch(
                "simulate.views.run_results_v3.CallExecutionDetailSerializer",
                return_value=SimpleNamespace(
                    data={
                        "id": str(call.id),
                        "scenario": serializer_scenario,
                        "transcript": [],
                        "eval_metrics": {},
                    }
                ),
            ),
            patch("simulate.views.run_results_v3.call_actors", return_value=[]),
            patch("simulate.views.run_results_v3.function_calls", return_value=[]),
            patch(
                "simulate.views.run_results_v3.tagged_function_calls",
                return_value=[],
            ),
            patch("simulate.views.run_results_v3.transcript_turns", return_value=[]),
            patch(
                "simulate.views.run_results_v3.receipt_sub_goal_names",
                return_value=set(),
            ),
            patch("simulate.views.run_results_v3.tool_call_count", return_value=0),
            patch("simulate.views.run_results_v3.participants", return_value=[]),
            patch("simulate.views.run_results_v3.has_customer", return_value=True),
            patch("simulate.views.run_results_v3.trial_state", return_value=None),
            patch("simulate.views.run_results_v3.earlier_attempts", return_value=[]),
            patch("simulate.views.run_results_v3.actors_enabled", return_value=False),
            patch(
                "simulate.views.run_results_v3.comparability",
                return_value={"comparable": True, "not_comparable_reason": None},
            ),
            patch(
                "simulate.views.run_results_v3.build_visual_evidence",
                return_value=None,
            ),
            patch(
                "simulate.views.run_results_v3._call_detail_recordings_kept",
                return_value=True,
            ),
        ]
        with ExitStack() as stack:
            for ctx in patches:
                stack.enter_context(ctx)
            return build_call_execution_detail(call)

    owned_detail = _run_detail("Starter Environment")
    assert owned_detail["scenario"] == "Check Order Status"
    assert owned_detail["goal"] == "Check Order Status"

    redacted_detail = _run_detail(None)
    assert redacted_detail["scenario"] is None


@override_settings(
    SIMULATE_LIVE_VIEW_ENABLED=False,
    SIMULATE_LIVE_VIEW_ORG_IDS=frozenset(),
)
def test_v3_csv_export_uses_resolved_scenario_name_and_goal_when_key_absent():
    shared = _shared_dataset_scenario("Starter Environment")
    call_without_key = _fake_call(scenario=shared, call_metadata={})
    harness_map = {
        str(call_without_key.id): _harness_scenario(
            key="check-order",
            name="Check Order Status",
            dataset_row_id=uuid.uuid4(),
        )
    }
    execution = SimpleNamespace(run_test_id=uuid.uuid4(), status="completed")

    with (
        patch("simulate.services.run_results_v3._authored_branches", return_value={}),
        patch(
            "simulate.services.run_results_v3.call_agent_provider",
            return_value="http",
        ),
        patch(
            "simulate.services.run_results_v3.derive_call_scoring",
            return_value=SimpleNamespace(
                status="scored",
                csat_status="scored",
                csat_reason=None,
                evals={},
                missing=(),
            ),
        ),
    ):
        rows, _ = build_call_rows(
            execution,
            calls=[call_without_key],
            columns=[],
            live_eval_ids=set(),
            live_evals={},
            runnable_ids=set(),
            scenario_sources=(harness_map, {}),
        )

    exported = list(csv.DictReader(io.StringIO("".join(_csv_rows(rows, [])))))
    assert len(exported) == 1
    assert exported[0]["scenario"] == "Check Order Status"
    assert exported[0]["goal"] == "Check Order Status"


@override_settings(
    SIMULATE_LIVE_VIEW_ENABLED=False,
    SIMULATE_LIVE_VIEW_ORG_IDS=frozenset(),
)
def test_legacy_csv_export_resolves_individual_scenario_names():
    shared_scenario = Scenarios(
        id=uuid.uuid4(),
        name="Starter Environment",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        dataset_id=uuid.uuid4(),
        metadata={"origin": "alk_grouped_scenarios"},
    )
    call_exec = CallExecution(
        id=uuid.uuid4(),
        scenario=shared_scenario,
        status=CallExecution.CallStatus.COMPLETED,
        call_type="outbound",
        duration_seconds=12,
        response_time_ms=400,
        overall_score=0.9,
        call_metadata={"harness_scenario_key": "check-order"},
        eval_outputs={},
        tool_outputs={},
        created_at=datetime(2026, 12, 20, 12, 0, tzinfo=UTC),
    )
    harness_map = {
        str(call_exec.id): _harness_scenario(
            key="check-order",
            name="Check Order Status",
            dataset_row_id=uuid.uuid4(),
        )
    }

    with patch(
        "simulate.services.run_results_v3.call_scenario_sources",
        return_value=(harness_map, {}),
    ):
        resolved = _export_scenario_names([call_exec])
    assert resolved == {str(call_exec.id): "Check Order Status"}

    # Full CSVExportView response uses the resolved individual scenario name.
    qs = MagicMock()
    qs.select_related.return_value = qs
    qs.order_by.return_value = [call_exec]
    eval_cfg_qs = MagicMock()
    eval_cfg_qs.values_list.return_value = []

    factory = APIRequestFactory()
    request = factory.get("/simulate/export/run-1/?type=runtest")
    request.query_params = request.GET
    request.organization = SimpleNamespace(id="org-1")
    request.user = SimpleNamespace(
        is_authenticated=True, organization=request.organization
    )

    with (
        patch(
            "simulate.views.run_test.get_object_or_404",
            return_value=SimpleNamespace(id="run-1"),
        ),
        patch("simulate.views.run_test._readable_run_tests", return_value=MagicMock()),
        patch("simulate.views.run_test.CallExecution.objects.filter", return_value=qs),
        patch("simulate.views.run_test.user_executions", return_value=MagicMock()),
        patch("simulate.views.run_test._run_keeps_recordings", return_value=True),
        patch(
            "simulate.views.run_test.SimulateEvalConfig.objects.filter",
            return_value=eval_cfg_qs,
        ),
        patch(
            "simulate.services.run_results_v3.call_scenario_sources",
            return_value=(harness_map, {}),
        ),
    ):
        response = CSVExportView().get(request, item_id="run-1")

    assert response.status_code == 200
    rows = list(csv.DictReader(io.StringIO(response.content.decode("utf-8"))))
    assert len(rows) == 1
    assert rows[0]["Scenario"] == "Check Order Status"


def test_shared_columns_handles_missing_optional_scenario_attributes():
    """Lightweight test doubles without scenario_type/dataset_id stay safe."""
    call = SimpleNamespace(
        id=uuid.uuid4(),
        scenario=SimpleNamespace(name="Car caller", metadata={}),
    )
    sources = SimpleNamespace(
        metadata={"harness_scenario_key": "s1"},
        row_data={},
        row_dimensions={},
        scenario_dimensions={},
        scenario_metadata={},
        harness_scenario=SimpleNamespace(name="Car caller", dataset_row_id=None),
    )

    result = _shared_columns(call, sources)
    assert result["scenario"] == "Car caller"
