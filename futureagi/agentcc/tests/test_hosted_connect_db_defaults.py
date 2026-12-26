"""The hosted connect browser-proof columns carry database defaults.

The previous release inserts connect link rows and settings rows without the
columns added later (``proof_hash``, ``return_url``, ``return_origins``). While
that code serves, during a deploy or a rollback, those INSERTs must still
succeed, so each column needs a database default and not only a Python one.
The INSERTs below are raw SQL on purpose: they bypass model defaults the way
the older code's statements do. Column lists come from the models.
"""

import uuid

import pytest
from django.db import connection
from django.utils import timezone

from accounts.models import Organization
from agentcc.models.hosted_connect import (
    AgentccEndUser,
    AgentccEndUserConnectLink,
    AgentccHostedConnectSettings,
)

pytestmark = pytest.mark.django_db

# Columns that only later releases know about; the older code omits them.
NEWER_LINK_COLUMNS = {"proof_hash", "proof_expires_at", "proof_spent_at", "return_url"}
NEWER_SETTINGS_COLUMNS = {"return_origins"}


def _columns(model, omitted):
    return [
        field.column
        for field in model._meta.concrete_fields
        if field.column not in omitted
    ]


def _insert(model, omitted, values):
    columns = _columns(model, omitted)
    quoted = ", ".join(connection.ops.quote_name(c) for c in columns)
    marks = ", ".join(["%s"] * len(columns))
    sql = (
        f"INSERT INTO {connection.ops.quote_name(model._meta.db_table)} "
        f"({quoted}) VALUES ({marks})"
    )
    with connection.cursor() as cursor:
        cursor.execute(sql, [values[c] for c in columns])


@pytest.fixture
def organization():
    return Organization.objects.create(name="Defaults Org")


def test_link_insert_without_proof_columns_stores_empty_strings(organization):
    end_user = AgentccEndUser.objects.create(
        organization=organization, external_user_id="user-1"
    )
    link_id = uuid.uuid4()
    now = timezone.now()
    values = {
        "id": link_id,
        "organization_id": organization.pk,
        "end_user_id": end_user.pk,
        "server_id": "server-1",
        "success_redirect_uri": "",
        "expires_at": now,
        "used_at": None,
        "browser_hash": "",
        "confirmed_at": None,
        "completed_at": None,
        "created_at": now,
    }
    assert set(_columns(AgentccEndUserConnectLink, NEWER_LINK_COLUMNS)) == set(values)

    _insert(AgentccEndUserConnectLink, NEWER_LINK_COLUMNS, values)

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT proof_hash, return_url, proof_expires_at, proof_spent_at "
            "FROM agentcc_end_user_connect_link WHERE id = %s",
            [link_id],
        )
        assert cursor.fetchone() == ("", "", None, None)


def test_settings_insert_without_return_origins_stores_empty_array(organization):
    values = {
        "id": 1,
        "organization_id": organization.pk,
        "success_redirect_uris": "[]",
        "updated_at": timezone.now(),
    }
    assert set(_columns(AgentccHostedConnectSettings, NEWER_SETTINGS_COLUMNS)) == set(
        values
    )

    _insert(AgentccHostedConnectSettings, NEWER_SETTINGS_COLUMNS, values)

    settings_row = AgentccHostedConnectSettings.objects.get(organization=organization)
    assert settings_row.return_origins == []
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT return_origins::text FROM agentcc_hosted_connect_settings "
            "WHERE organization_id = %s",
            [organization.pk],
        )
        assert cursor.fetchone() == ("[]",)
