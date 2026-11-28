"""Shared pytest fixtures for PostHog identity tests.

Import the underscored function; pytest registers it as
``posthog_legacy_snapshot``, so test arguments do not shadow the import.
"""

from datetime import UTC, datetime, timedelta

import pytest


@pytest.fixture(name="posthog_legacy_snapshot")
def _posthog_legacy_snapshot(monkeypatch):
    """Make the given users predate the email-alias cutover; later accounts do not.

    With no users, the cutover moves to the past so no account is aliased.
    """

    def install(*users):
        now = datetime.now(UTC)
        for user in users:
            if getattr(user, "created_at", None) is None:
                user.created_at = now - timedelta(days=1)
        cutover = (
            max(user.created_at for user in users) + timedelta(microseconds=1)
            if users
            else datetime(2000, 1, 1, tzinfo=UTC)
        )
        monkeypatch.setenv("POSTHOG_EMAIL_ALIAS_CUTOVER", cutover.isoformat())
        return cutover

    return install
