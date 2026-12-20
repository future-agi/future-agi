"""Tests for organization-erasure cleanup of simulation environment storage."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import transaction

from accounts.models import Organization
from accounts.services.offboarding import hard_erase_organization
from simulate.services.erasure import (
    ENVIRONMENT_STORAGE_PREFIXES,
    organization_environment_prefixes,
    purge_organization_environment_storage,
)


class _FakeStorageClient:
    def __init__(self, keys: list[str]) -> None:
        self.keys: set[str] = set(keys)
        self.removed: list[tuple[str, str]] = []

    def list_objects(self, bucket_name: str, prefix: str = "", recursive: bool = True):
        return [
            SimpleNamespace(object_name=key)
            for key in sorted(self.keys)
            if key.startswith(prefix)
        ]

    def remove_object(self, bucket_name: str, object_name: str) -> None:
        self.keys.discard(object_name)
        self.removed.append((bucket_name, object_name))


def test_environment_storage_prefixes_include_customizations_archives_and_bundles():
    expected = {
        "harness-customizations/",
        "harness-environments/",
        "harness-suites/",
        "harness-authoring/",
        "harness-assembled/",
        "harness-sealed/",
        "harness-bundles/",
        "harness-bundle-uploads/",
    }
    assert expected.issubset(set(ENVIRONMENT_STORAGE_PREFIXES))


def test_purge_organization_environment_storage_removes_only_target_org_objects():
    org_a = uuid.uuid4()
    org_b = uuid.uuid4()

    org_a_keys = [
        f"{prefix}{org_a}/job-1/artifact.tar.gz"
        for prefix in ENVIRONMENT_STORAGE_PREFIXES
    ]
    org_b_keys = [
        f"{prefix}{org_b}/job-2/artifact.tar.gz"
        for prefix in ENVIRONMENT_STORAGE_PREFIXES
    ]
    unrelated_keys = [
        f"knowledge-base/{org_a}/doc.pdf",
        f"other-prefix/{org_a}/file.txt",
    ]

    fake_client = _FakeStorageClient(org_a_keys + org_b_keys + unrelated_keys)

    with patch(
        "simulate.services.erasure.get_storage_client", return_value=fake_client
    ):
        removed = purge_organization_environment_storage(org_a)

    assert removed == len(org_a_keys)
    assert fake_client.keys == set(org_b_keys + unrelated_keys)


def test_organization_environment_prefixes_returns_empty_for_blank_id():
    assert organization_environment_prefixes(None) == ()
    assert organization_environment_prefixes("") == ()


@pytest.mark.django_db
def test_hard_erase_organization_purges_environment_storage_after_commit(
    django_capture_on_commit_callbacks,
):
    org_a = Organization.objects.create(name="Env Erase Target Org")
    org_b = Organization.objects.create(name="Env Erase Bystander Org")

    org_a_keys = [
        f"harness-customizations/{org_a.pk}/job-1/chk.tar.gz",
        f"harness-authoring/{org_a.pk}/job-1/pair.tar.gz",
        f"harness-sealed/{org_a.pk}/job-1/sealed.tar.gz",
        f"harness-bundles/{org_a.pk}/env-1/bundle.tar.gz",
    ]
    org_b_keys = [
        f"harness-customizations/{org_b.pk}/job-2/chk.tar.gz",
        f"harness-bundles/{org_b.pk}/env-2/bundle.tar.gz",
    ]
    fake_client = _FakeStorageClient(org_a_keys + org_b_keys)

    with patch(
        "simulate.services.erasure.get_storage_client", return_value=fake_client
    ):
        with django_capture_on_commit_callbacks(execute=True):
            hard_erase_organization(org_a)

    assert fake_client.keys == set(org_b_keys)


@pytest.mark.django_db
def test_rolled_back_organization_delete_does_not_purge_environment_storage(
    django_capture_on_commit_callbacks,
):
    org = Organization.objects.create(name="Env Erase Rollback Org")
    org_keys = [
        f"harness-customizations/{org.pk}/job-1/chk.tar.gz",
        f"harness-sealed/{org.pk}/job-1/sealed.tar.gz",
    ]
    fake_client = _FakeStorageClient(org_keys)

    with patch(
        "simulate.services.erasure.get_storage_client", return_value=fake_client
    ):
        with django_capture_on_commit_callbacks(execute=True):
            try:
                with transaction.atomic():
                    hard_erase_organization(org)
                    raise RuntimeError("abort erasure")
            except RuntimeError:
                pass

    assert fake_client.keys == set(org_keys)
    assert fake_client.removed == []
