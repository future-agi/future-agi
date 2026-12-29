"""Regression coverage for rolling-deploy NOT NULL db_default columns.

Pins every model field and PostgreSQL DEFAULT clause added for rolling deploys
and rollbacks across agentcc (0031), falcon_ai (0011), and simulate (0172/0173),
and verifies raw SQL INSERTs omitting those columns succeed.
"""

from __future__ import annotations

import uuid

import pytest
from django.db import connection
from django.utils import timezone

from accounts.models.organization import Organization
from agentcc.models.api_key import AgentccAPIKey
from ee.falcon_ai.models import MCPConnector
from simulate.models.rl_evaluation import RlEvaluation
from simulate.models.rl_session import RlSession

DB_DEFAULT_FIELDS = [
    (AgentccAPIKey, "metadata_enforcement", "off", "'off'"),
    (MCPConnector, "credential_generation", 0, "0"),
    (RlEvaluation, "auto_started", False, "false"),
    (RlSession, "checkpoint", "", "''"),
    (RlSession, "first_message", "", "''"),
    (RlSession, "log_error_count", 0, "0"),
    (RlSession, "log_key", "", "''"),
    (RlSession, "log_truncated", False, "false"),
    (RlSession, "moves_truncated", False, "false"),
    (RlSession, "speech_tool", "", "''"),
]


def _column_info(table: str, column: str):
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_default, is_nullable FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = %s "
            "AND column_name = %s",
            [table, column],
        )
        return cursor.fetchone()


@pytest.mark.parametrize(
    "model, field_name, expected_default, _expected_sql", DB_DEFAULT_FIELDS
)
def test_rolling_deploy_models_declare_db_default(
    model, field_name, expected_default, _expected_sql
):
    field = model._meta.get_field(field_name)
    assert field.default == expected_default
    assert field.db_default == expected_default


@pytest.mark.django_db
@pytest.mark.parametrize(
    "model, field_name, _expected_default, expected_sql", DB_DEFAULT_FIELDS
)
def test_rolling_deploy_postgres_columns_have_defaults(
    model, field_name, _expected_default, expected_sql
):
    field = model._meta.get_field(field_name)
    col_default, is_nullable = _column_info(model._meta.db_table, field.column)
    assert is_nullable == "NO"
    assert col_default is not None
    assert col_default.split("::")[0] == expected_sql


@pytest.mark.django_db
def test_raw_insert_omitting_metadata_enforcement_uses_db_default():
    org = Organization.objects.create(name=f"Default Org {uuid.uuid4().hex[:8]}")
    row_id = uuid.uuid4()
    now = timezone.now()
    table = connection.ops.quote_name(AgentccAPIKey._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(
            f"INSERT INTO {table} "
            "(id, created_at, updated_at, deleted, gateway_key_id, key_prefix, "
            "key_hash, name, owner, status, allowed_models, allowed_providers, "
            "metadata, organization_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            [
                row_id,
                now,
                now,
                False,
                f"gw_{uuid.uuid4().hex[:12]}",
                "sk-test",
                f"hash_{uuid.uuid4().hex}",
                "pre-rollout-insert",
                "owner",
                "active",
                "[]",
                "[]",
                "{}",
                org.pk,
            ],
        )
    obj = AgentccAPIKey.objects.get(pk=row_id)
    assert obj.metadata_enforcement == "off"
