"""The wallet amount of a subscription is read-only in Django admin, on every form."""

from __future__ import annotations

import pytest
from django.contrib import admin
from django.test import RequestFactory

from accounts.models.user import User
from ee.usage.admin_managed_credits import CreditGrantForm
from ee.usage.models.usage import OrganizationSubscription

pytestmark = pytest.mark.django_db


@pytest.fixture
def request_of_staff():
    request = RequestFactory().get("/admin/")
    request.user = User.objects.create(
        email="finance@example.com", name="F", is_staff=True, is_superuser=True
    )
    return request


def test_no_form_of_any_admin_can_write_the_wallet_amount(request_of_staff):
    """Also one that is added later, or an inline of another model."""
    shown = []
    for model, model_admin in admin.site._registry.items():
        if model is OrganizationSubscription:
            shown.append(model_admin)
            assert "wallet_balance" not in getattr(model_admin, "list_editable", ())
        for inline in model_admin.get_inline_instances(request_of_staff):
            if inline.model is OrganizationSubscription:
                shown.append(inline)
    assert shown
    for one in shown:
        assert "wallet_balance" in one.get_readonly_fields(request_of_staff)
        form = (
            one.get_form(request_of_staff)
            if hasattr(one, "get_form")
            else one.get_formset(request_of_staff).form
        )
        assert "wallet_balance" not in form.base_fields


def test_every_new_page_has_a_request_id_of_its_own():
    first, second = CreditGrantForm(), CreditGrantForm()
    assert first["request_id"].value() != second["request_id"].value()
