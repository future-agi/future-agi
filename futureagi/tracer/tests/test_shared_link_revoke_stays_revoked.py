"""A revoked shared link stays revoked."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tracer.views.shared_link import SharedLinkViewSet


def _link(**extra):
    base = dict(
        resource_type="dashboard",
        is_active=True,
        revoked_at=None,
        save=MagicMock(),
    )
    base.update(extra)
    return SimpleNamespace(**base)


def _view(link):
    view = SharedLinkViewSet()
    view.get_object = lambda: link
    view._deny_change = lambda *a, **k: None
    return view


def test_revoke_records_revoked_at():
    link = _link()
    response = _view(link).destroy(SimpleNamespace(user=None))
    assert response.status_code == 200
    assert link.is_active is False
    assert link.revoked_at is not None
    link.save.assert_called_once_with(update_fields=["is_active", "revoked_at"])


def test_update_is_refused_for_a_revoked_link():
    link = _link(is_active=False)
    request = SimpleNamespace(user=None, data={"is_active": True})
    response = _view(link).partial_update(request)
    assert response.status_code == 400
    assert link.is_active is False
    link.save.assert_not_called()


def test_update_is_refused_when_revoked_at_is_set():
    link = _link(revoked_at=object())
    request = SimpleNamespace(user=None, data={"is_active": True})
    response = _view(link).partial_update(request)
    assert response.status_code == 400
    link.save.assert_not_called()


def test_update_still_works_for_an_active_link():
    link = _link(access_type="restricted")
    request = SimpleNamespace(user=None, data={"access_type": "public"})
    with patch(
        "tracer.views.shared_link.SharedLinkDetailSerializer"
    ) as detail:
        detail.return_value.data = {}
        response = _view(link).partial_update(request)
    assert response.status_code == 200
    assert link.access_type == "public"
    link.save.assert_called_once()
