"""``revoke_keys_on_commit`` evicts the selected keys once the surrounding
transaction commits, optionally disabling the enabled ones first."""

import uuid
from unittest.mock import patch

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext

from accounts import key_cache
from accounts.models.user import OrgApiKey
from accounts.signals.membership_signals import schedule_virtual_bundle_group_resync
from accounts.tests.test_removed_member_key_paths import (
    _make_org_and_ws,
    _make_owner,
)

pytestmark = pytest.mark.django_db


def _make_key(org, ws, owner, *, enabled=True) -> OrgApiKey:
    return OrgApiKey.no_workspace_objects.create(
        name=f"key-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=ws,
        user=owner,
        type="user",
        enabled=enabled,
    )


def _keys_of(owner, ws):
    return OrgApiKey.no_workspace_objects.filter(user=owner, workspace=ws)


def _published_api_keys(publish) -> set[str]:
    return {pair[0] for pair in publish.call_args.args[0]}


def test_disable_turns_off_enabled_keys_and_publishes_only_those(
    django_capture_on_commit_callbacks,
):
    org, ws = _make_org_and_ws("RevokeOn")
    owner = _make_owner(org, ws)
    live = [_make_key(org, ws, owner), _make_key(org, ws, owner)]
    already_off = _make_key(org, ws, owner, enabled=False)

    with patch("accounts.key_cache.publish_key_revocations") as publish:
        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            updated = key_cache.revoke_keys_on_commit(_keys_of(owner, ws), disable=True)
            publish.assert_not_called()

    assert updated == 2
    assert len(callbacks) == 1
    publish.assert_called_once()
    assert _published_api_keys(publish) == {key.api_key for key in live}
    for key in (*live, already_off):
        key.refresh_from_db()
        assert key.enabled is False


def test_disable_updates_exactly_the_keys_it_publishes(
    django_capture_on_commit_callbacks,
):
    """The keys turned off are the ones read as enabled, by primary key. A key
    enabled between that read and the update is left on and not published."""
    org, ws = _make_org_and_ws("RevokeExact")
    owner = _make_owner(org, ws)
    live = _make_key(org, ws, owner)
    enabled_later = _make_key(org, ws, owner, enabled=False)
    queryset_class = type(OrgApiKey._base_manager.get_queryset())
    real_update = queryset_class.update
    updates: list[dict[str, object]] = []

    def enable_then_update(queryset, **values):
        if queryset.model is OrgApiKey:
            updates.append(values)
            later = OrgApiKey._base_manager.filter(pk=enabled_later.pk)
            real_update(later, enabled=True)
        return real_update(queryset, **values)

    with patch("accounts.key_cache.publish_key_revocations") as publish:
        with django_capture_on_commit_callbacks(execute=True):
            with patch.object(queryset_class, "update", enable_then_update):
                updated = key_cache.revoke_keys_on_commit(
                    _keys_of(owner, ws), disable=True
                )

    assert updates == [{"enabled": False}]
    assert updated == 1
    publish.assert_called_once()
    assert _published_api_keys(publish) == {live.api_key}
    live.refresh_from_db()
    enabled_later.refresh_from_db()
    assert live.enabled is False
    assert enabled_later.enabled is True


def test_disable_locks_the_keys_that_are_already_off_too():
    """One locking read covers every selected key, whatever its state, so no
    key in the selection changes state before the update."""
    org, ws = _make_org_and_ws("RevokeLock")
    owner = _make_owner(org, ws)
    _make_key(org, ws, owner)
    _make_key(org, ws, owner, enabled=False)

    with transaction.atomic(), CaptureQueriesContext(connection) as queries:
        key_cache.revoke_keys_on_commit(_keys_of(owner, ws), disable=True)

    locking = [q["sql"] for q in queries if "FOR UPDATE" in q["sql"]]
    assert len(locking) == 1
    assert '"enabled"' not in locking[0].split(" WHERE ", 1)[1]


@pytest.mark.django_db(transaction=True)
def test_eviction_runs_when_an_earlier_group_resync_fails():
    """On a real commit, a group resync that raises does not stop the key
    eviction registered after it."""
    org, ws = _make_org_and_ws("RevokeAfterResync")
    owner = _make_owner(org, ws)
    key = _make_key(org, ws, owner)

    with (
        patch(
            "agentcc.services.connector_virtual_bundles.sync_virtual_bundle_group_access",
            side_effect=RuntimeError("gateway sync unavailable"),
        ) as resync,
        patch("accounts.key_cache.publish_key_revocations") as publish,
    ):
        with transaction.atomic():
            schedule_virtual_bundle_group_resync(org.id, workspace_ids=[ws.id])
            key_cache.revoke_keys_on_commit(_keys_of(owner, ws), disable=True)
            publish.assert_not_called()

    resync.assert_called_once_with(org_id=str(org.id), workspace_ids=(str(ws.id),))
    publish.assert_called_once()
    assert _published_api_keys(publish) == {key.api_key}


def test_publish_only_leaves_every_key_as_it_was(django_capture_on_commit_callbacks):
    org, ws = _make_org_and_ws("RevokeOff")
    owner = _make_owner(org, ws)
    live = _make_key(org, ws, owner)
    already_off = _make_key(org, ws, owner, enabled=False)

    with patch("accounts.key_cache.publish_key_revocations") as publish:
        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            updated = key_cache.revoke_keys_on_commit(
                _keys_of(owner, ws), disable=False
            )
            publish.assert_not_called()

    assert updated == 0
    assert len(callbacks) == 1
    publish.assert_called_once()
    assert _published_api_keys(publish) == {live.api_key, already_off.api_key}
    live.refresh_from_db()
    already_off.refresh_from_db()
    assert live.enabled is True
    assert already_off.enabled is False


def test_disable_with_only_disabled_keys_publishes_nothing(
    django_capture_on_commit_callbacks,
):
    org, ws = _make_org_and_ws("RevokeNone")
    owner = _make_owner(org, ws)
    _make_key(org, ws, owner, enabled=False)

    with patch("accounts.key_cache.publish_key_revocations") as publish:
        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            updated = key_cache.revoke_keys_on_commit(_keys_of(owner, ws), disable=True)

    assert updated == 0
    assert callbacks == []
    publish.assert_not_called()


@pytest.mark.parametrize("disable", [True, False])
def test_rollback_keeps_the_keys_and_publishes_nothing(
    disable, django_capture_on_commit_callbacks
):
    org, ws = _make_org_and_ws("RevokeRollback")
    owner = _make_owner(org, ws)
    key = _make_key(org, ws, owner)

    with patch("accounts.key_cache.publish_key_revocations") as publish:
        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            with pytest.raises(RuntimeError, match="rollback"):
                with transaction.atomic():
                    key_cache.revoke_keys_on_commit(
                        _keys_of(owner, ws), disable=disable
                    )
                    raise RuntimeError("rollback")

    assert callbacks == []
    publish.assert_not_called()
    key.refresh_from_db()
    assert key.enabled is True
