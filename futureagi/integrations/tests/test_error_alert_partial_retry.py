"""Regression tests for retrying failed per-admin integration error alerts."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from integrations.models import ConnectionStatus, IntegrationConnection
from integrations.temporal.activities import (
    PENDING_ERROR_ALERT_RECIPIENTS_KEY,
    check_integration_error_alerts,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db(transaction=True)


def _add_admin(organization, email: str) -> User:
    admin = User.objects.create_user(
        email=email,
        password="testpassword123",
        name=email,
        organization=organization,
        organization_role=OrganizationRoles.ADMIN,
    )
    OrganizationMembership.all_objects.create(
        user=admin,
        organization=organization,
        role=OrganizationRoles.ADMIN,
        level=Level.ADMIN,
    )
    return admin


def test_partial_send_failure_retries_only_failed_admin_without_waiting_24h(
    error_connection, organization, user
):
    second_admin = _add_admin(organization, "second-admin@futureagi.com")
    IntegrationConnection.no_workspace_objects.filter(id=error_connection.id).update(
        status=ConnectionStatus.ERROR,
        updated_at=datetime.now(UTC) - timedelta(hours=2),
        last_error_notified_at=None,
        sync_cursor={},
    )

    delivered: list[str] = []
    fail_second_once = {"fail": True}

    def fake_email_helper(_subject, _template, _ctx, to_list, **_kwargs):
        recipient = to_list[0]
        if recipient == second_admin.email and fail_second_once["fail"]:
            fail_second_once["fail"] = False
            raise RuntimeError("transient smtp failure")
        delivered.append(recipient)
        return 1

    with patch("tfc.utils.email.email_helper", side_effect=fake_email_helper):
        # First pass: user succeeds, second_admin fails.
        check_integration_error_alerts()
        error_connection.refresh_from_db()
        assert error_connection.last_error_notified_at is not None
        assert error_connection.sync_cursor.get(PENDING_ERROR_ALERT_RECIPIENTS_KEY) == [
            second_admin.email
        ]
        assert delivered == [user.email]

        # Second pass (within 24h): retries ONLY second_admin, never re-emails user.
        check_integration_error_alerts()
        error_connection.refresh_from_db()
        assert PENDING_ERROR_ALERT_RECIPIENTS_KEY not in (
            error_connection.sync_cursor or {}
        )
        assert delivered == [user.email, second_admin.email]

        # Third pass (still within 24h): nothing left to send.
        check_integration_error_alerts()
        assert delivered == [user.email, second_admin.email]


def test_total_send_failure_releases_stamp_and_retries_all_admins(
    error_connection, organization, user
):
    second_admin = _add_admin(organization, "other-admin@futureagi.com")
    IntegrationConnection.no_workspace_objects.filter(id=error_connection.id).update(
        status=ConnectionStatus.ERROR,
        updated_at=datetime.now(UTC) - timedelta(hours=2),
        last_error_notified_at=None,
        sync_cursor={},
    )

    with patch("tfc.utils.email.email_helper", side_effect=RuntimeError("smtp down")):
        check_integration_error_alerts()

    error_connection.refresh_from_db()
    assert error_connection.last_error_notified_at is None
    assert PENDING_ERROR_ALERT_RECIPIENTS_KEY not in (
        error_connection.sync_cursor or {}
    )

    delivered: list[str] = []

    def ok_email_helper(_subject, _template, _ctx, to_list, **_kwargs):
        delivered.extend(to_list)
        return len(to_list)

    with patch("tfc.utils.email.email_helper", side_effect=ok_email_helper):
        check_integration_error_alerts()

    assert set(delivered) == {user.email, second_admin.email}


def test_alert_retry_and_persist_preserve_concurrent_sync_cursor_watermark(
    error_connection, organization, user
):
    from integrations.temporal import activities

    second_admin = _add_admin(organization, "concurrent-admin@futureagi.com")
    initial_cursor = {
        "request_logs": {
            "id": "t1",
            "created_at": "2026-12-21T00:00:00+00:00",
        },
        PENDING_ERROR_ALERT_RECIPIENTS_KEY: [second_admin.email],
    }
    IntegrationConnection.no_workspace_objects.filter(id=error_connection.id).update(
        status=ConnectionStatus.ERROR,
        updated_at=datetime.now(UTC) - timedelta(hours=2),
        last_error_notified_at=datetime.now(UTC) - timedelta(hours=1),
        sync_cursor=initial_cursor,
    )

    real_reachable = activities._reachable_admin_emails
    committed_t2 = {"done": False}

    def reachable_with_concurrent_export_commit(conn):
        if not committed_t2["done"] and conn.id == error_connection.id:
            committed_t2["done"] = True
            # Simulate an export committing a newer watermark (keeping the pending key)
            # AFTER check_integration_error_alerts loaded conn with t1.
            IntegrationConnection.no_workspace_objects.filter(
                id=error_connection.id
            ).update(
                sync_cursor={
                    "request_logs": {
                        "id": "t2",
                        "created_at": "2026-12-21T00:05:00+00:00",
                    },
                    PENDING_ERROR_ALERT_RECIPIENTS_KEY: [second_admin.email],
                }
            )
        return real_reachable(conn)

    # Case 1: within-24h retry clears the pending key without rolling back t2 -> t1.
    with (
        patch.object(
            activities,
            "_reachable_admin_emails",
            side_effect=reachable_with_concurrent_export_commit,
        ),
        patch("tfc.utils.email.email_helper", return_value=1),
    ):
        check_integration_error_alerts()

    error_connection.refresh_from_db()
    assert PENDING_ERROR_ALERT_RECIPIENTS_KEY not in error_connection.sync_cursor
    assert error_connection.sync_cursor["request_logs"]["id"] == "t2"

    # Case 2: persisting failed recipients preserves a concurrent watermark update (t3).
    IntegrationConnection.no_workspace_objects.filter(id=error_connection.id).update(
        last_error_notified_at=None,
        sync_cursor={
            "request_logs": {
                "id": "t2",
                "created_at": "2026-12-21T00:05:00+00:00",
            }
        },
    )

    def email_with_concurrent_export_t3(_subject, _template, _ctx, to_list, **_kwargs):
        recipient = to_list[0]
        if recipient == second_admin.email:
            IntegrationConnection.no_workspace_objects.filter(
                id=error_connection.id
            ).update(
                sync_cursor={
                    "request_logs": {
                        "id": "t3",
                        "created_at": "2026-12-21T00:10:00+00:00",
                    }
                }
            )
            raise RuntimeError("transient smtp failure")
        return 1

    with patch(
        "tfc.utils.email.email_helper", side_effect=email_with_concurrent_export_t3
    ):
        check_integration_error_alerts()

    error_connection.refresh_from_db()
    assert error_connection.sync_cursor["request_logs"]["id"] == "t3"
    assert error_connection.sync_cursor[PENDING_ERROR_ALERT_RECIPIENTS_KEY] == [
        second_admin.email
    ]


def test_the_connection_page_shows_the_sync_position_without_the_retry_list(
    error_connection, auth_client
):
    position = {"request_logs": {"id": "t1", "created_at": "2026-12-21T00:00:00+00:00"}}
    stored = {
        **position,
        PENDING_ERROR_ALERT_RECIPIENTS_KEY: ["second-admin@futureagi.com"],
    }
    IntegrationConnection.no_workspace_objects.filter(id=error_connection.id).update(
        sync_cursor=stored
    )

    page = auth_client.get(f"/integrations/connections/{error_connection.id}/")

    assert page.status_code == 200
    assert page.json()["result"]["sync_cursor"] == position
    assert "second-admin@futureagi.com" not in page.content.decode()
    # Reading the page keeps the list for the next retry.
    error_connection.refresh_from_db()
    assert error_connection.sync_cursor == stored
