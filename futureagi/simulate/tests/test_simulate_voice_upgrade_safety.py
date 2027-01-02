"""Upgrade-safety tests for legacy Twilio payloads and call metadata key scrubbing."""

from __future__ import annotations

import secrets
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.db import connection
from django.db.models import Value
from django.db.models.signals import pre_migrate
from django.test.utils import CaptureQueriesContext

from model_hub.apps import ModelHubConfig
from simulate import migration_preconditions
from simulate.management.commands.scrub_call_metadata_keys import (
    _long_columns_rewritten,
    scrub_legacy_user_api_keys,
)
from simulate.models.run_test import CreateCallExecution
from simulate.models.test_execution import CallExecution
from simulate.services.call_evidence import _KNOWN_PROVIDERS
from simulate.services.call_provider import (
    _PAYLOAD_PROVIDER_ORDER,
    _payload_provider,
    _resolved_provider,
)
from simulate.tests.test_call_recording_read_paths import _voice_run
from tracer.models.observability_provider import ProviderChoices


def test_twilio_listed_in_known_provider_lists():
    assert ProviderChoices.TWILIO.value in _PAYLOAD_PROVIDER_ORDER
    assert ProviderChoices.TWILIO in _KNOWN_PROVIDERS


def test_payload_provider_reads_legacy_refiled_twilio_shape():
    legacy_inbound = {
        "livekit": {
            "twilio": {
                "sid": "CA0000",
                "status": "completed",
                "recording": {"combined": "https://cdn.example.com/a.wav"},
            }
        }
    }
    legacy_empty: dict[str, dict[str, dict[str, object]]] = {"livekit": {"twilio": {}}}
    mixed_reingested = {
        "livekit": {"twilio": {"sid": "CA0000"}},
        "twilio": {"sid": "CA0000"},
    }
    genuine_livekit = {"livekit": {"room_name": "room-1", "egress_id": "eg-1"}}

    assert _payload_provider(legacy_inbound) == ProviderChoices.TWILIO.value
    assert _payload_provider(legacy_empty) == ProviderChoices.TWILIO.value
    assert _payload_provider(mixed_reingested) == ProviderChoices.TWILIO.value
    assert _payload_provider(genuine_livekit) == ProviderChoices.LIVEKIT.value
    assert (
        _payload_provider({"twilio": {"sid": "CA1111"}}) == ProviderChoices.TWILIO.value
    )


@pytest.mark.django_db
def test_sql_resolved_provider_handles_mixed_legacy_and_new_twilio_shapes(
    organization, workspace
):
    run_test, _test_exec, calls = _voice_run(organization, workspace, calls=3)
    # Clear agent_definition.provider so resolution exercises the SQL Case over provider_call_data.
    run_test.agent_definition.provider = ""
    run_test.agent_definition.save(update_fields=["provider"])

    legacy_call, modern_call, genuine_livekit_call = calls
    CallExecution.no_workspace_objects.filter(pk=legacy_call.pk).update(
        provider_call_data={
            "livekit": {"twilio": {"sid": "CA_LEGACY_1", "status": "completed"}}
        }
    )
    CallExecution.no_workspace_objects.filter(pk=modern_call.pk).update(
        provider_call_data={"twilio": {"sid": "CA_NEW_2", "status": "completed"}}
    )
    CallExecution.no_workspace_objects.filter(pk=genuine_livekit_call.pk).update(
        provider_call_data={"livekit": {"room_name": "rm-1", "egress_id": "eg-1"}}
    )

    resolved = dict(
        CallExecution.no_workspace_objects.filter(
            id__in=[legacy_call.id, modern_call.id, genuine_livekit_call.id]
        )
        .annotate(effective_provider=_resolved_provider(Value("")))
        .values_list("id", "effective_provider")
    )
    assert resolved[legacy_call.id] == ProviderChoices.TWILIO.value
    assert resolved[modern_call.id] == ProviderChoices.TWILIO.value
    assert resolved[genuine_livekit_call.id] == ProviderChoices.LIVEKIT.value

    # Run-level distinct providers across legacy + modern Twilio calls stay single-valued.
    twilio_providers = set(
        CallExecution.no_workspace_objects.filter(
            id__in=[legacy_call.id, modern_call.id]
        )
        .annotate(effective_provider=_resolved_provider(Value("")))
        .values_list("effective_provider", flat=True)
    )
    assert twilio_providers == {ProviderChoices.TWILIO.value}


@pytest.mark.django_db
def test_scrub_legacy_user_api_keys_keyset_idempotent_and_non_forwarding(
    organization, workspace
):
    _run_test, _test_exec, calls = _voice_run(organization, workspace, calls=3)
    queues = []
    for idx, call in enumerate(calls):
        CallExecution.no_workspace_objects.filter(pk=call.pk).update(
            call_metadata={
                "call_direction": "outbound",
                "user_api_key": f"legacy-key-{idx}",
                "keep_me": f"v-{idx}",
            }
        )
        queues.append(
            CreateCallExecution.objects.create(
                call_execution=call,
                phone_number_id="",
                to_number="+15550000000",
                system_prompt="test prompt",
                voice_settings={},
                metadata={
                    "call_direction": "outbound",
                    "user_api_key": f"legacy-q-key-{idx}",
                    "scenario_name": "Outbound Scenario",
                },
            )
        )

    # Small batch_size exercises multi-page keyset pagination.
    first = scrub_legacy_user_api_keys(batch_size=2)
    assert first["create_call_execution"] >= 3
    assert first["call_execution"] >= 3

    for idx, call in enumerate(calls):
        call.refresh_from_db()
        assert "user_api_key" not in call.call_metadata
        assert call.call_metadata["keep_me"] == f"v-{idx}"
    for q in queues:
        q.refresh_from_db()
        assert "user_api_key" not in q.metadata
        assert q.metadata["scenario_name"] == "Outbound Scenario"

    # Second run is a clean idempotent no-op.
    second = scrub_legacy_user_api_keys(batch_size=2)
    assert second == {"create_call_execution": 0, "call_execution": 0}

    # Static regression check: rerun and outbound queue builders no longer write user_api_key.
    sim_root = Path(__file__).resolve().parents[1]
    assert '"user_api_key":' not in (sim_root / "views" / "run_test.py").read_text()
    assert (
        'metadata["user_api_key"]'
        not in (sim_root / "services" / "test_executor.py").read_text()
    )


# Long, and too random to compress into the row itself.
LONG_VALUES = {
    "eval_outputs": {"config-1": {"output": secrets.token_hex(4000)}},
    "customer_latency_metrics": {"systemMetrics": secrets.token_hex(4000)},
    "provider_call_data": {"vapi": {"id": "c-1", "log": secrets.token_hex(4000)}},
    "ended_reason": secrets.token_hex(4000),
    "call_summary": secrets.token_hex(4000),
}
APPLIES_0186 = [
    (
        SimpleNamespace(
            app_label="simulate", name=migration_preconditions.SCRUB_MIGRATION[1]
        ),
        False,
    )
]


def _out_of_line_values() -> set[int]:
    """The ids of the call table's values that Postgres stores out of line."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT reltoastrelid::regclass::text FROM pg_class "
            "WHERE oid = 'simulate_call_execution'::regclass"
        )
        (toast_table,) = cursor.fetchone()
        cursor.execute(f"SELECT DISTINCT chunk_id FROM {toast_table}")
        return {chunk_id for (chunk_id,) in cursor.fetchall()}


def _call_with_long_values(organization, workspace):
    """A call that still has the old key, and the ids of its long values."""
    _run_test, _test_exec, (call,) = _voice_run(organization, workspace)
    other_values = _out_of_line_values()
    CallExecution.no_workspace_objects.filter(pk=call.pk).update(
        call_metadata={"user_api_key": "legacy-key", "keep_me": "v"},
        evaluation_data=None,
        **LONG_VALUES,
    )
    call.refresh_from_db()
    stored = _out_of_line_values() - other_values
    assert len(stored) >= len(LONG_VALUES)
    return call, stored


@pytest.mark.django_db
def test_scrub_writes_every_long_column_of_a_call_again(organization, workspace):
    """An UPDATE that keeps a long value's stored copy is logged without it, and a
    replication consumer then has no value for that column."""
    call, before = _call_with_long_values(organization, workspace)

    with CaptureQueriesContext(connection) as queries:
        assert scrub_legacy_user_api_keys()["call_execution"] >= 1

    assert not before & _out_of_line_values()
    (update,) = [
        query["sql"]
        for query in queries.captured_queries
        if query["sql"].startswith('UPDATE "simulate_call_execution"')
        # psycopg writes a UUID literal without its hyphens.
        and call.pk.hex in query["sql"]
    ]
    for column in (*LONG_VALUES, "monitor_call_data", "error_message"):
        assert f'"{column}" = ' in update

    call.refresh_from_db()
    assert call.call_metadata == {"keep_me": "v"}
    for name, value in LONG_VALUES.items():
        assert getattr(call, name) == value
    assert CallExecution.no_workspace_objects.filter(
        pk=call.pk, evaluation_data__isnull=True, error_message__isnull=True
    ).exists()


@pytest.mark.django_db
def test_scrub_names_only_columns_the_table_already_has(monkeypatch):
    # migrate starts it before the migrations of its own release.
    monkeypatch.setattr(
        connection.introspection,
        "get_table_description",
        lambda _cursor, _table: [
            SimpleNamespace(name=name)
            for name in ("id", "call_metadata", "eval_outputs", "duration_seconds")
        ],
    )

    assert set(_long_columns_rewritten(CallExecution, "call_metadata")) == {
        "eval_outputs"
    }


@pytest.mark.django_db
def test_migrate_scrubs_the_calls_before_0186(organization, workspace):
    """0186 finds no call to change, and every long value was written again."""
    call, before = _call_with_long_values(organization, workspace)
    updated_at = call.updated_at

    migration_preconditions.scrub_calls_before_0186(
        sender=None, using="default", plan=APPLIES_0186
    )

    assert not before & _out_of_line_values()
    assert not CallExecution._base_manager.filter(
        call_metadata__has_key="user_api_key"
    ).exists()
    call.refresh_from_db()
    assert call.call_metadata == {"keep_me": "v"}
    assert call.updated_at == updated_at
    for name, value in LONG_VALUES.items():
        assert getattr(call, name) == value


@pytest.mark.django_db
@pytest.mark.parametrize(
    "plan",
    [
        None,
        [],
        [(SimpleNamespace(app_label="simulate", name="0187_other"), False)],
        [(APPLIES_0186[0][0], True)],  # unapplying 0186
    ],
)
def test_migrate_leaves_the_calls_alone_without_0186(organization, workspace, plan):
    call, before = _call_with_long_values(organization, workspace)

    migration_preconditions.scrub_calls_before_0186(
        sender=None, using="default", plan=plan
    )

    assert before <= _out_of_line_values()
    call.refresh_from_db()
    assert "user_api_key" in call.call_metadata


def test_migrate_starts_on_a_new_database_without_the_calls_table(monkeypatch):
    fresh = SimpleNamespace(
        vendor="postgresql",
        introspection=SimpleNamespace(table_names=lambda: ["django_migrations"]),
    )
    monkeypatch.setattr(migration_preconditions, "connections", {"default": fresh})

    migration_preconditions.scrub_calls_before_0186(
        sender=None, using="default", plan=APPLIES_0186
    )


def test_the_scrub_is_connected_to_the_simulate_app():
    sender = apps.get_app_config("simulate")
    keys = [key for key, *_ in pre_migrate.receivers]
    assert ("simulate_scrub_calls_before_0186", id(sender)) in keys


def test_the_scrub_command_starts_in_the_operator_one_shot_only(monkeypatch):
    monkeypatch.setattr("model_hub.apps.is_cloud_env", lambda: False)
    monkeypatch.setenv("ENV_TYPE", "production")
    monkeypatch.setenv("NO_STARTUP_DB_MUTATIONS", "true")
    monkeypatch.setenv("SERVICE_TYPE", "backend")
    monkeypatch.setenv("STARTUP_DB_MUTATION_MODE", "disabled")
    monkeypatch.setattr(sys, "argv", ["manage.py", "scrub_call_metadata_keys"])
    config = ModelHubConfig("model_hub", sys.modules["model_hub"])

    with pytest.raises(RuntimeError, match="^scrub_call_metadata_keys is disabled"):
        config.ready()

    monkeypatch.setenv("SERVICE_TYPE", "bootstrap")
    monkeypatch.setenv("STARTUP_DB_MUTATION_MODE", "operator")
    config.ready()
