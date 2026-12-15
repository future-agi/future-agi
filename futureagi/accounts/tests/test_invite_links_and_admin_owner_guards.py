"""Regression tests for DB-lower invite link matching and staff admin usable-Owner guards."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django import forms
from django.core.exceptions import PermissionDenied

from accounts.admin import (
    LAST_USABLE_OWNER_REFUSAL,
    SYSTEM_KEY_NO_OWNER_REFUSAL,
    CustomUserAdmin,
    CustomUserAdminChangeForm,
    OrgApiKeyAdminForm,
)
from accounts.models.organization_invite import InviteStatus
from accounts.utils import build_invite_links


def test_build_invite_links_uses_database_lower_for_grouping_and_matching():
    """Invite grouping and account matching both use DB Lower() (handles U+212A Kelvin sign)."""
    org_id = uuid4()
    invite_pk = uuid4()
    user_pk = uuid4()
    # Kelvin sign U+212A lowercases differently in Python vs some DB collations;
    # both sides must key on the DB-annotated Lower() string.
    kelvin_email = "\u212aevin@example.test"
    db_lowered = "kevin@example.test"

    invite = SimpleNamespace(
        pk=invite_pk,
        organization_id=org_id,
        target_email=kelvin_email,
        status=InviteStatus.PENDING,
        accepted_by_id=None,
    )
    user = SimpleNamespace(
        pk=user_pk,
        organization_id=org_id,
        email=kelvin_email,
        email_lower=db_lowered,
    )

    invite_qs = MagicMock()
    invite_qs.filter.return_value = invite_qs
    invite_qs.annotate.return_value = invite_qs
    invite_qs.values_list.return_value = [(invite_pk, db_lowered)]

    user_qs = MagicMock()
    user_qs.annotate.return_value = user_qs
    user_qs.filter.return_value = [user]

    with (
        patch("tfc.ee_gating.is_oss", return_value=True),
        patch(
            "accounts.utils.OrganizationInvite.objects.using", return_value=invite_qs
        ),
        patch("accounts.utils.User.objects.using", return_value=user_qs),
        patch("accounts.utils.User.ever_activated_q", return_value=MagicMock()),
        patch(
            "accounts.utils.build_invite_accept_link",
            return_value="https://app.example.test/invite/tok",
        ) as mock_link,
    ):
        links = build_invite_links([invite])

    assert links == {invite_pk: "https://app.example.test/invite/tok"}
    invite_qs.annotate.assert_called_once()
    user_qs.annotate.assert_called_once()
    mock_link.assert_called_once_with(user, offer=invite)


def test_custom_user_admin_refuses_deactivating_or_deleting_last_usable_owner():
    org = SimpleNamespace(pk=uuid4(), name="Acme Org")
    owner = SimpleNamespace(pk=uuid4(), is_active=True)

    form = CustomUserAdminChangeForm.__new__(CustomUserAdminChangeForm)
    form.instance = owner
    form.cleaned_data = {"is_active": False}
    with (
        patch.object(forms.ModelForm, "clean", return_value={"is_active": False}),
        patch("accounts.admin._orgs_losing_last_usable_owner", return_value=[org]),
    ):
        with pytest.raises(forms.ValidationError) as exc:
            form.clean()
        assert LAST_USABLE_OWNER_REFUSAL.format(orgs="Acme Org") in str(exc.value)

    admin_obj = CustomUserAdmin.__new__(CustomUserAdmin)
    with patch("accounts.admin._orgs_losing_last_usable_owner", return_value=[org]):
        with pytest.raises(PermissionDenied):
            admin_obj.delete_model(SimpleNamespace(), owner)
        with pytest.raises(PermissionDenied):
            admin_obj.delete_queryset(SimpleNamespace(), [owner])


def test_org_api_key_admin_form_refuses_enabling_system_key_without_usable_owner():
    org = SimpleNamespace(pk=uuid4(), name="Ownerless Org")
    form = OrgApiKeyAdminForm.__new__(OrgApiKeyAdminForm)
    form.instance = SimpleNamespace(pk=None)
    cleaned = {"type": "system", "enabled": True, "organization": org}

    deleted_qs = MagicMock()
    deleted_qs.exists.return_value = False

    with (
        patch.object(forms.ModelForm, "clean", return_value=cleaned),
        patch("accounts.admin.OrgApiKey.all_objects.filter", return_value=deleted_qs),
        patch("accounts.admin._organization_has_usable_owner", return_value=False),
    ):
        with pytest.raises(forms.ValidationError) as exc:
            form.clean()
        assert SYSTEM_KEY_NO_OWNER_REFUSAL in str(exc.value)

    with (
        patch.object(forms.ModelForm, "clean", return_value=cleaned),
        patch("accounts.admin.OrgApiKey.all_objects.filter", return_value=deleted_qs),
        patch("accounts.admin._organization_has_usable_owner", return_value=True),
    ):
        assert form.clean() == cleaned
