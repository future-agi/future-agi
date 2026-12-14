"""Live Postgres upgrade-safety migration tests for simulate (OME-2326).

Covers:
- #4668: Non-atomic 500-row keyset scrub of legacy user_api_key metadata (0174)
- #5235: Nullable ChatMessageModel.receipt_ordinal + deterministic tie-breaking (0175)
- #5706: Mixed legacy {"livekit": {"twilio": ...}} and flat {"twilio": ...} provider reads
- #7952: Monotonic credentials_revoked_through column, trigger, and 500-row keyset backfill (0176)
"""

from __future__ import annotations

import importlib
import uuid
from datetime import timedelta

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from tfc.tests.app_rollback import migrate_from_state, unapply_app_from


def _make_org_workspace_run(prefix: str):
    from accounts.models import Organization, User, Workspace
    from simulate.models import RunTest, Scenarios, TestExecution

    uid = uuid.uuid4().hex[:10]
    user = User.objects.create(
        email=f"{prefix}-{uid}@example.com",
        name=f"{prefix}-{uid}",
        password="!",
    )
    org = Organization.objects.create(
        name=f"{prefix}-org-{uid}",
        display_name=f"{prefix} Org {uid}",
    )
    ws = Workspace.objects.create(
        name=f"{prefix}-ws-{uid}",
        display_name=f"{prefix} WS {uid}",
        description="upgrade test workspace",
        organization=org,
        created_by=user,
    )
    run = RunTest.no_workspace_objects.create(
        name=f"{prefix}-run-{uid}",
        organization=org,
        workspace=ws,
    )
    execution = TestExecution.no_workspace_objects.create(run_test=run)
    scenario = Scenarios.no_workspace_objects.create(
        name=f"{prefix}-scenario-{uid}",
        source="upgrade-test",
        organization=org,
        workspace=ws,
    )
    return org, ws, run, execution, scenario


@pytest.mark.django_db(transaction=True)
def test_0174_scrubs_user_api_key_in_500_row_batches_and_is_idempotent():
    """#4668: 0174 scrubs >500 rows per table without mutating updated_at or other keys."""
    from simulate.models import CallExecution
    from simulate.serializers.test_execution import CallExecutionSerializer

    mig0174 = importlib.import_module(
        "simulate.migrations.0174_scrub_user_api_key_from_call_metadata"
    )
    _org, _ws, _run, execution, scenario = _make_org_workspace_run("upg4668")

    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    assert not executor.loader.detect_conflicts()

    state = unapply_app_from(
        executor, ("simulate", "0174_scrub_user_api_key_from_call_metadata")
    )
    try:
        old_apps = state.apps
        OldCall = old_apps.get_model("simulate", "CallExecution")
        OldCreateCall = old_apps.get_model("simulate", "CreateCallExecution")

        seeded_calls = [
            OldCall(
                id=uuid.uuid4(),
                test_execution_id=execution.pk,
                scenario_id=scenario.pk,
                deleted=(idx % 50 == 0),
                call_metadata={
                    "user_api_key": f"sk-fake-call-{idx}",
                    "harness_scenario_key": f"sc-{idx}",
                    "keep_nested": {"turn": idx},
                },
            )
            for idx in range(550)
        ]
        control_calls = [
            OldCall(
                id=uuid.uuid4(),
                test_execution_id=execution.pk,
                scenario_id=scenario.pk,
                call_metadata={"harness_scenario_key": f"ctrl-{idx}"},
            )
            for idx in range(5)
        ]
        OldCall._base_manager.bulk_create(seeded_calls + control_calls, batch_size=200)

        first_call_id = seeded_calls[0].id
        seeded_creates = [
            OldCreateCall(
                phone_number_id="pn-test",
                to_number="+15550001111",
                system_prompt="test",
                call_execution_id=first_call_id,
                deleted=(idx % 50 == 0),
                voice_settings={"voice": "alloy"},
                metadata={
                    "user_api_key": f"sk-fake-create-{idx}",
                    "trace_tag": f"tag-{idx}",
                },
            )
            for idx in range(550)
        ]
        control_creates = [
            OldCreateCall(
                phone_number_id="pn-test",
                to_number="+15550001111",
                system_prompt="test",
                call_execution_id=first_call_id,
                voice_settings={"voice": "alloy"},
                metadata={"trace_tag": f"ctrl-{idx}"},
            )
            for idx in range(5)
        ]
        OldCreateCall._base_manager.bulk_create(
            seeded_creates + control_creates, batch_size=200
        )

        frozen_ts = timezone.now() - timedelta(days=7)
        seeded_call_ids = [c.id for c in seeded_calls]
        OldCall._base_manager.filter(pk__in=seeded_call_ids).update(
            updated_at=frozen_ts
        )
        sample_create_ids = list(
            OldCreateCall._base_manager.filter(
                call_execution_id=first_call_id,
                metadata__has_key="user_api_key",
            )
            .order_by("pk")
            .values_list("pk", flat=True)[:10]
        )
        OldCreateCall._base_manager.filter(pk__in=sample_create_ids).update(
            updated_at=frozen_ts
        )

        executor.loader.build_graph()
        state = migrate_from_state(
            executor,
            [("simulate", "0174_scrub_user_api_key_from_call_metadata")],
            state,
        )
        new_apps = state.apps
        NewCall = new_apps.get_model("simulate", "CallExecution")
        NewCreateCall = new_apps.get_model("simulate", "CreateCallExecution")

        assert (
            NewCall._base_manager.filter(
                test_execution_id=execution.pk,
                call_metadata__has_key="user_api_key",
            ).count()
            == 0
        )
        assert (
            NewCreateCall._base_manager.filter(
                call_execution_id=first_call_id,
                metadata__has_key="user_api_key",
            ).count()
            == 0
        )

        sample_call = NewCall._base_manager.get(pk=seeded_calls[0].id)
        assert sample_call.deleted is True
        assert sample_call.call_metadata == {
            "harness_scenario_key": "sc-0",
            "keep_nested": {"turn": 0},
        }
        assert sample_call.updated_at == frozen_ts

        sample_create = NewCreateCall._base_manager.get(pk=sample_create_ids[0])
        assert "user_api_key" not in sample_create.metadata
        assert sample_create.metadata["trace_tag"].startswith("tag-")
        assert sample_create.updated_at == frozen_ts

        ctrl_row = NewCall._base_manager.get(pk=control_calls[0].id)
        assert ctrl_row.call_metadata == {"harness_scenario_key": "ctrl-0"}

        assert (
            mig0174._scrub_json_key_keyset(NewCall, "call_metadata", connection.alias)
            == 0
        )
        assert (
            mig0174._scrub_json_key_keyset(NewCreateCall, "metadata", connection.alias)
            == 0
        )
    finally:
        executor.loader.build_graph()
        executor.migrate(latest)

    call = CallExecution._base_manager.get(pk=seeded_calls[1].id)
    call.call_metadata = {"user_api_key": "sk-never-leak", "safe_key": "ok"}
    serialized = CallExecutionSerializer(call).data
    assert "user_api_key" not in serialized["call_metadata"]
    assert serialized["call_metadata"]["safe_key"] == "ok"


@pytest.mark.django_db(transaction=True)
def test_0175_chat_message_receipt_ordinal_and_deterministic_ordering():
    """#5235: 0175 adds nullable receipt_ordinal; legacy NULLs & tied timestamps sort deterministically."""
    from simulate.models import CallExecution, ChatMessageModel
    from simulate.services.call_evidence import RunKind, _Read
    from simulate.services.sandbox_logs import _agent_turn_windows

    org, ws, _run, execution, scenario = _make_org_workspace_run("upg5235")
    call = CallExecution.no_workspace_objects.create(
        test_execution=execution,
        scenario=scenario,
    )

    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    state = unapply_app_from(executor, ("simulate", "0175_chatmessage_receipt_ordinal"))
    try:
        OldChat = state.apps.get_model("simulate", "ChatMessageModel")
        legacy_msg = OldChat._base_manager.create(
            call_execution_id=call.pk,
            role="user",
            session_id="sess-legacy",
            organization_id=org.pk,
            workspace_id=ws.pk,
            content={"text": "before-upgrade"},
        )

        executor.loader.build_graph()
        state = migrate_from_state(
            executor, [("simulate", "0175_chatmessage_receipt_ordinal")], state
        )
        NewChat = state.apps.get_model("simulate", "ChatMessageModel")
        migrated = NewChat._base_manager.get(pk=legacy_msg.pk)
        assert migrated.receipt_ordinal is None
    finally:
        executor.loader.build_graph()
        executor.migrate(latest)

    tied_ts = timezone.now() + timedelta(seconds=10)
    m2 = ChatMessageModel.no_workspace_objects.create(
        call_execution=call,
        role=ChatMessageModel.RoleChoices.ASSISTANT,
        session_id="sess-tied",
        organization=org,
        workspace=ws,
        content={"text": "turn-2"},
        receipt_ordinal=2,
        latency_ms=300,
    )
    m0 = ChatMessageModel.no_workspace_objects.create(
        call_execution=call,
        role=ChatMessageModel.RoleChoices.ASSISTANT,
        session_id="sess-tied",
        organization=org,
        workspace=ws,
        content={"text": "turn-0"},
        receipt_ordinal=0,
        latency_ms=100,
    )
    m1 = ChatMessageModel.no_workspace_objects.create(
        call_execution=call,
        role=ChatMessageModel.RoleChoices.ASSISTANT,
        session_id="sess-tied",
        organization=org,
        workspace=ws,
        content={"text": "turn-1"},
        receipt_ordinal=1,
        latency_ms=200,
    )
    ChatMessageModel.no_workspace_objects.filter(
        pk__in=[m0.pk, m1.pk, m2.pk]
    ).update(created_at=tied_ts)

    evidence_messages = _Read(
        call=call,
        trial=None,
        run_kind=RunKind.HOSTED_VOICE,
        organization_id=org.pk,
        workspace_id=ws.pk,
    ).chat_messages()
    tied_texts = [
        msg.content["text"]
        for msg in evidence_messages
        if msg.session_id == "sess-tied"
    ]
    assert tied_texts == ["turn-0", "turn-1", "turn-2"]

    windows = _agent_turn_windows(call)
    assert [w[0] for w in windows] == [0, 1, 2]
    durations_ms = [
        int((w[4] - w[3]).total_seconds() * 1000)
        for w in windows
        if w[3] is not None and w[4] is not None
    ]
    assert durations_ms == [100, 200, 300]


@pytest.mark.django_db
def test_5706_mixed_legacy_and_flat_twilio_provider_shapes():
    """#5706: Mixed legacy {"livekit": {"twilio": ...}} and flat {"twilio": ...} rows resolve cleanly."""
    from simulate.models import CallExecution, CallExecutionSnapshot
    from simulate.services.call_provider import (
        call_agent_provider,
        call_agent_provider_expression,
        execution_agent_provider,
    )

    _org, _ws, _run, execution, scenario = _make_org_workspace_run("upg5706")

    legacy_call = CallExecution.no_workspace_objects.create(
        test_execution=execution,
        scenario=scenario,
        provider_call_data={"livekit": {"twilio": {"account_sid": "AC_LEGACY_1"}}},
    )
    flat_call = CallExecution.no_workspace_objects.create(
        test_execution=execution,
        scenario=scenario,
        provider_call_data={"twilio": {"account_sid": "AC_FLAT_2"}},
    )
    CallExecutionSnapshot.no_workspace_objects.create(
        call_execution=legacy_call,
        rerun_type="manual",
        provider_call_data={"livekit": {"twilio": {"account_sid": "AC_SNAP_1"}}},
    )

    assert call_agent_provider(legacy_call) == "twilio"
    assert call_agent_provider(flat_call) == "twilio"
    assert execution_agent_provider(execution) == "twilio"

    annotated = dict(
        CallExecution.no_workspace_objects.filter(
            pk__in=[legacy_call.pk, flat_call.pk]
        )
        .annotate(resolved_provider=call_agent_provider_expression())
        .values_list("pk", "resolved_provider")
    )
    assert annotated[legacy_call.pk] == "twilio"
    assert annotated[flat_call.pk] == "twilio"


@pytest.mark.django_db(transaction=True)
def test_0176_hosted_harness_credential_cutoff_backfill_trigger_and_default():
    """#7952: 0176 adds column+default+monotonic trigger and backfills >500 rows via keyset."""
    from simulate.models import HostedHarnessJob

    mig0176 = importlib.import_module(
        "simulate.migrations.0176_hosted_harness_job_credential_cutoff"
    )
    org, ws, _run, _execution, _scenario = _make_org_workspace_run("upg7952")
    deadline = timezone.now() + timedelta(hours=1)

    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    state = unapply_app_from(
        executor, ("simulate", "0176_hosted_harness_job_credential_cutoff")
    )
    try:
        OldJob = state.apps.get_model("simulate", "HostedHarnessJob")

        jobs_to_create = []
        expected_cutoffs: dict[uuid.UUID, int] = {}

        def _add_job(state_val: str, attempt: int, payload: dict, expected: int):
            jid = uuid.uuid4()
            jobs_to_create.append(
                OldJob(
                    id=jid,
                    organization_id=org.pk,
                    workspace_id=ws.pk,
                    run_id=uuid.uuid4(),
                    idempotency_key=f"idem-{jid.hex}",
                    request_digest="a" * 64,
                    schema_version="futureagi.harness-job.v1",
                    payload=payload,
                    state=state_val,
                    current_attempt_number=attempt,
                    seed=1,
                    scenario_count=1,
                    artifact_level="standard",
                    max_artifact_bytes=1024,
                    deadline_at=deadline,
                )
            )
            expected_cutoffs[jid] = expected
            return jid

        for idx in range(520):
            _add_job("queued" if idx % 2 == 0 else "received", 2, {}, 2)
        for _ in range(10):
            _add_job("failed", 3, {"metadata": {"attempt_cycle_start": 4}}, 3)
        for _ in range(10):
            _add_job("canceled", 4, {"metadata": {"attempt_cycle_start": 5}}, 4)
        id_failed_no_rerun = _add_job(
            "failed", 3, {"metadata": {"attempt_cycle_start": 1}}, 0
        )
        id_running = _add_job("running", 2, {}, 0)
        id_completed = _add_job("completed", 2, {}, 0)
        id_attempt_zero = _add_job("queued", 0, {}, 0)
        OldJob._base_manager.bulk_create(jobs_to_create, batch_size=200)

        executor.loader.build_graph()
        state = migrate_from_state(
            executor,
            [("simulate", "0176_hosted_harness_job_credential_cutoff")],
            state,
        )
        NewJob = state.apps.get_model("simulate", "HostedHarnessJob")
        actual = dict(
            NewJob._base_manager.filter(pk__in=list(expected_cutoffs)).values_list(
                "pk", "credentials_revoked_through"
            )
        )
        assert actual == expected_cutoffs
        assert actual[id_failed_no_rerun] == 0
        assert actual[id_running] == 0
        assert actual[id_completed] == 0
        assert actual[id_attempt_zero] == 0

        with connection.schema_editor() as editor:
            mig0176.backfill_harness_credential_cutoffs(state.apps, editor)
        after_rerun = dict(
            NewJob._base_manager.filter(pk__in=list(expected_cutoffs)).values_list(
                "pk", "credentials_revoked_through"
            )
        )
        assert after_rerun == expected_cutoffs
    finally:
        executor.loader.build_graph()
        executor.migrate(latest)

    revoked_id = next(jid for jid, exp in expected_cutoffs.items() if exp == 4)
    with connection.cursor() as cur:
        cur.execute(
            "UPDATE simulate_hosted_harness_job "
            "SET credentials_revoked_through = 1 WHERE id = %s",
            [str(revoked_id)],
        )
    assert (
        HostedHarnessJob._base_manager.get(pk=revoked_id).credentials_revoked_through
        == 4
    )

    legacy_insert_id = uuid.uuid4()
    now = timezone.now()
    with connection.cursor() as cur:
        cur.execute(
            """
            INSERT INTO simulate_hosted_harness_job (
                id, created_at, updated_at, deleted, organization_id, workspace_id,
                run_id, name, idempotency_key, request_digest, schema_version,
                payload, state, current_stage, current_attempt_number, seed,
                scenario_count, completed_count, failed_count, artifact_level,
                max_artifact_bytes, uploaded_artifact_bytes, deadline_at,
                cancel_reason, cancel_confirmed_by, bundle_digest, split, fix_label,
                stage_outputs
            ) VALUES (
                %s, %s, %s, false, %s, %s,
                %s, '', %s, %s, 'futureagi.harness-job.v1',
                '{}'::jsonb, 'received', '', 0, 1,
                1, 0, 0, 'standard',
                1024, 0, %s,
                '', '', '', '', '',
                '{}'::jsonb
            )
            """,
            [
                str(legacy_insert_id),
                now,
                now,
                str(org.pk),
                str(ws.pk),
                str(uuid.uuid4()),
                f"legacy-insert-{legacy_insert_id.hex}",
                "b" * 64,
                deadline,
            ],
        )
    assert (
        HostedHarnessJob._base_manager.get(
            pk=legacy_insert_id
        ).credentials_revoked_through
        == 0
    )
