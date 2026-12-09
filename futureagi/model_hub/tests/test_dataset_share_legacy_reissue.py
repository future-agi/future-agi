"""Legacy pre-versioning public dataset share link listing and 1-click reissue."""

import inspect
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from model_hub.services import dataset_public_links
from tracer.views.shared_link import SharedLinkViewSet


def _make_legacy_link(
    *,
    pk="link-legacy-1",
    resource_id="ds-1",
    access_type="public",
    is_active=True,
    expires_at=None,
    workspace_id="ws-1",
    created_at=None,
):
    now = created_at or datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
    return SimpleNamespace(
        pk=pk,
        id=pk,
        resource_type="dataset",
        resource_id=resource_id,
        access_type=access_type,
        is_active=is_active,
        expires_at=expires_at,
        workspace_id=workspace_id,
        created_at=now,
        updated_at=now,
        revoked_at=None,
        created_by=SimpleNamespace(
            pk="u-1", id="u-1", name="Admin", email="a@example.com"
        ),
        save=MagicMock(),
    )


def test_legacy_wire_handles_null_expiry_and_emits_ui_safe_fields():
    link = _make_legacy_link(expires_at=None, is_active=True)
    dataset = SimpleNamespace(pk="ds-1", name="Eval Set")
    policy = {"max_days": 30, "default_expiry_days": 7, "public_links": True}

    wire = dataset_public_links.legacy_wire(link, dataset, policy)

    assert wire["legacy"] is True
    assert wire["reissuable"] is True
    assert wire["opens"] is False
    assert wire["access_type"] == "public"
    assert wire["include"] == {"rows": True, "experiments": False, "feedback": False}
    assert wire["views"] == 0
    assert wire["url_path"] == ""
    assert wire["expires_in_days"] == 30
    assert wire["expires_at"] == (link.created_at + timedelta(days=30)).isoformat()


def test_legacy_wire_caps_expiry_at_workspace_max_days():
    created = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
    link = _make_legacy_link(
        created_at=created,
        expires_at=created + timedelta(days=90),
        is_active=True,
    )
    dataset = SimpleNamespace(pk="ds-1", name="Eval Set")
    policy = {"max_days": 14, "default_expiry_days": 7, "public_links": True}

    wire = dataset_public_links.legacy_wire(link, dataset, policy)

    assert wire["expires_at"] == (created + timedelta(days=14)).isoformat()
    assert wire["expires_in_days"] == 14


def test_listing_filters_legacy_query_to_public_access_type():
    dataset = SimpleNamespace(pk="ds-1", name="Eval Set")
    workspace = SimpleNamespace(pk="ws-1", organization="org-1", name="Default")
    policy = {
        "can_edit": True,
        "public_links": True,
        "max_days": 30,
        "default_expiry_days": 7,
    }
    request = SimpleNamespace(query_params={"resource_id": "ds-1"})

    filter_calls = []

    class FakeQS:
        def filter(self, **kwargs):
            filter_calls.append(kwargs)
            return self

        def exclude(self, **kwargs):
            return self

        def select_related(self, *args):
            return self

        def order_by(self, *args):
            return []

    with (
        patch.object(dataset_public_links, "_scope", return_value=(dataset, workspace)),
        patch.object(dataset_public_links.sharing, "policy_view", return_value=policy),
        patch.object(
            dataset_public_links.DatasetPublicLink.objects, "filter", return_value=[]
        ),
        patch.object(
            dataset_public_links.SharedLink.no_workspace_objects,
            "filter",
            side_effect=lambda **kw: (filter_calls.append(kw), FakeQS())[1],
        ),
    ):
        resp = dataset_public_links.listing(request)

    assert resp.status_code == 200
    assert len(filter_calls) >= 2
    legacy_filter = filter_calls[1]
    assert legacy_filter.get("access_type") == "public"


def test_reissue_refuses_restricted_legacy_link():
    dataset = SimpleNamespace(pk="ds-1", name="Eval Set")
    workspace = SimpleNamespace(pk="ws-1", organization="org-1", name="Default")
    link = _make_legacy_link(access_type="restricted", is_active=True, workspace_id="ws-1")
    request = SimpleNamespace(user=SimpleNamespace(pk="u-1"))

    with (
        patch.object(dataset_public_links, "_scope", return_value=(dataset, workspace)),
        patch.object(dataset_public_links.sharing, "admin", return_value=True),
    ):
        resp = dataset_public_links.reissue(request, link)

    assert resp.status_code == 400
    link.save.assert_not_called()


def test_reissue_refuses_cross_workspace_legacy_link():
    dataset = SimpleNamespace(pk="ds-1", name="Eval Set")
    workspace = SimpleNamespace(pk="ws-1", organization="org-1", name="Default")
    link = _make_legacy_link(access_type="public", is_active=True, workspace_id="ws-other")
    request = SimpleNamespace(user=SimpleNamespace(pk="u-1"))

    with (
        patch.object(dataset_public_links, "_scope", return_value=(dataset, workspace)),
        patch.object(dataset_public_links.sharing, "admin", return_value=True),
    ):
        resp = dataset_public_links.reissue(request, link)

    assert resp.status_code == 404
    link.save.assert_not_called()


def test_reissue_issues_frozen_public_link_and_deactivates_legacy_link():
    dataset = SimpleNamespace(pk="ds-1", name="Eval Set")
    workspace = SimpleNamespace(pk="ws-1", organization="org-1", name="Default")
    link = _make_legacy_link(access_type="public", is_active=True, workspace_id="ws-1")
    request = SimpleNamespace(user=SimpleNamespace(pk="u-1"))
    policy = {"public_links": True, "default_expiry_days": 7, "max_days": 30}
    issued = {"id": "link-new-1", "url_path": "/shared/tok-new", "opens": True}

    exists_qs = MagicMock()
    exists_qs.exists.return_value = False

    with (
        patch.object(dataset_public_links, "_scope", return_value=(dataset, workspace)),
        patch.object(dataset_public_links.sharing, "admin", return_value=True),
        patch.object(
            dataset_public_links.DatasetPublicLink.objects,
            "filter",
            return_value=exists_qs,
        ),
        patch.object(dataset_public_links.sharing, "policy_view", return_value=policy),
        patch.object(dataset_public_links, "_issue", return_value=issued) as mock_issue,
        patch.object(dataset_public_links.sharing, "audit") as mock_audit,
        patch.object(dataset_public_links.transaction, "atomic"),
    ):
        resp = dataset_public_links.reissue(request, link)

    assert resp.status_code == 201
    assert resp.data == {"status": True, "result": issued}
    assert link.is_active is False
    link.save.assert_called_once_with(update_fields=["is_active"])
    mock_issue.assert_called_once_with(
        request,
        dataset,
        workspace,
        policy,
        {
            "version": "frozen",
            "include": {"rows": True, "experiments": False, "feedback": False},
            "expires_in_days": 7,
        },
    )
    mock_audit.assert_called_once()


def test_shared_link_viewset_reissue_locks_inside_atomic_transaction():
    assert hasattr(SharedLinkViewSet, "reissue")
    src_qs = inspect.getsource(SharedLinkViewSet.get_queryset)
    assert '"reissue"' in src_qs or "'reissue'" in src_qs
    src_action = inspect.getsource(SharedLinkViewSet.reissue)
    assert "@transaction.atomic" in src_action
