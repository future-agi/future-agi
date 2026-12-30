"""Regression tests for OME-1870, OME-1871, OME-1872, and OME-1878 on #8879."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIClient, APIRequestFactory

from accounts.authentication import generate_encrypted_message
from accounts.models.auth_token import SOS_ORIGIN, AuthToken, AuthTokenType
from accounts.services.sos_service import start_sos_session
from omega_hub.api.base import check_hub_request
from omega_hub.api.me_views import TokensView
from omega_hub.api.public_views import VersionCastView, VersionFileView
from omega_hub.errors import HubError
from omega_hub.models import HubToken
from omega_hub.permissions import can_act_for_publisher, is_maintainer, org_level
from omega_hub.services import demo_excerpt, erasure, notify, publishers


@pytest.mark.unit
def test_ome1870_bound_session_blocks_cross_org_publisher_and_maintainer():
    user = SimpleNamespace(pk="u-1", is_active=True)
    pub_a = SimpleNamespace(
        kind="organization", owner_org_id="org-a", owner_user_id=None
    )
    pub_b = SimpleNamespace(
        kind="organization", owner_org_id="org-b", owner_user_id=None
    )
    pub_personal = SimpleNamespace(kind="user", owner_org_id=None, owner_user_id="u-1")

    fake_membership = SimpleNamespace(level_or_legacy=100)
    with patch(
        "accounts.models.organization_membership.OrganizationMembership.no_workspace_objects.filter"
    ) as mock_filter:
        mock_filter.return_value.first.return_value = fake_membership

        # Independent session (bound_org_id=None) can act on both org-a and org-b.
        assert org_level(user, "org-b", bound_org_id=None) == 100
        assert can_act_for_publisher(user, pub_b, bound_org_id=None) is True
        assert can_act_for_publisher(user, pub_personal, bound_org_id=None) is True

        # SAML session bound to org-a can act on org-a, NEVER on org-b or personal.
        assert org_level(user, "org-a", bound_org_id="org-a") == 100
        assert org_level(user, "org-b", bound_org_id="org-a") == 0
        assert can_act_for_publisher(user, pub_a, bound_org_id="org-a") is True
        assert can_act_for_publisher(user, pub_b, bound_org_id="org-a") is False
        assert can_act_for_publisher(user, pub_personal, bound_org_id="org-a") is False

    # Maintainer grant via org-b must not apply to a session bound to org-a.
    with (
        patch("omega_hub.permissions.conf.maintainer_org_id", return_value="org-b"),
        patch("omega_hub.permissions.has_explicit_grant", return_value=True),
        patch(
            "accounts.models.organization_membership.OrganizationMembership.no_workspace_objects.filter"
        ) as mock_filter,
    ):
        mock_filter.return_value.first.return_value = fake_membership
        assert is_maintainer(user, bound_org_id=None) is True
        assert is_maintainer(user, bound_org_id="org-a") is False


@pytest.mark.unit
def test_ome1871_update_profile_locks_row_and_saves_only_profile_update_fields():
    """Concurrent moderation (suspended_at/verified) cannot be overwritten by update_profile."""
    stale_pub = SimpleNamespace(
        pk="pub-1",
        handle="acme",
        display_name="Old Name",
        bio="Old bio",
        suspended_at=None,
        verified=False,
    )
    locked_pub = MagicMock()
    locked_pub.pk = "pub-1"
    locked_pub.handle = "acme"
    locked_pub.suspended_at = timezone.now()
    locked_pub.verified = True

    with (
        patch(
            "omega_hub.services.publishers.Publisher.objects.select_for_update"
        ) as mock_sfu,
        patch("omega_hub.services.publishers.can_act_for_publisher", return_value=True),
        patch("omega_hub.services.publishers.audit.record"),
        patch(
            "omega_hub.services.publishers.cache_keys.invalidate_listing"
        ) as mock_renew,
    ):
        mock_sfu.return_value.get.return_value = locked_pub
        result = publishers.update_profile.__wrapped__(
            SimpleNamespace(pk="u-1"),
            stale_pub,
            {"bio": "New bio"},
        )

    assert result is locked_pub
    mock_renew.assert_called_once_with()
    locked_pub.save.assert_called_once_with(update_fields=["bio", "updated_at"])
    assert locked_pub.suspended_at is not None
    assert locked_pub.verified is True


@pytest.mark.unit
def test_ome1872_version_file_and_cast_send_no_store_not_public_immutable():
    fake_version = SimpleNamespace(
        bundle_key="bundles/test.tar.gz",
        cast_key="casts/test.cast",
    )
    req = APIRequestFactory().get("/omega-hub/v1/test")

    with (
        patch("omega_hub.api.public_views.public_version", return_value=fake_version),
        patch("omega_hub.api.public_views.storage.read_bytes", return_value=b"hello"),
        patch(
            "omega_hub.api.public_views.bundles.read_canonical",
            return_value={"README.md": b"hello"},
        ),
        patch(
            "omega_hub.api.public_views.bundles.file_bytes",
            return_value=b"hello",
        ),
    ):
        resp_file = VersionFileView().get(req, "acme", "agent", "1.0.0", "README.md")
        resp_cast = VersionCastView().get(req, "acme", "agent", "1.0.0")

    for resp in (resp_file, resp_cast):
        cc = resp["Cache-Control"].lower()
        assert "no-store" in cc
        assert "public" not in cc
        assert "immutable" not in cc


@pytest.mark.django_db
def test_ome1878_rollout_fails_closed_when_unadmitted_and_when_rollout_absent(settings):
    import importlib
    import sys

    from omega_rollout.models import ProductRollout

    ProductRollout.objects.all().delete()
    settings.OMEGA_HUB_ALLOW_WITHOUT_ROLLOUT = False
    req = APIRequestFactory().get("/omega-hub/v1/entries")

    # With omega_rollout present and no admission rows, Hub fails closed with 404.
    from omega_rollout.enforce import ProductUnavailable

    with pytest.raises(ProductUnavailable) as exc_hub:
        check_hub_request(req, None)
    assert exc_hub.value.status_code == 404

    # When omega_rollout.hub_gate is absent, the fallback stub also fails closed with 404
    # and matches the (view, request=None) signature.
    with patch.dict(sys.modules, {"omega_rollout.hub_gate": None}):
        import omega_hub.api.base as base_mod

        importlib.reload(base_mod)
        try:
            with pytest.raises(HubError) as fallback_hub:
                base_mod.check_hub_request(req, None)
            assert fallback_hub.value.status == 404
            with pytest.raises(HubError) as fallback_chk:
                base_mod.check_checker_request(None, req)
            assert fallback_chk.value.status == 404
        finally:
            pass
    importlib.reload(base_mod)

    # Demo excerpt fails closed when credential_scrub is unavailable.
    with patch.object(demo_excerpt, "credential_scrub", None):
        assert demo_excerpt.for_version(SimpleNamespace(pk="v1", cast_key="k")) is None


@pytest.mark.unit
def test_ome1878_tokens_view_refuses_support_and_saml_sessions(settings):
    settings.OMEGA_HUB_ALLOW_WITHOUT_ROLLOUT = True
    view = TokensView()
    req_saml = APIRequestFactory().post("/omega-hub/v1/tokens", {}, format="json")
    req_saml.user = SimpleNamespace(pk="u-1", is_authenticated=True)
    req_saml.auth_scope = "org-a"
    with pytest.raises(PermissionDenied):
        view.post(req_saml)

    req_support = APIRequestFactory().post("/omega-hub/v1/tokens", {}, format="json")
    req_support.user = SimpleNamespace(pk="u-1", is_authenticated=True)
    req_support.auth_scope = None
    with (
        patch("accounts.authentication.is_support_session", return_value=True),
        pytest.raises(PermissionDenied),
    ):
        view.post(req_support)


@pytest.mark.unit
def test_ome1878_avatar_erasure_purges_both_extensions():
    pub = SimpleNamespace(pk="pub-99", avatar_key="avatars/pub-99.png")
    fake_store = MagicMock()
    callbacks = []

    with (
        patch("omega_hub.services.storage.get_store", return_value=fake_store),
        patch(
            "omega_hub.services.erasure.transaction.on_commit",
            side_effect=lambda fn, using=None: callbacks.append(fn),
        ),
    ):
        erasure.forget_avatars([pub], using="default")
        assert len(callbacks) == 1
        callbacks[0]()

    purged = {call.args[0] for call in fake_store.purge.call_args_list}
    assert "avatars/pub-99.png" in purged
    assert "avatars/pub-99.jpg" in purged
    fake_store.delete.assert_not_called()


@pytest.mark.unit
def test_ome1878_check_error_sends_separate_submitter_and_maintainer_emails():
    sub = SimpleNamespace(
        pk="sub-1",
        publisher=SimpleNamespace(handle="acme"),
        name="demo",
        hint_name="demo",
        version="1.0.0",
        hint_version="1.0.0",
        submitted_by_id="u-sub",
        submitted_by=SimpleNamespace(email="submitter@example.com"),
    )
    sent = []

    with (
        patch(
            "omega_hub.services.notify.maintainer_emails",
            return_value=["maint1@example.com", "maint2@example.com"],
        ),
        patch(
            "omega_hub.services.notify._send",
            side_effect=lambda tpl, recips, ctx: sent.append((tpl, list(recips))),
        ),
    ):
        notify.check_error(sub)

    assert len(sent) == 2
    assert sent[0] == ("check_error", ["submitter@example.com"])
    assert set(sent[1][1]) == {"maint1@example.com", "maint2@example.com"}
    assert "maint1@example.com" not in sent[0][1]


@pytest.mark.django_db
def test_hub_tokens_refuse_a_real_support_session_and_leave_no_row(world):
    support = APIClient()
    access = start_sos_session(world.carol.user, source="test")["access"]
    support.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(world.carol.organization.id),
        HTTP_X_WORKSPACE_ID=str(world.carol.workspace.id),
    )
    initial_count = HubToken.objects.filter(user=world.carol.user).count()

    refused = support.post(
        "/omega-hub/v1/me/tokens",
        {"publisher": world.c_pub.handle, "name": "support", "days": 365},
        format="json",
    )

    assert refused.status_code == 403, refused.content
    assert refused.data["error"]["code"] == "support_session"
    assert HubToken.objects.filter(user=world.carol.user).count() == initial_count

    allowed = world.c.post(
        "/omega-hub/v1/me/tokens",
        {"publisher": world.c_pub.handle, "name": "publisher", "days": 1},
        format="json",
    )
    assert allowed.status_code == 201, allowed.content


@pytest.mark.django_db
def test_hub_maintainer_write_refuses_a_real_support_session(world):
    from omega_hub.models import BlockedDigest

    support = APIClient()
    sos_row = AuthToken.no_workspace_objects.create(
        user=world.maint_a.user,
        auth_type=AuthTokenType.ACCESS.value,
        auth_origin=SOS_ORIGIN,
        last_used_at=timezone.now(),
        is_active=True,
    )
    support_access = generate_encrypted_message(
        {"user_id": str(world.maint_a.user.pk), "id": str(sos_row.pk)}
    )
    support.credentials(
        HTTP_AUTHORIZATION=f"Bearer {support_access}",
        HTTP_X_ORGANIZATION_ID=str(world.maint_a.organization.id),
        HTTP_X_WORKSPACE_ID=str(world.maint_a.workspace.id),
    )
    payload = {
        "digest": "sha256:" + "a" * 64,
        "category": "security issue",
        "note": "support-session guard",
    }
    initial_count = BlockedDigest.objects.count()

    refused = support.post("/omega-hub/v1/review/blocklist", payload, format="json")

    assert refused.status_code == 403, refused.content
    assert refused.data["error"]["code"] == "support_session"
    assert BlockedDigest.objects.count() == initial_count

    allowed = world.a.post("/omega-hub/v1/review/blocklist", payload, format="json")
    assert allowed.status_code == 201, allowed.content


@pytest.mark.django_db
def test_ensure_checker_presence_table_recovers_missing_table():
    from django.db import DEFAULT_DB_ALIAS, connection
    from django.utils import timezone

    from omega_hub.models import CheckerPresence
    from omega_hub.services.schema_transition import ensure_checker_presence_table

    # Simulate a database that applied pre-squash release migrations 0001-0005 without CheckerPresence.
    with connection.schema_editor() as editor:
        editor.delete_model(CheckerPresence)
    assert CheckerPresence._meta.db_table not in connection.introspection.table_names()

    assert ensure_checker_presence_table(using=DEFAULT_DB_ALIAS) is True
    assert CheckerPresence._meta.db_table in connection.introspection.table_names()
    # Second call is a safe idempotent no-op.
    assert ensure_checker_presence_table(using=DEFAULT_DB_ALIAS) is False

    row, _ = CheckerPresence.objects.update_or_create(
        checker_id="checker-upgrade-1",
        defaults={"last_seen_at": timezone.now()},
    )
    assert row.checker_id == "checker-upgrade-1"
