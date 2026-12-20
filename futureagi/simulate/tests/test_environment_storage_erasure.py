"""Tests for organization-erasure cleanup of simulation environment storage."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import transaction
from django.db.models.signals import pre_delete

from accounts.models import Organization
from accounts.services.offboarding import hard_erase_organization


class _FakeStorageClient:
    def __init__(
        self, keys: list[str], *, fail_keys: dict[str, str] | None = None
    ) -> None:
        self.keys: set[str] = set(keys)
        self.fail_keys: dict[str, str] = dict(fail_keys or {})
        self.removed_batches: list[list[str]] = []

    def list_objects(self, bucket_name: str, prefix: str = "", recursive: bool = True):
        return [
            SimpleNamespace(object_name=key)
            for key in sorted(self.keys)
            if key.startswith(prefix)
        ]

    def remove_objects(self, bucket_name: str, delete_object_list):
        batch: list[str] = []
        errors = []
        for obj in delete_object_list:
            key = getattr(obj, "_name", None) or getattr(obj, "name", None)
            batch.append(key)
            if key in self.fail_keys:
                errors.append(
                    SimpleNamespace(name=key, code=self.fail_keys[key])
                )
            else:
                self.keys.discard(key)
        self.removed_batches.append(batch)
        return iter(errors)


def test_organization_pre_delete_receiver_registered_on_app_ready():
    """Verify the pre_delete receiver is live from app loading without importing erasure."""
    assert pre_delete.has_listeners(Organization)
    dispatch_uids = {lookup_key[0] for lookup_key, _ in pre_delete.receivers}
    assert "simulate_erase_organization_environment_storage" in dispatch_uids


def test_all_storage_private_prefixes_are_classified():
    """Every entry in PRIVATE_PREFIXES must be explicitly classified."""
    from simulate.services.erasure import (
        ENVIRONMENT_STORAGE_PREFIXES,
        NON_ENVIRONMENT_PRIVATE_PREFIXES,
    )
    from tfc.utils.storage_client import PRIVATE_PREFIXES

    env_set = set(ENVIRONMENT_STORAGE_PREFIXES)
    non_env_set = set(NON_ENVIRONMENT_PRIVATE_PREFIXES)
    assert env_set.isdisjoint(non_env_set)
    unclassified = set(PRIVATE_PREFIXES) - (env_set | non_env_set)
    assert not unclassified, f"Unclassified PRIVATE_PREFIXES: {sorted(unclassified)}"


def test_environment_storage_prefixes_include_org_keyed_harness_roots():
    from simulate.services.erasure import ENVIRONMENT_STORAGE_PREFIXES

    expected = {
        "harness-customizations/",
        "harness-environments/",
        "harness-suites/",
        "harness-authoring/",
        "harness-assembled/",
        "harness-sealed/",
        "harness-bundles/",
        "harness-bundle-uploads/",
        "harness-releases/",
        "harness-sources/",
        "harness-conversations/",
        "harness-diagnostics/",
        "harness-design-documents/",
        "harness-trial-media/",
        "alk-harness/",
        "environment-source-imports/",
        "environment-source-snapshots/",
        "environment-contracts/",
        "rl-logs/",
    }
    assert expected.issubset(set(ENVIRONMENT_STORAGE_PREFIXES))


def test_purge_organization_environment_storage_removes_only_target_org_objects():
    from simulate.services.erasure import (
        ENVIRONMENT_STORAGE_PREFIXES,
        purge_organization_environment_storage,
    )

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
        "harness-bundles/hosted-runner-jobs/job-99/bundle.tar.gz",
    ]

    fake_client = _FakeStorageClient(org_a_keys + org_b_keys + unrelated_keys)

    with patch(
        "simulate.services.erasure.get_storage_client", return_value=fake_client
    ):
        result = purge_organization_environment_storage(org_a)

    assert result == {"removed": len(org_a_keys), "errors": 0, "has_more": False}
    assert fake_client.keys == set(org_b_keys + unrelated_keys)


def test_purge_task_paginates_and_requeues_until_drained():
    from simulate.tasks.environment_erasure import (
        purge_organization_environment_storage_task,
    )

    org_a = uuid.uuid4()
    org_a_keys = [
        f"harness-customizations/{org_a}/job-1/item-{i}.tar.gz" for i in range(5)
    ]
    fake_client = _FakeStorageClient(org_a_keys)

    with (
        patch(
            "simulate.services.erasure.get_storage_client",
            return_value=fake_client,
        ),
        patch.object(
            purge_organization_environment_storage_task, "delay"
        ) as mock_delay,
    ):
        first = purge_organization_environment_storage_task(
            str(org_a), batch_size=2, max_batches=1
        )
        assert first == {"removed": 2, "errors": 0, "has_more": True}
        mock_delay.assert_called_once_with(
            str(org_a), batch_size=2, max_batches=1
        )

        second = purge_organization_environment_storage_task(
            str(org_a), batch_size=2, max_batches=5
        )
        assert second == {"removed": 3, "errors": 0, "has_more": False}
        assert fake_client.keys == set()


def test_purge_raises_on_delete_errors_so_task_retries():
    from simulate.services.erasure import purge_organization_environment_storage

    org_a = uuid.uuid4()
    failing_key = f"harness-customizations/{org_a}/job-1/stuck.tar.gz"
    ok_key = f"harness-customizations/{org_a}/job-1/ok.tar.gz"
    fake_client = _FakeStorageClient(
        [failing_key, ok_key], fail_keys={failing_key: "InternalError"}
    )

    with patch(
        "simulate.services.erasure.get_storage_client", return_value=fake_client
    ):
        with pytest.raises(RuntimeError, match="Failed to remove 1"):
            purge_organization_environment_storage(org_a)

    assert fake_client.keys == {failing_key}


def test_organization_environment_prefixes_returns_empty_for_blank_id():
    from simulate.services.erasure import organization_environment_prefixes

    assert organization_environment_prefixes(None) == ()
    assert organization_environment_prefixes("") == ()


@pytest.mark.django_db
def test_hard_erase_organization_enqueues_durable_purge_after_commit(
    django_capture_on_commit_callbacks,
):
    from simulate.tasks.environment_erasure import (
        purge_organization_environment_storage_task,
    )

    org_a = Organization.objects.create(name="Env Erase Target Org")
    org_a_id = str(org_a.pk)

    with patch.object(
        purge_organization_environment_storage_task, "delay"
    ) as mock_delay:
        with django_capture_on_commit_callbacks(execute=True):
            hard_erase_organization(org_a)

    mock_delay.assert_called_once_with(org_a_id)


@pytest.mark.django_db
def test_rolled_back_organization_delete_does_not_enqueue_purge(
    django_capture_on_commit_callbacks,
):
    from simulate.tasks.environment_erasure import (
        purge_organization_environment_storage_task,
    )

    org = Organization.objects.create(name="Env Erase Rollback Org")

    with patch.object(
        purge_organization_environment_storage_task, "delay"
    ) as mock_delay:
        with django_capture_on_commit_callbacks(execute=True):
            try:
                with transaction.atomic():
                    hard_erase_organization(org)
                    raise RuntimeError("abort erasure")
            except RuntimeError:
                pass

    mock_delay.assert_not_called()
