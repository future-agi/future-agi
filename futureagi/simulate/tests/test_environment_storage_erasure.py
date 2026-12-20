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

UPLOAD_BUCKET = "fi-uploads"
PRIVATE_BUCKET = "fi-uploads-private"


@pytest.fixture(autouse=True)
def _two_buckets(settings):
    """A private bucket separate from the upload bucket, as on a bundled install."""
    settings.UPLOAD_BUCKET_NAME = UPLOAD_BUCKET
    settings.PRIVATE_STORAGE_BUCKET = PRIVATE_BUCKET


class _FakeStorageClient:
    """Two buckets: private-prefix keys in the private bucket, the rest in the
    upload bucket, and ``legacy_keys`` in the upload bucket (written before the
    private bucket existed)."""

    def __init__(
        self,
        keys: list[str],
        *,
        fail_keys: dict[str, str] | None = None,
        legacy_keys: list[str] | None = None,
    ) -> None:
        from tfc.utils.storage_client import PRIVATE_PREFIXES

        self.buckets: dict[str, set[str]] = {
            PRIVATE_BUCKET: set(),
            UPLOAD_BUCKET: set(),
        }
        for key in keys:
            bucket = (
                PRIVATE_BUCKET if key.startswith(PRIVATE_PREFIXES) else UPLOAD_BUCKET
            )
            self.buckets[bucket].add(key)
        self.buckets[UPLOAD_BUCKET].update(legacy_keys or [])
        self.fail_keys: dict[str, str] = dict(fail_keys or {})
        self.removed_batches: list[list[str]] = []
        self.listed: list[tuple[str, str]] = []

    @property
    def keys(self) -> set[str]:
        return set().union(*self.buckets.values())

    def list_objects(self, bucket_name: str, prefix: str = "", recursive: bool = True):
        self.listed.append((bucket_name, prefix))
        return [
            SimpleNamespace(object_name=key)
            for key in sorted(self.buckets.get(bucket_name, set()))
            if key.startswith(prefix)
        ]

    def remove_objects(self, bucket_name: str, delete_object_list):
        batch: list[str] = []
        errors = []
        for obj in delete_object_list:
            key = getattr(obj, "_name", None) or getattr(obj, "name", None)
            batch.append(key)
            if key in self.fail_keys:
                errors.append(SimpleNamespace(name=key, code=self.fail_keys[key]))
            else:
                self.buckets.get(bucket_name, set()).discard(key)
        self.removed_batches.append(batch)
        return iter(errors)


def test_organization_pre_delete_receiver_registered_on_app_ready():
    """Verify the pre_delete receiver is live from app loading without importing erasure."""
    assert pre_delete.has_listeners(Organization)
    dispatch_uids = {lookup_key[0] for lookup_key, *_ in pre_delete.receivers}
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
        "harness-build-checkpoints/",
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
        mock_delay.assert_called_once_with(str(org_a), batch_size=2, max_batches=1)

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


def test_purge_removes_private_objects_from_both_buckets():
    """Environment objects now written to the private bucket are erased there, and
    copies written before the private bucket existed are erased from the upload
    bucket; non-private roots are erased from the upload bucket only."""
    from simulate.services.erasure import purge_organization_environment_storage

    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    private_new = f"harness-releases/{org_a}/release-1.tar.gz"
    private_legacy = f"harness-environments/{org_a}/env-1/archive.tar.gz"
    public_key = f"alk-harness/{org_a}/job-1/digest"
    other_org = f"harness-releases/{org_b}/release-2.tar.gz"
    fake_client = _FakeStorageClient(
        [private_new, public_key, other_org], legacy_keys=[private_legacy]
    )

    with patch(
        "simulate.services.erasure.get_storage_client", return_value=fake_client
    ):
        result = purge_organization_environment_storage(org_a)

    assert result == {"removed": 3, "errors": 0, "has_more": False}
    assert fake_client.buckets == {PRIVATE_BUCKET: {other_org}, UPLOAD_BUCKET: set()}
    assert (PRIVATE_BUCKET, f"harness-releases/{org_a}/") in fake_client.listed
    assert (UPLOAD_BUCKET, f"harness-releases/{org_a}/") in fake_client.listed
    assert (PRIVATE_BUCKET, f"alk-harness/{org_a}/") not in fake_client.listed


def test_purge_lists_one_bucket_when_private_storage_shares_the_upload_bucket(
    settings,
):
    """External S3 without a private bucket falls back to the upload bucket; each
    root is then listed once, not twice."""
    from simulate.services.erasure import purge_organization_environment_storage
    from tfc.utils import private_storage

    settings.PRIVATE_STORAGE_BUCKET = ""
    org_a = uuid.uuid4()
    key = f"harness-releases/{org_a}/release-1.tar.gz"
    fake_client = _FakeStorageClient([], legacy_keys=[key])

    with (
        patch.object(private_storage.storage_client, "STORAGE_BACKEND", "s3"),
        patch.object(private_storage.storage_client, "STORAGE_BUNDLED", False),
        patch("simulate.services.erasure.get_storage_client", return_value=fake_client),
    ):
        result = purge_organization_environment_storage(org_a)

    assert result == {"removed": 1, "errors": 0, "has_more": False}
    listed_buckets = {bucket for bucket, _ in fake_client.listed}
    assert listed_buckets == {UPLOAD_BUCKET}
    prefixes = [prefix for _, prefix in fake_client.listed]
    assert len(prefixes) == len(set(prefixes))


def test_purge_reaches_the_upload_bucket_when_the_private_bucket_is_missing():
    """minio lists lazily, so a missing private bucket is reported while iterating;
    the purge still removes the older copies in the upload bucket."""
    from minio.error import S3Error

    from simulate.services.erasure import purge_organization_environment_storage

    org_a = uuid.uuid4()
    legacy = f"harness-releases/{org_a}/release-1.tar.gz"

    class _NoPrivateBucket(_FakeStorageClient):
        def list_objects(self, bucket_name, prefix="", recursive=True):
            listed = super().list_objects(bucket_name, prefix, recursive)
            if bucket_name != PRIVATE_BUCKET:
                return listed

            def missing():
                raise S3Error(
                    code="NoSuchBucket",
                    message="missing",
                    resource=bucket_name,
                    request_id="req",
                    host_id="host",
                    response=None,
                )
                yield  # pragma: no cover - makes this a lazy generator

            return missing()

    fake_client = _NoPrivateBucket([], legacy_keys=[legacy])
    with patch(
        "simulate.services.erasure.get_storage_client", return_value=fake_client
    ):
        result = purge_organization_environment_storage(org_a)

    assert result == {"removed": 1, "errors": 0, "has_more": False}
    assert fake_client.keys == set()
