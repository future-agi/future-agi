import uuid
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from simulate.services.run_results_v3 import _persona_details
from tracer.services.simulation_investigation import (
    _CALLER_TEXT_LIMIT,
    FINISHED_RUN_STATUSES,
    ProjectSourceChoices,
    _persona,
    _situation,
    simulation_evidence_page,
)


class _FakeCallsQueryset:
    def __init__(self, rows):
        self._rows = list(rows)

    def select_related(self, *args, **kwargs):
        return self

    def prefetch_related(self, *args, **kwargs):
        return self

    def order_by(self, *args, **kwargs):
        return self

    def count(self):
        return len(self._rows)

    def __getitem__(self, item):
        return self._rows[item]


class ClassicCallerContextTests(SimpleTestCase):
    """Classic runs resolve caller situation and persona from shared row-level columns."""

    def test_classic_situation_and_persona_fallback_from_shared_resolver(self):
        classic = {
            "scenario_details": "Caller wants to cancel an annual renewal.",
            "persona_details": {
                "name": "Maya",
                "voice": "warm female",
                "age": "34",
                "traits": ["direct"],
            },
        }
        self.assertEqual(
            _situation(None, classic),
            "Caller wants to cancel an annual renewal.",
        )
        self.assertEqual(_persona(None, classic), classic["persona_details"])

    def test_name_only_persona_normalized_to_object(self):
        from_helper = _persona_details("Frustrated buyer")
        self.assertEqual(
            _persona(None, {"persona_details": from_helper}),
            {
                "name": "Frustrated buyer",
                "voice": None,
                "age": None,
                "traits": [],
            },
        )
        self.assertEqual(
            _persona(None, {"persona_details": "Frustrated buyer"}),
            {"name": "Frustrated buyer"},
        )

    def test_authored_string_persona_is_not_normalized_to_object(self):
        authored_scenario = SimpleNamespace(persona="Unexpected authored string")
        self.assertIsNone(_persona(authored_scenario))
        self.assertIsNone(
            _persona(
                authored_scenario,
                {"persona_details": {"name": "Classic fallback"}},
            )
        )

    def test_classic_missing_row_data_returns_none_for_both(self):
        classic = {"scenario_details": None, "persona_details": None}
        self.assertIsNone(_situation(None, classic))
        self.assertIsNone(_persona(None, classic))

    def test_oversized_classic_situation_and_persona_respect_text_limit(self):
        long_text = "x" * (_CALLER_TEXT_LIMIT + 500)
        classic = {
            "scenario_details": long_text,
            "persona_details": {"name": "Maya", "notes": long_text},
        }
        capped_situation = _situation(None, classic)
        capped_persona = _persona(None, classic)
        self.assertIsNotNone(capped_situation)
        self.assertLess(len(capped_situation), len(long_text))
        self.assertIsInstance(capped_persona, dict)
        self.assertEqual(set(capped_persona.keys()), {"name", "notes"})
        self.assertLess(len(capped_persona["notes"]), len(long_text))

    def test_simulation_evidence_page_resolves_classic_caller_from_row_cells(self):
        execution = SimpleNamespace(
            id="exec-1",
            run_test_id="run-test-1",
            status=next(iter(FINISHED_RUN_STATUSES)),
            run_test=SimpleNamespace(organization_id="org-1", workspace_id="ws-1"),
            agent_version=None,
        )
        project = SimpleNamespace(
            organization_id="org-1",
            workspace_id="ws-1",
            source=ProjectSourceChoices.SIMULATOR.value,
            metadata={"simulation_test_execution_id": "exec-1"},
        )
        job = SimpleNamespace(
            generation=1,
            organization_id="org-1",
            workspace_id="ws-1",
            project=project,
            test_execution=execution,
            call_execution_id="call-1",
        )
        attempt = SimpleNamespace(id="attempt-1", generation=1, job=job)
        classic_call = SimpleNamespace(
            id="call-1",
            row_id="row-42",
            status="COMPLETED",
            simulation_call_type="chat",
            scenario=SimpleNamespace(name="Classic Billing Scenario", metadata={}),
            call_summary="Summary",
            error_message=None,
            ended_reason="completed",
            agent_version=None,
            call_metadata={},
            metadata={},
            transcripts=SimpleNamespace(all=lambda: []),
        )

        attempt_qs = MagicMock()
        attempt_qs.select_related.return_value.filter.return_value.first.return_value = attempt
        fake_attempt_model = SimpleNamespace(no_workspace_objects=attempt_qs)
        fake_call_model = SimpleNamespace(
            no_workspace_objects=SimpleNamespace(
                filter=MagicMock(return_value=_FakeCallsQueryset([classic_call]))
            )
        )
        fake_transcript_model = SimpleNamespace(
            no_workspace_objects=SimpleNamespace(
                order_by=MagicMock(return_value=MagicMock())
            )
        )
        fake_eval_config_model = SimpleNamespace(
            objects=SimpleNamespace(
                filter=MagicMock(
                    return_value=SimpleNamespace(
                        select_related=MagicMock(return_value=[])
                    )
                )
            )
        )

        empty_exec_qs = MagicMock()
        empty_exec_qs.order_by.return_value.select_related.return_value = []
        fake_harness_exec_model = SimpleNamespace(
            all_objects=SimpleNamespace(filter=MagicMock(return_value=empty_exec_qs))
        )
        empty_scen_qs = MagicMock()
        empty_scen_qs.order_by.return_value = []
        fake_harness_scen_model = SimpleNamespace(
            all_objects=SimpleNamespace(filter=MagicMock(return_value=empty_scen_qs))
        )

        cell_qs = MagicMock()
        cell_qs.order_by.return_value.values_list.return_value = [
            ("row-42", "situation", "Caller asks to pause an annual subscription."),
            ("row-42", "persona", "Impatient subscriber"),
        ]
        fake_cell_model = SimpleNamespace(
            all_objects=SimpleNamespace(filter=MagicMock(return_value=cell_qs))
        )

        patches = [
            patch(
                "tracer.services.simulation_investigation.TraceInvestigationAttempt",
                fake_attempt_model,
            ),
            patch(
                "tracer.services.trace_investigation._token_digest",
                return_value="digest",
            ),
            patch(
                "tracer.services.simulation_investigation.CallExecution",
                fake_call_model,
            ),
            patch(
                "tracer.services.simulation_investigation.CallTranscript",
                fake_transcript_model,
            ),
            patch(
                "tracer.services.simulation_investigation.Prefetch",
                side_effect=lambda *args, **kwargs: (args, kwargs),
            ),
            patch(
                "tracer.services.simulation_investigation.SimulateEvalConfig",
                fake_eval_config_model,
            ),
            patch(
                "tracer.services.simulation_investigation.authored_scenarios_for_calls",
                return_value={},
            ),
            patch(
                "tracer.services.simulation_investigation.build_evaluation_catalog",
                return_value=([], []),
            ),
            patch(
                "tracer.services.simulation_investigation.eval_rows",
                return_value=[],
            ),
            patch(
                "tracer.services.simulation_investigation._tool_calls",
                return_value=None,
            ),
            patch(
                "simulate.services.run_results_v3.HostedHarnessExecution",
                fake_harness_exec_model,
            ),
            patch(
                "simulate.services.run_results_v3.HostedHarnessScenario",
                fake_harness_scen_model,
            ),
            patch(
                "simulate.services.run_results_v3.pinned_scenarios",
                return_value={"call-1": None},
            ),
            patch(
                "simulate.services.run_results_v3.Cell",
                fake_cell_model,
            ),
        ]

        with ExitStack() as stack:
            for ctx in patches:
                stack.enter_context(ctx)
            payload = simulation_evidence_page(
                attempt_id=uuid.uuid4(),
                lease_token="lease-token",
                cursor=0,
            )

        self.assertEqual(len(payload["calls"]), 1)
        call_payload = payload["calls"][0]
        self.assertEqual(
            call_payload["situation"],
            "Caller asks to pause an annual subscription.",
        )
        self.assertEqual(
            call_payload["persona"],
            {
                "name": "Impatient subscriber",
                "voice": None,
                "age": None,
                "traits": [],
            },
        )
