"""Self-hosted usage routes must not allow unenforceable retention mutations."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from ee.usage import urls
from ee.usage.services import retention_policy as retention_svc

pytestmark = pytest.mark.unit


def test_self_hosted_usage_urls_do_not_offer_retention_controls() -> None:
    """Self-hosted usage routes expose read-only retention inspection and ledger
    endpoints without cloud billing routes or unenforceable window mutations.

    When the optional cloud deletion worker package is absent, saving a retention
    window raises ``retention_enforcement_unavailable`` (HTTP 409) instead of
    persisting a policy that cannot be enforced.
    """
    route_names = {pattern.name for pattern in urls.urlpatterns}
    for cloud_only_prefix in ("stripe", "checkout", "webhook", "portal", "admin"):
        assert all(
            not (name or "").startswith(cloud_only_prefix) for name in route_names
        )

    fake_sentinel = SimpleNamespace(
        RETENTION_DELETION_AVAILABLE=False,
        soft_delete_expired_data=None,
        hard_delete_expired_data=None,
    )
    # ``from ee.usage.tasks import retention`` reads the package attribute
    # first, so a worker module another test imported must be hidden there too.
    import ee.usage.tasks as usage_tasks

    with (
        patch.dict("sys.modules", {"ee.usage.tasks.retention": fake_sentinel}),
        patch.object(usage_tasks, "retention", fake_sentinel, create=True),
    ):
        assert retention_svc._retention_deletion_worker_available() is False

    fake_org = SimpleNamespace(id="org-self-hosted", name="Self Hosted Org")
    fake_qs = MagicMock()
    fake_qs.filter.return_value = []
    with (
        patch.object(
            retention_svc, "_retention_deletion_worker_available", return_value=False
        ),
        patch.object(
            retention_svc,
            "resolve_org_plan_config",
            return_value=retention_svc.PLAN_RETENTION_CONFIGS["team"],
        ),
        patch.object(
            retention_svc.transaction,
            "atomic",
            return_value=MagicMock(
                __enter__=lambda s: None, __exit__=lambda s, *a: False
            ),
        ),
        patch.object(
            retention_svc.OrganizationRetentionPolicy.objects,
            "select_for_update",
            return_value=fake_qs,
        ),
    ):
        with pytest.raises(retention_svc.RetentionPolicyError) as exc_info:
            retention_svc.apply_retention_change(
                fake_org,
                {"data_type": "traces", "days": 90},
                self_hosted=True,
            )
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "retention_enforcement_unavailable"


def test_admin_retention_policy_form_rejects_when_enforcement_unavailable(
    monkeypatch,
) -> None:
    """Self-hosted Django admin must not persist OrganizationRetentionPolicy rows
    when automatic deletion enforcement (ee.cloud.tasks.retention) is unavailable.
    """
    from django.core.exceptions import ValidationError

    from ee.usage import admin as usage_admin
    from ee.usage.admin import (
        OrganizationRetentionPolicyAdmin,
        OrganizationRetentionPolicyAdminForm,
    )

    assert OrganizationRetentionPolicyAdmin.form is OrganizationRetentionPolicyAdminForm

    form = OrganizationRetentionPolicyAdminForm()
    form.cleaned_data = {"data_type": "traces", "retention_days": 30}

    monkeypatch.setattr(usage_admin, "retention_enforcement_available", lambda: False)
    with pytest.raises(ValidationError, match="not enforced in this build"):
        form.clean()

    monkeypatch.setattr(usage_admin, "retention_enforcement_available", lambda: True)
    cleaned = form.clean()
    assert cleaned["retention_days"] == 30
