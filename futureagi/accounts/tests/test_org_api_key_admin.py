"""Saving an organization API key in the admin keeps a concurrent delete."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from django.contrib import admin as django_admin
from django.utils import timezone

from accounts.admin import OrgApiKeyAdmin
from accounts.models.user import OrgApiKey
from accounts.tests._api_key_tenant import add_user, make_key, make_organization
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db


def _key_and_admin():
    organization = make_organization()
    owner = add_user(organization, level=Level.OWNER)
    key = make_key(organization, owner, key_type="user", user=owner)
    model_admin = OrgApiKeyAdmin(OrgApiKey, django_admin.site)
    model_admin.message_user = MagicMock()
    return key, model_admin


def test_edit_saves_changed_fields():
    key, model_admin = _key_and_admin()
    form_copy = OrgApiKey.all_objects.get(pk=key.pk)
    form_copy.name = "Renamed key"

    model_admin.save_model(
        MagicMock(), form_copy, SimpleNamespace(changed_data=["name"]), True
    )

    stored = OrgApiKey.all_objects.get(pk=key.pk)
    assert stored.name == "Renamed key"
    assert stored.deleted is False
    model_admin.message_user.assert_not_called()


def test_edit_does_not_restore_a_deleted_key():
    key, model_admin = _key_and_admin()
    form_copy = OrgApiKey.all_objects.get(pk=key.pk)
    form_copy.name = "Renamed key"
    OrgApiKey.all_objects.filter(pk=key.pk).update(
        deleted=True, deleted_at=timezone.now()
    )

    model_admin.save_model(
        MagicMock(), form_copy, SimpleNamespace(changed_data=["name"]), True
    )

    stored = OrgApiKey.all_objects.get(pk=key.pk)
    assert stored.deleted is True
    assert stored.name == key.name
    model_admin.message_user.assert_called_once()


def test_edit_only_writes_changed_fields():
    key, model_admin = _key_and_admin()
    form_copy = OrgApiKey.all_objects.get(pk=key.pk)
    form_copy.name = "Stale name"
    form_copy.enabled = False
    OrgApiKey.all_objects.filter(pk=key.pk).update(name="Newer name")

    model_admin.save_model(
        MagicMock(), form_copy, SimpleNamespace(changed_data=["enabled"]), True
    )

    stored = OrgApiKey.all_objects.get(pk=key.pk)
    assert stored.enabled is False
    assert stored.name == "Newer name"
