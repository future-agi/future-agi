"""Regression tests for HTTP chat endpoint connections and ALK template row attribution."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.serializers.harness_job import (
    HarnessAgentSerializer,
    HarnessJobCreateSerializer,
    missing_provider_credentials,
)
from simulate.services.agent_versions import connected_payload
from simulate.services.alk_simulate_ingestion import (
    ALKSimulateIngestionError,
    _reconcile_template_row_attribution,
)
from simulate.services.harness_releases import (
    check_agent_connection,
    connected_agent_connection,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_runner import _build_target, _chat_target_credentials
from simulate.utils.template_rows import (
    DETACHED_COLUMNS_REASON,
    detached_columns_reason,
    is_detached_from_template_row,
    kept_template_row_data,
)


class TestHttpChatEndpointConnections:
    def test_harness_agent_serializer_accepts_http_and_chat_endpoint(self):
        for connector in ("http", "chat_endpoint"):
            ser = HarnessAgentSerializer(
                data={
                    "connector": connector,
                    "mode": "connect_only",
                    "config": {"url": "https://agent.acme.test/v1/chat/completions"},
                }
            )
            assert ser.is_valid(), ser.errors
            for mode in ("connect_only", None):
                job_ser = HarnessJobCreateSerializer(
                    data={
                        "agent": {
                            "connector": connector,
                            **({"mode": mode} if mode is not None else {}),
                            "config": {
                                "url": "https://agent.acme.test/v1/chat/completions"
                            },
                        },
                        "artifacts": {"level": "full"},
                        "scenario_count": 1,
                        "metadata": {"name": "HTTP Chat · Retail"},
                    },
                    context={"composition": True},
                )
                assert job_ser.is_valid(), job_ser.errors
            assert (
                missing_provider_credentials(
                    {
                        "connector": connector,
                        "config": {
                            "url": "https://agent.acme.test/v1/chat/completions"
                        },
                    }
                )
                == []
            )

    def test_connected_payload_builds_http_chat_config(self):
        payload = connected_payload(
            "http",
            target="https://agent.acme.test/v1/chat/completions",
            inbound=True,
            speaks_first=None,
            prompt="Be helpful.",
        )
        assert payload["connector"] == "http"
        assert payload["config"]["url"] == "https://agent.acme.test/v1/chat/completions"
        assert payload["config"]["target_system_prompt"] == "Be helpful."
        assert "call_direction" not in payload

    def test_connected_agent_connection_accepts_others_text_endpoint(self):
        org = SimpleNamespace(id="org-1")
        definition = SimpleNamespace(
            provider="others",
            agent_type="text",
            websocket_url="https://agent.acme.test/v1/chat/completions",
            model="gpt-4o-mini",
            description="Helpful banking assistant",
            assistant_id="",
        )
        version = SimpleNamespace(id="ver-1", agent_definition=definition)
        with (
            patch(
                "simulate.services.harness_agent_versions._version_values",
                return_value={"ALK_RUNNER_TARGET_API_KEY": "sk-test-token"},
            ),
            patch(
                "simulate.services.harness_agent_versions._own_provider_row",
                return_value=None,
            ),
            patch(
                "simulate.services.harness_releases.HarnessAgentVersionRuntime"
            ) as runtimes,
        ):
            runtimes.no_workspace_objects.filter.return_value.only.return_value.first.return_value = None
            agent, secrets = connected_agent_connection(org, version)

        assert agent["connector"] == "http"
        assert agent["mode"] == "connect_only"
        assert agent["config"]["url"] == "https://agent.acme.test/v1/chat/completions"
        assert agent["config"]["model"] == "gpt-4o-mini"
        assert secrets == {"API_KEY": "sk-test-token"}

        # check_agent_connection accepts matching URL and refuses mismatched URL.
        check_agent_connection(version, agent)
        with pytest.raises(HostedHarnessError) as bad:
            check_agent_connection(
                version,
                {
                    "connector": "http",
                    "config": {"url": "https://other.acme.test/chat"},
                },
            )
        assert bad.value.code == "agent_connection_mismatch"

    def test_chat_target_credentials_and_build_target_support_http_endpoint_only_for_others_text(
        self,
    ):
        cred = SimpleNamespace(id="cred-1", provider="others", api_key="sk-chat-123")
        chat_def = SimpleNamespace(
            provider="others",
            agent_type="text",
            websocket_url="https://agent.acme.test/v1/chat/completions",
            latest_version=SimpleNamespace(credentials=cred),
            credentials_legacy=None,
        )
        target = _build_target(chat_def, run_id="run-1")
        assert target["adapter"] == "http"
        assert target["config"]["url"] == "https://agent.acme.test/v1/chat/completions"
        assert target["secret_refs"]["api_key"]["credential_id"] == "cred-1"

        # Voice provider row must never be returned as an http chat target.
        voice_def = SimpleNamespace(
            provider="livekit",
            agent_type="text",
            websocket_url="https://livekit.acme.test",
            latest_version=SimpleNamespace(
                credentials=SimpleNamespace(
                    id="cred-voice", provider="livekit", api_key="lk-secret"
                )
            ),
            credentials_legacy=None,
        )
        assert _chat_target_credentials(voice_def) is None


class TestAlkTemplateRowAttribution:
    def _make_template_call(self, *, origin="template"):
        return SimpleNamespace(
            test_execution=SimpleNamespace(execution_metadata={}),
            scenario=SimpleNamespace(metadata={"origin": origin}),
            call_metadata={
                "external_runner": "alk",
                "row_data": {
                    "persona": {
                        "name": "Marie Dubois",
                        "gender": "female",
                        "age": "32-40",
                    },
                    "situation": "Dispute charge on CARD118",
                    "ideal_outcome": "Passes when agent verifies Marie and CARD118",
                    "outcome": "Passes when agent verifies Marie and CARD118",
                },
            },
        )

    @pytest.mark.parametrize(
        "call_metadata",
        [{}, {"scenario_name": ""}, {"scenario_name": None}, {"engine": "livekit"}],
    )
    def test_refuses_sdk_result_without_identity_on_template_run_test(
        self, call_metadata
    ):
        call = self._make_template_call(origin="template")
        with pytest.raises(ALKSimulateIngestionError) as exc_info:
            _reconcile_template_row_attribution(
                call,
                {"status": "completed", "call_metadata": call_metadata},
                sdk_caller=True,
            )
        assert "provision" in str(exc_info.value).lower()
        assert "template scenario rows" in str(exc_info.value).lower()

    def test_replaces_unrelated_template_persona_and_ideal_outcome_when_submitted(self):
        call = self._make_template_call(origin="template")
        _reconcile_template_row_attribution(
            call,
            {
                "status": "completed",
                "persona": {"name": "Zoltan Verifier", "gender": "male"},
                "scenario": "Hotel refund has not arrived",
                "ideal_outcome": "Agent confirms hotel refund timeline for Zoltan",
            },
            sdk_caller=True,
        )
        meta = call.call_metadata
        assert meta["persona_attribution"] == "mapped"
        assert meta["persona_name"] == "Zoltan Verifier"
        assert meta["row_data"]["persona"]["name"] == "Zoltan Verifier"
        assert meta["row_data"]["situation"] == "Hotel refund has not arrived"
        assert (
            meta["row_data"]["ideal_outcome"]
            == "Agent confirms hotel refund timeline for Zoltan"
        )
        assert "Marie Dubois" not in str(meta["row_data"])
        assert "CARD118" not in str(meta["row_data"])
        assert meta["template_row_data_replaced"]["persona"]["name"] == "Marie Dubois"

    def test_allow_positional_mapping_clears_wrong_outcome_and_marks_unknown(self):
        call = self._make_template_call(origin="template")
        _reconcile_template_row_attribution(
            call,
            {"status": "completed", "allow_positional_mapping": True},
            sdk_caller=True,
        )
        meta = call.call_metadata
        assert meta["persona_attribution"] == "unknown"
        assert meta["persona_name"] == "Unknown persona"
        assert meta["row_data"] == {"persona": "Unknown persona"}
        assert "ideal_outcome" not in meta["row_data"]

    def test_alk_provisioned_run_test_passes_unchanged(self):
        call = self._make_template_call(origin="alk_sdk_ingestion")
        _reconcile_template_row_attribution(
            call,
            {"status": "completed", "call_metadata": {}},
            sdk_caller=True,
        )
        assert call.call_metadata["row_data"]["persona"]["name"] == "Marie Dubois"


def test_call_read_serializers_expose_persona_attribution():
    from simulate.serializers.test_execution import CallExecutionDetailSerializer
    from simulate.services.run_results_v3 import CALL_ROW_METADATA_KEYS
    from simulate.views.run_results_v3 import RunCallSerializer

    assert "persona_attribution" in CALL_ROW_METADATA_KEYS
    assert "persona_attribution" in RunCallSerializer().fields

    call_mapped = SimpleNamespace(call_metadata={"persona_attribution": "mapped"})
    call_unknown = SimpleNamespace(call_metadata={"persona_attribution": "unknown"})
    call_empty = SimpleNamespace(call_metadata={})
    ser = CallExecutionDetailSerializer()
    assert ser.get_persona_attribution(call_mapped) == "mapped"
    assert ser.get_persona_attribution(call_unknown) == "unknown"
    assert ser.get_persona_attribution(call_empty) is None


@pytest.mark.parametrize(
    ("sdk_caller", "own_name", "attribution"),
    [
        (True, " r37  banking ", "scenario_row"),
        (True, "Hotel refunds", "unknown"),
        (False, "Hotel refunds", None),
    ],
)
def test_chat_sink_lone_scenario_name_is_stored_on_template_run_test(
    sdk_caller, own_name, attribution
):
    """Real chat sink emits call_metadata.scenario_name without persona/outcome: an
    SDK result keeps its row when that is the call's own scenario and is an unknown
    case when it is another; our own runner's always keeps its row."""
    call = SimpleNamespace(
        row_id="row-template-1",
        test_execution=SimpleNamespace(execution_metadata={}),
        scenario=SimpleNamespace(name=own_name, metadata={"origin": "template"}),
        call_metadata={
            "external_runner": "alk",
            "row_id": "row-template-1",
            "row_data": {
                "persona": {"name": "Marie Dubois"},
                "situation": "Dispute charge on CARD118",
                "ideal_outcome": "Passes when agent verifies Marie and CARD118",
                "outcome": "Passes when agent verifies Marie and CARD118",
            },
        },
    )
    template_row = dict(call.call_metadata["row_data"])
    _reconcile_template_row_attribution(
        call,
        {
            "status": "completed",
            "call_metadata": {
                "engine": "local_text",
                "scenario_name": "R37 Banking",
                "turn_count": 2,
                "stop_reason": "max_turns",
            },
        },
        sdk_caller=sdk_caller,
    )
    meta = call.call_metadata
    if attribution != "unknown":
        assert call.row_id == meta["row_id"] == "row-template-1"
        assert meta["row_data"] == template_row
        assert meta.get("persona_attribution") == attribution
        assert "template_row_id_replaced" not in meta
        assert not is_detached_from_template_row(meta, call)
        return
    assert is_detached_from_template_row(meta, call)
    assert meta["persona_attribution"] == "unknown"
    assert meta["persona_name"] == "Unknown persona"
    assert meta["row_data"] == {"persona": "Unknown persona"}
    assert meta["template_row_data_replaced"] == template_row
    assert meta["template_row_id_replaced"] == "row-template-1"
    assert "row_id" not in meta
    assert call.row_id is None


def _call_stored_by_v1_68(**changes):
    """What v1.68.0 stored for a chat result with nothing but the scenario's name."""
    metadata = {
        "external_runner": "alk",
        "row_id": "row-template-1",
        "scenario_name": "R37 Banking",
        "persona_name": "Unknown persona",
        "persona_attribution": "mapped",
        "row_data": {"persona": "Unknown persona", "situation": "R37 Banking"},
        "template_row_data_replaced": {
            "persona": {"name": "Marie Dubois"},
            "situation": "Dispute charge on CARD118",
            "outcome": "Passes when agent verifies Marie and CARD118",
        },
        **changes,
    }
    return SimpleNamespace(
        id="call-1",
        row_id="row-template-1",
        scenario=SimpleNamespace(name="R37 Banking", metadata={"origin": "template"}),
        call_metadata=metadata,
    )


def test_a_result_stored_by_an_earlier_release_still_shows_its_row():
    from simulate.services.run_results_v3 import _row_sources, _shared_columns

    call = _call_stored_by_v1_68()
    assert not is_detached_from_template_row(call.call_metadata, call)
    shared = _shared_columns(call, _row_sources(call, {}, {}))
    assert shared["persona"] == "Marie Dubois"
    assert shared["scenario_details"] == "Dispute charge on CARD118"
    assert shared["ideal_outcome"] == "Passes when agent verifies Marie and CARD118"


@pytest.mark.parametrize(
    "changes",
    [
        # It named a persona or an outcome of its own.
        {"row_data": {"persona": {"name": "Zoltan"}, "situation": "R37 Banking"}},
        {
            "row_data": {
                "persona": "Unknown persona",
                "situation": "R37 Banking",
                "outcome": "Refund confirmed",
                "ideal_outcome": "Refund confirmed",
            }
        },
        # It ran another scenario.
        {
            "scenario_name": "Hotel refunds",
            "row_data": {"persona": "Unknown persona", "situation": "Hotel refunds"},
        },
        # This release took the row off the call on purpose.
        {"template_row_id_replaced": "row-template-1"},
        {"persona_attribution": "unknown"},
    ],
    ids=["persona", "outcome", "other-scenario", "detached", "unknown"],
)
def test_a_stored_result_of_another_case_never_reads_the_row(changes):
    call = _call_stored_by_v1_68(**changes)
    assert kept_template_row_data(call.call_metadata, call) is None
    assert is_detached_from_template_row(call.call_metadata, call)


def test_an_empty_scenario_column_of_another_case_says_why():
    column_id = "7d0e6f8a-2f5e-4c43-9a53-0d1f6f6c1f11"
    config = SimpleNamespace(
        mapping={"expected": column_id, "conversation": "transcript"}
    )
    other_case = _call_stored_by_v1_68(persona_attribution="unknown")
    own_case = _call_stored_by_v1_68()

    assert (
        detached_columns_reason(other_case, config, ("expected",))
        == DETACHED_COLUMNS_REASON
    )
    # An empty transcript has nothing to do with the row.
    assert detached_columns_reason(other_case, config, ("conversation",)) is None
    assert detached_columns_reason(own_case, config, ("expected",)) is None


def test_reconciled_call_detaches_template_row_id_and_blocks_serializer_leak():
    """Reconciled mapped/unknown calls detach row_id and never leak template cells on read paths."""
    from simulate.serializers.test_execution import CallExecutionDetailSerializer
    from simulate.services.run_results_v3 import _shared_columns

    call = SimpleNamespace(
        row_id="row-template-99",
        scenario=SimpleNamespace(name="R37 Banking", metadata={"origin": "template"}),
        test_execution=SimpleNamespace(execution_metadata={}),
        call_metadata={
            "external_runner": "alk",
            "row_id": "row-template-99",
            "row_data": {
                "persona": {"name": "Marie Dubois"},
                "situation": "Dispute charge on CARD118",
                "ideal_outcome": "Passes when agent verifies Marie and CARD118",
                "outcome": "Passes when agent verifies Marie and CARD118",
            },
        },
    )
    _reconcile_template_row_attribution(
        call,
        {
            "status": "completed",
            "persona": {"name": "Zoltan Verifier"},
            "scenario": "Hotel refund has not arrived",
            "ideal_outcome": "Agent confirms hotel refund timeline",
        },
        sdk_caller=True,
    )
    assert call.row_id is None
    assert "row_id" not in call.call_metadata
    assert call.call_metadata["template_row_id_replaced"] == "row-template-99"

    leaked_sources = SimpleNamespace(
        metadata=call.call_metadata,
        row_data=call.call_metadata["row_data"],
        row_dimensions={
            "outcome": "Marie CARD118 outcome",
            "situation": "Marie situation",
        },
        scenario_dimensions={
            "outcome": "Marie CARD118 outcome",
            "situation": "Marie situation",
        },
        scenario_metadata={},
        harness_scenario=None,
    )
    shared = _shared_columns(call, leaked_sources)
    assert shared["ideal_outcome"] == "Agent confirms hotel refund timeline"
    assert "CARD118" not in str(shared)
    assert "Marie" not in str(shared)

    ser = CallExecutionDetailSerializer()
    call.row_id = "row-template-99"
    cols = ser.get_scenario_columns(call)
    assert cols["ideal_outcome"] == {
        "value": "Agent confirms hotel refund timeline",
        "visible": True,
        "dataset_column_id": None,
        "column_name": "ideal_outcome",
        "data_type": "text",
    }
    assert cols["situation"] == {
        "value": "Hotel refund has not arrived",
        "visible": True,
        "dataset_column_id": None,
        "column_name": "situation",
        "data_type": "text",
    }
    assert cols["persona"] == {
        "value": {"name": "Zoltan Verifier"},
        "visible": True,
        "dataset_column_id": None,
        "column_name": "persona",
        "data_type": "persona",
    }
    assert "outcome" not in cols
    assert "Ideal Outcome" not in cols
    assert "Marie" not in str(cols)
    assert "CARD118" not in str(cols)

    unknown_call = SimpleNamespace(
        row_id="row-template-99",
        call_metadata={
            "persona_attribution": "unknown",
            "row_data": {"persona": "Unknown persona"},
        },
    )
    unknown_cols = ser.get_scenario_columns(unknown_call)
    assert unknown_cols == {
        "persona": {
            "value": "Unknown persona",
            "visible": True,
            "dataset_column_id": None,
            "column_name": "persona",
            "data_type": "persona",
        }
    }


def test_call_execution_key_falls_back_to_template_row_id_replaced():
    import uuid

    from simulate.services.alk_simulate_ingestion import _call_execution_key

    scenario_id = uuid.uuid4()
    row_id = uuid.uuid4()

    # Active row_id wins over fallback metadata.
    assert _call_execution_key(
        SimpleNamespace(
            scenario_id=scenario_id,
            row_id=row_id,
            call_metadata={"template_row_id_replaced": "other-row"},
        )
    ) == (str(scenario_id), str(row_id))

    # Detached call falls back to template_row_id_replaced.
    assert _call_execution_key(
        SimpleNamespace(
            scenario_id=scenario_id,
            row_id=None,
            call_metadata={"template_row_id_replaced": f" {row_id} "},
        )
    ) == (str(scenario_id), str(row_id))

    # Harness execution key still takes top priority.
    assert _call_execution_key(
        SimpleNamespace(
            scenario_id=scenario_id,
            row_id=None,
            call_metadata={
                "harness_execution_key": "h-key-1",
                "template_row_id_replaced": str(row_id),
            },
        )
    ) == ("harness", "h-key-1")

    # Missing, null, empty, or invalid fallback values normalize to empty string.
    for bad_meta in (
        None,
        {},
        {"template_row_id_replaced": None},
        {"template_row_id_replaced": ""},
        {"template_row_id_replaced": "   "},
        {"template_row_id_replaced": True},
        {"template_row_id_replaced": False},
        {"template_row_id_replaced": ["row-1"]},
        {"template_row_id_replaced": {"id": "row-1"}},
    ):
        assert _call_execution_key(
            SimpleNamespace(
                scenario_id=scenario_id,
                row_id=None,
                call_metadata=bad_meta,
            )
        ) == (str(scenario_id), "")


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
@pytest.mark.parametrize("mode", ["mapped", "unknown", "scenario_name"])
def test_paged_batch_advances_after_template_reconcile(
    mode, user, organization, workspace
):
    """Paged /batch without scenario_selectors must advance past a reconciled call."""
    import uuid

    from rest_framework.test import APIClient

    from accounts.models import OrgApiKey
    from model_hub.models.choices import (
        DatasetSourceChoices,
        SourceChoices,
        StatusType,
    )
    from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
    from simulate.models import (
        AgentDefinition,
        RunTest,
        Scenarios,
        SimulatorAgent,
    )
    from simulate.models.test_execution import CallExecution
    from simulate.serializers.test_execution import CallExecutionDetailSerializer
    from tfc.middleware.workspace_context import clear_workspace_context

    agent_def = AgentDefinition.objects.create(
        agent_name=f"Template Paging Agent {mode}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="Agent for paged reconcile regression test",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    sim_agent = SimulatorAgent.objects.create(
        name=f"Template Paging Simulator {mode}",
        prompt="You are a customer.",
        voice_provider="livekit",
        voice_name="alk-simulator",
        model="gpt-4o",
        initial_message="Hi!",
        organization=organization,
        workspace=workspace,
    )
    dataset = Dataset.no_workspace_objects.create(
        name=f"template-paging-{mode}-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.SCENARIO.value,
    )
    columns = {
        name: Column.objects.create(
            dataset=dataset,
            name=name,
            data_type="persona" if name == "persona" else "text",
            source=SourceChoices.OTHERS.value,
        )
        for name in ("persona", "situation", "outcome")
    }
    dataset.column_order = [str(column.id) for column in columns.values()]
    dataset.save(update_fields=["column_order"])
    rows = []
    for idx, (person, card) in enumerate(
        (("Marie Dubois", "CARD118"), ("Clara Moreau", "CARD204"))
    ):
        row = Row.objects.create(dataset=dataset, order=idx)
        for col_name, val in (
            ("persona", str({"name": person})),
            ("situation", f"Dispute charge on {card}"),
            ("outcome", f"Passes when agent verifies {person} and {card}"),
        ):
            Cell.objects.create(
                dataset=dataset,
                column=columns[col_name],
                row=row,
                value=val,
            )
        rows.append(row)

    scenario = Scenarios.objects.create(
        name="R37 Banking",
        description="Template dataset scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent_def,
        simulator_agent=sim_agent,
        dataset=dataset,
        metadata={"origin": "template"},
        status=StatusType.COMPLETED.value,
    )
    run_test = RunTest.objects.create(
        name=f"Template Paging Run {mode}",
        description="Template run test",
        agent_definition=agent_def,
        simulator_agent=sim_agent,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)

    api_key = OrgApiKey.no_workspace_objects.create(
        name=f"alk-paging-key-{mode}",
        organization=organization,
        workspace=workspace,
        user=user,
        type="user",
    )
    client = APIClient()
    client.defaults.update(
        HTTP_X_API_KEY=api_key.api_key,
        HTTP_X_SECRET_KEY=api_key.secret_key,
    )
    clear_workspace_context()

    alk_base = "/simulate/api/alk-simulate"
    with (
        patch("simulate.services.alk_simulate_ingestion.notify_simulation_update"),
        patch(
            "simulate.services.test_executor._run_simulate_evaluations_task.apply_async"
        ),
        patch("simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async"),
        patch("simulate.tasks.alk_sim.calculate_alk_voice_csat_score.apply_async"),
        patch("simulate.services.test_executor.TestExecutor._deduct_call_cost"),
        patch("simulate.utils.chat_simulation._aggregate_chat_metrics"),
    ):
        start = client.post(
            f"{alk_base}/run-tests/{run_test.id}/test-executions/",
            {},
            format="json",
        )
        assert start.status_code == 200, start.content
        execution_id = start.json()["result"]["test_execution_id"]

        page_1 = client.post(
            f"{alk_base}/test-executions/{execution_id}/batch/",
            {"count": 1},
            format="json",
        )
        assert page_1.status_code == 200, page_1.content
        assert page_1.json()["result"]["has_more"] is True
        (call_1_id,) = page_1.json()["result"]["call_execution_ids"]
        call_1 = CallExecution.objects.get(id=call_1_id)
        assert str(call_1.row_id) == str(rows[0].id)

        def _result_payload(case_num: int):
            base = {
                "status": "completed",
                "transcript": [
                    {
                        "speaker_role": "user",
                        "content": f"Question {case_num}",
                        "start_time_ms": 0,
                        "end_time_ms": 2000,
                    },
                    {
                        "speaker_role": "assistant",
                        "content": f"Answer {case_num}",
                        "start_time_ms": 2500,
                        "end_time_ms": 4500,
                    },
                ],
                "call_metadata": {"template_row_id_replaced": "spoofed-row-id"},
            }
            if mode == "mapped":
                base.update(
                    {
                        "persona": {"name": f"Zoltan Case {case_num}"},
                        "scenario": f"Hotel refund case {case_num}",
                        "ideal_outcome": f"Confirm hotel refund {case_num}",
                    }
                )
            elif mode == "scenario_name":
                # All that the public SDK's chat result sink says about the case.
                base["call_metadata"] = {
                    "template_row_id_replaced": "spoofed-row-id",
                    "scenario_name": "R37 Banking",
                }
            else:
                base["allow_positional_mapping"] = True
            return base

        res_1 = client.patch(
            f"{alk_base}/call-executions/{call_1.id}/result/",
            _result_payload(1),
            format="json",
        )
        assert res_1.status_code == 200, res_1.content
        call_1.refresh_from_db()
        cols_1 = CallExecutionDetailSerializer().get_scenario_columns(call_1)
        if mode == "scenario_name":
            # It named the scenario its call was created for: the row's persona
            # and outcome are shown and graded.
            assert str(call_1.row_id) == str(rows[0].id)
            assert call_1.call_metadata["persona_attribution"] == "scenario_row"
            assert "template_row_id_replaced" not in call_1.call_metadata
            assert "Marie Dubois" in str(cols_1)
            assert "verifies Marie Dubois and CARD118" in str(cols_1)
            assert call_1.call_metadata["row_data"]["outcome"] == (
                "Passes when agent verifies Marie Dubois and CARD118"
            )
        else:
            assert call_1.row_id is None
            assert call_1.call_metadata["persona_attribution"] == mode
            assert call_1.call_metadata["template_row_id_replaced"] == str(rows[0].id)
            assert "row_id" not in call_1.call_metadata

            # Drawer serializer returns wrapped column dicts with no template leak.
            assert "Marie" not in str(cols_1)
            assert "CARD118" not in str(cols_1)
            assert cols_1["persona"]["column_name"] == "persona"
            assert cols_1["persona"]["visible"] is True
        if mode == "mapped":
            assert cols_1["ideal_outcome"]["value"] == "Confirm hotel refund 1"
        elif mode == "unknown":
            assert cols_1["persona"]["value"] == "Unknown persona"

        # Page 2 must allocate row 1 (not re-issue row 0) and report has_more=False.
        page_2 = client.post(
            f"{alk_base}/test-executions/{execution_id}/batch/",
            {"count": 1},
            format="json",
        )
        assert page_2.status_code == 200, page_2.content
        assert page_2.json()["result"]["has_more"] is False
        (call_2_id,) = page_2.json()["result"]["call_execution_ids"]
        assert call_2_id != call_1_id
        call_2 = CallExecution.objects.get(id=call_2_id)
        assert str(call_2.row_id) == str(rows[1].id)
        assert (
            CallExecution.objects.filter(
                test_execution_id=execution_id, deleted=False
            ).count()
            == 2
        )

        res_2 = client.patch(
            f"{alk_base}/call-executions/{call_2.id}/result/",
            _result_payload(2),
            format="json",
        )
        assert res_2.status_code == 200, res_2.content
        call_2.refresh_from_db()
        if mode == "scenario_name":
            assert str(call_2.row_id) == str(rows[1].id)
            assert "Clara Moreau" in str(call_2.call_metadata["row_data"])
        else:
            assert call_2.row_id is None
            assert call_2.call_metadata["template_row_id_replaced"] == str(rows[1].id)

        # Page 3 sees both rows already completed and stops instead of looping.
        page_3 = client.post(
            f"{alk_base}/test-executions/{execution_id}/batch/",
            {"count": 1},
            format="json",
        )
        assert page_3.status_code == 400, page_3.content
        assert "No remaining call executions to create" in page_3.json()["detail"]
        assert (
            CallExecution.objects.filter(
                test_execution_id=execution_id, deleted=False
            ).count()
            == 2
        )


@pytest.mark.django_db
@pytest.mark.parametrize("mode", ["mapped", "unknown"])
def test_hosted_rerun_restores_slot_for_reconciled_template_call(
    user, organization, workspace, mode
):
    """Hosted rerun of a reconciled template call must restore its detached row_id
    so build_start_runner_job maps 1 of 1 runner case and internal /batch adopts the
    same call without creating duplicates."""
    import uuid

    from django.test import override_settings
    from rest_framework.test import APIClient

    from accounts.models import OrgApiKey
    from model_hub.models.choices import DatasetSourceChoices, SourceChoices, StatusType
    from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
    from simulate.models import (
        AgentDefinition,
        RunTest,
        Scenarios,
        SimulatorAgent,
    )
    from simulate.models.test_execution import CallExecution, TestExecution
    from simulate.services.alk_simulate_ingestion import (
        HOSTED_RUNNER_RESULT_SINK,
        create_alk_sim_call_execution_batch,
    )
    from simulate.services.hosted_runner import build_start_runner_job
    from simulate.views.run_test import _reset_for_hosted_rerun
    from tfc.middleware.workspace_context import clear_workspace_context

    agent_def = AgentDefinition.objects.create(
        agent_name=f"Template Rerun Agent {mode}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="Agent for reconciled hosted rerun regression test",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    sim_agent = SimulatorAgent.objects.create(
        name=f"Template Rerun Simulator {mode}",
        prompt="You are a customer.",
        voice_provider="livekit",
        voice_name="alk-simulator",
        model="gpt-4o",
        initial_message="Hi!",
        organization=organization,
        workspace=workspace,
    )
    dataset = Dataset.no_workspace_objects.create(
        name=f"template-rerun-{mode}-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.SCENARIO.value,
    )
    columns = {
        name: Column.objects.create(
            dataset=dataset,
            name=name,
            data_type="persona" if name == "persona" else "text",
            source=SourceChoices.OTHERS.value,
        )
        for name in ("persona", "situation", "outcome")
    }
    rows = []
    for idx, (person, card) in enumerate(
        (("Marie Dubois", "CARD118"), ("Clara Moreau", "CARD204"))
    ):
        row = Row.objects.create(dataset=dataset, order=idx)
        for col_name, val in (
            ("persona", str({"name": person})),
            ("situation", f"Dispute charge on {card}"),
            ("outcome", f"Passes when agent verifies {person} and {card}"),
        ):
            Cell.objects.create(
                dataset=dataset,
                column=columns[col_name],
                row=row,
                value=val,
            )
        rows.append(row)

    scenario = Scenarios.objects.create(
        name="R37 Banking Rerun",
        description="Template dataset scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent_def,
        simulator_agent=sim_agent,
        dataset=dataset,
        metadata={"origin": "template"},
        status=StatusType.COMPLETED.value,
    )
    run_test = RunTest.objects.create(
        name=f"Template Rerun {mode}",
        description="Template run test",
        agent_definition=agent_def,
        simulator_agent=sim_agent,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)

    api_key = OrgApiKey.no_workspace_objects.create(
        name=f"alk-rerun-key-{mode}",
        organization=organization,
        workspace=workspace,
        user=user,
        type="user",
    )
    client = APIClient()
    client.defaults.update(
        HTTP_X_API_KEY=api_key.api_key,
        HTTP_X_SECRET_KEY=api_key.secret_key,
    )
    clear_workspace_context()

    alk_base = "/simulate/api/alk-simulate"
    with (
        patch("simulate.services.alk_simulate_ingestion.notify_simulation_update"),
        patch(
            "simulate.services.test_executor._run_simulate_evaluations_task.apply_async"
        ),
        patch("simulate.tasks.chat_sim.monitor_test_execution_for_chat.apply_async"),
        patch("simulate.tasks.alk_sim.calculate_alk_voice_csat_score.apply_async"),
        patch("simulate.services.test_executor.TestExecutor._deduct_call_cost"),
        patch("simulate.utils.chat_simulation._aggregate_chat_metrics"),
    ):
        start = client.post(
            f"{alk_base}/run-tests/{run_test.id}/test-executions/",
            {},
            format="json",
        )
        assert start.status_code == 200, start.content
        execution_id = start.json()["result"]["test_execution_id"]
        execution = TestExecution.no_workspace_objects.get(id=execution_id)

        def _result_payload(case_num: int) -> dict[str, object]:
            payload: dict[str, object] = {
                "status": "completed",
                "transcript": [
                    {
                        "speaker_role": "user",
                        "content": f"Question {case_num}",
                        "start_time_ms": 0,
                        "end_time_ms": 2000,
                    },
                    {
                        "speaker_role": "assistant",
                        "content": f"Answer {case_num}",
                        "start_time_ms": 2500,
                        "end_time_ms": 4500,
                    },
                ],
            }
            if mode == "mapped":
                payload.update(
                    {
                        "persona": {"name": f"Zoltan Rerun {case_num}"},
                        "scenario": f"Hotel refund rerun {case_num}",
                        "ideal_outcome": f"Confirm hotel refund rerun {case_num}",
                    }
                )
            else:
                payload["allow_positional_mapping"] = True
            return payload

        calls = []
        for idx in range(2):
            page = client.post(
                f"{alk_base}/test-executions/{execution_id}/batch/",
                {"count": 1},
                format="json",
            )
            assert page.status_code == 200, page.content
            (call_id,) = page.json()["result"]["call_execution_ids"]
            call = CallExecution.objects.get(id=call_id)
            patch_res = client.patch(
                f"{alk_base}/call-executions/{call.id}/result/",
                _result_payload(idx + 1),
                format="json",
            )
            assert patch_res.status_code == 200, patch_res.content
            call.refresh_from_db()
            assert call.row_id is None
            assert call.call_metadata["persona_attribution"] == mode
            assert call.call_metadata["template_row_id_replaced"] == str(rows[idx].id)
            calls.append(call)

        call_1, call_2 = calls

        _reset_for_hosted_rerun(execution, call_1)
        call_1.refresh_from_db()
        call_2.refresh_from_db()

        assert call_1.status == CallExecution.CallStatus.PENDING
        assert call_1.row_id == rows[0].id
        assert call_1.call_metadata["row_id"] == str(rows[0].id)
        assert call_1.call_metadata["result_sink"] == HOSTED_RUNNER_RESULT_SINK
        assert "template_row_id_replaced" not in call_1.call_metadata
        assert "persona_attribution" not in call_1.call_metadata
        assert call_2.row_id is None
        assert call_2.call_metadata["template_row_id_replaced"] == str(rows[1].id)

        with override_settings(
            ALK_RUNNER_DEFAULT_CHAT_TARGET="my_module:reply",
            ALK_RUNNER_API_URL="http://localhost:8000",
        ):
            job = build_start_runner_job(
                test_execution_id=str(execution.id),
                run_test_id=str(run_test.id),
                scenario_ids=[str(scenario.id)],
                mode="chat",
                call_execution_ids=[str(call_1.id)],
            )
        cases = job["spec"]["scenario"]["dataset"]
        assert len(cases) == 1
        assert cases[0]["persona"]["name"] == "Marie Dubois"

        batch = create_alk_sim_call_execution_batch(execution)
        assert batch.call_execution_ids == [str(call_1.id)]
        assert (
            CallExecution.objects.filter(
                test_execution_id=execution.id, deleted=False
            ).count()
            == 2
        )


@pytest.mark.django_db
class TestHttpChatEndpointReadyWorldIntegration:
    def _create_chat_endpoint_agent(
        self, organization, workspace, *, api_key="sk-orm-chat-key"
    ):
        from simulate.models import AgentDefinition, AgentVersion
        from simulate.models.agent_definition import ProviderCredentials

        definition = AgentDefinition.no_workspace_objects.create(
            agent_name="HTTP Support Chat",
            agent_type="text",
            provider="others",
            assistant_id="",
            websocket_url="https://agent.acme.test/v1/chat/completions",
            model="openai/gpt-4o-mini",
            description="Help customers politely.",
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        version = AgentVersion.no_workspace_objects.create(
            agent_definition=definition,
            version_number=1,
            version_name="v1",
            organization=organization,
            workspace=workspace,
            description="Help customers politely.",
            commit_message="initial",
            configuration_snapshot={},
        )
        cred = None
        if api_key:
            # Matches voice_binding_writer._unbound_plan: unstamped provider_type="vapi" row.
            cred = ProviderCredentials.objects.create(
                agent_version=version,
                provider_type="vapi",
                api_key=api_key,
            )
        return definition, version, cred

    def test_orm_unstamped_vapi_row_works_while_real_voice_row_is_refused(
        self, organization, workspace
    ):
        from simulate.models import AgentDefinition, AgentVersion
        from simulate.models.agent_definition import ProviderCredentials
        from simulate.services.voice_binding import MARKER

        definition, version, cred = self._create_chat_endpoint_agent(
            organization, workspace, api_key="sk-orm-chat-secret"
        )
        target_cred = _chat_target_credentials(definition)
        assert target_cred is not None
        assert target_cred.id == cred.id
        assert target_cred.api_key == "sk-orm-chat-secret"

        target = _build_target(definition, run_id="run-orm-1")
        assert target["adapter"] == "http"
        assert target["secret_refs"]["api_key"]["credential_id"] == str(cred.id)

        conn, secrets = connected_agent_connection(organization, version)
        assert conn == {
            "connector": "http",
            "mode": "connect_only",
            "config": {
                "url": "https://agent.acme.test/v1/chat/completions",
                "model": "openai/gpt-4o-mini",
                "target_system_prompt": "Help customers politely.",
            },
        }
        assert secrets == {"API_KEY": "sk-orm-chat-secret"}

        # A stamped voice-bound Vapi row must NEVER be exposed as a chat endpoint credential.
        voice_def = AgentDefinition.no_workspace_objects.create(
            agent_name="Voice Bound Agent",
            agent_type="text",
            provider="others",
            websocket_url="https://agent.acme.test/v1/chat/completions",
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        voice_version = AgentVersion.no_workspace_objects.create(
            agent_definition=voice_def,
            version_number=1,
            organization=organization,
            workspace=workspace,
            description="",
            commit_message="",
            configuration_snapshot={MARKER: {"provider": "vapi"}},
        )
        ProviderCredentials.objects.create(
            agent_version=voice_version,
            provider_type="vapi",
            assistant_id="asst_123",
            api_key="sk-real-vapi-secret",
        )
        assert _chat_target_credentials(voice_def).api_key == ""
        _, no_secrets = connected_agent_connection(organization, voice_version)
        assert no_secrets == {}

    def test_http_chat_binding_profile_fit_and_adapt_conversation_only(
        self, organization, workspace, tmp_path, monkeypatch
    ):
        import hashlib
        import json

        from simulate.models import HarnessEnvironmentRelease, HarnessSuiteRelease
        from simulate.services import harness_fit, harness_releases
        from simulate.services.hosted_harness import canonical_digest

        _, version, _ = self._create_chat_endpoint_agent(
            organization, workspace, api_key="sk-orm-chat-secret"
        )
        read = harness_fit.agent_of(version)
        assert read["tools"] == []
        assert read["platform_actions"] == []
        assert read["instructions"] == "Help customers politely."
        config = {
            "url": "https://agent.acme.test/v1/chat/completions",
            "model": "openai/gpt-4o-mini",
            "target_system_prompt": "Help customers politely.",
        }
        assert read["digest"] == harness_releases.http_chat_digest(config)

        resolved = harness_releases.resolve_adaptation_agent(organization, version)
        assert resolved.agent["connector"] == "http"

        assert ("http", "connect_only") in harness_releases.COMPOSABLE
        assert ("chat_endpoint", "connect_only") in harness_releases.COMPOSABLE
        assert harness_releases.MODALITY["http"] == "text"
        assert harness_releases.MODALITY["chat_endpoint"] == "text"

        env_digest = "sha256:" + "a" * 64
        suite_digest = "sha256:" + "b" * 64
        env = HarnessEnvironmentRelease.no_workspace_objects.create(
            organization=organization,
            digest=env_digest,
            name="retail",
            object_key="harness-releases/test/env-http-chat.tar.gz",
            manifest={"digest": env_digest, "name": "retail"},
            tools=[{"name": "lookup_order", "description": "Look up order"}],
            policy={"rules": []},
        )
        suite = HarnessSuiteRelease.no_workspace_objects.create(
            organization=organization,
            digest=suite_digest,
            name="retail_base",
            environment=env,
            object_key="harness-releases/test/suite-http-chat.tar.gz",
            manifest={
                "digest": suite_digest,
                "name": "retail_base",
                "scenarios": [{"key": "case_1", "path": "scenarios/case_1"}],
            },
            personas=[
                {
                    "scenario_key": "case_1",
                    "scenario_name": "Use case of case_1",
                    "name": "Gareth",
                    "situation": "Wants case_1",
                    "outcome": "Done",
                }
            ],
        )
        import gzip
        import io
        import tarfile

        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w") as tar:
            body = json.dumps({"name": "case_1", "tests": "tests case_1"}).encode()
            info = tarfile.TarInfo("scenarios/case_1/scenario.json")
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
        stored = {
            "harness-releases/test/suite-http-chat.tar.gz": gzip.compress(
                raw.getvalue(), mtime=0
            )
        }
        monkeypatch.setattr(harness_releases, "_download", stored.__getitem__)
        monkeypatch.setattr(harness_releases, "_upload", stored.__setitem__)
        monkeypatch.setattr(
            harness_fit,
            "_solution_tools",
            lambda *_args, **_kwargs: [("case_1", "Case 1", [])],
        )
        fit = harness_fit.release_fit(suite, version)
        assert fit["agent_tools"] == []
        assert fit["unmeasured"] == []
        assert fit["requires_mapping_review"] is False
        assert fit["total"] == 1

        binding_doc = harness_releases.canonical_agent_binding(
            version, "http", config, env_digest
        )
        assert binding_doc["agent"]["provider_target_id"] == config["url"]
        assert binding_doc["agent"][
            "provider_digest"
        ] == harness_releases.http_chat_digest(config)

        conv_binding = {**binding_doc, "mode": "conversation_only"}
        del conv_binding["digest"]
        conv_binding = {**conv_binding, "digest": canonical_digest(conv_binding)}

        checked = harness_releases._checked_binding(
            conv_binding,
            agent=harness_releases.agent_reference(version, "http", config),
            target_id=config["url"],
            environment_digest=env_digest,
            suite_digest=suite_digest,
            proof=None,
            scenario_keys={"case_1"},
        )
        assert checked["mode"] == "conversation_only"

        # Adapt completion composes http conversation_only bindings when verified record matches.
        output_dir = tmp_path / "adaptation"
        output_dir.mkdir()
        (output_dir / "result.json").write_text(
            json.dumps(
                {
                    "schema_version": harness_releases.ADAPTATION_RESULT_SCHEMA,
                    "status": "completed",
                    "suite": {"digest": suite_digest, "derived": False},
                }
            )
        )
        (output_dir / "binding.json").write_text(json.dumps(conv_binding))
        from datetime import timedelta

        from django.utils import timezone

        from simulate.models import HostedHarnessJob

        job = HostedHarnessJob.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            run_id=harness_releases.uuid.uuid4(),
            seed=0,
            scenario_count=1,
            artifact_level="summary",
            max_artifact_bytes=1024,
            deadline_at=timezone.now() + timedelta(hours=1),
            idempotency_key=f"http-chat-adapt-{hashlib.sha256(b'1').hexdigest()[:12]}",
            payload={
                "agent": {
                    "connector": "http",
                    "mode": "connect_only",
                    "config": config,
                },
                "metadata": {
                    "name": "HTTP Chat · Retail",
                    "adaptation": {
                        "suite": {"digest": suite_digest},
                        "agent_version_id": str(version.id),
                        "mode": "run",
                    },
                },
            },
        )
        verified = {
            "schema_version": harness_releases.ADAPTATION_VERIFIED_SCHEMA,
            "binding": {"digest": conv_binding["digest"], "mode": "conversation_only"},
            "binding_proof": None,
        }
        res, failure = harness_releases._adapt(job, output_dir, verified)
        assert failure is None
        assert res["mode"] == "conversation_only"
        assert res["composition_id"]
