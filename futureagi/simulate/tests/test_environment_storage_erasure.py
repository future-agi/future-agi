"""Tests for organization-erasure cleanup of simulation environment storage."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import call, patch

import pytest
from django.conf import settings
from django.db import transaction

from accounts.models import Organization
from accounts.models.workspace import Workspace
from accounts.services.offboarding import hard_erase_organization
from simulate.models.run_test import RunTest
from simulate.models.test_execution import TestExecution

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
        self.listed_prefixes: list[str] = []
        self.removed_batches: list[list[str]] = []
        self.listed: list[tuple[str, str]] = []

    @property
    def keys(self) -> set[str]:
        return set().union(*self.buckets.values())

    def list_objects(self, bucket_name: str, prefix: str = "", recursive: bool = True):
        self.listed.append((bucket_name, prefix))
        self.listed_prefixes.append(prefix)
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
    """Verify the pre_delete receiver is live from a fresh django.setup() subprocess."""
    script = "\n".join(
        [
            "import django",
            "django.setup()",
            "from django.db.models.signals import pre_delete",
            "from accounts.models import Organization",
            "if not pre_delete.has_listeners(Organization):",
            "    raise SystemExit('Organization has no pre_delete listeners')",
            "uids = {entry[0][0] for entry in pre_delete.receivers}",
            "if 'simulate_erase_organization_environment_storage' not in uids:",
            "    raise SystemExit(f'missing dispatch_uid in {sorted(map(str, uids))}')",
        ]
    )
    app_root = str(Path(__file__).resolve().parents[2])
    env = os.environ.copy()
    env.setdefault("DJANGO_SETTINGS_MODULE", settings.SETTINGS_MODULE)
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{app_root}{os.pathsep}{existing_pythonpath}"
        if existing_pythonpath
        else app_root
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=app_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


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
    exec_a = uuid.uuid4()
    exec_b = uuid.uuid4()

    org_a_keys = [
        f"{prefix}{org_a}/job-1/artifact.tar.gz"
        for prefix in ENVIRONMENT_STORAGE_PREFIXES
    ] + [f"harness-bundles/hosted-runner-jobs/{exec_a}/bundle.tar.gz"]
    org_b_keys = [
        f"{prefix}{org_b}/job-2/artifact.tar.gz"
        for prefix in ENVIRONMENT_STORAGE_PREFIXES
    ] + [f"harness-bundles/hosted-runner-jobs/{exec_b}/bundle.tar.gz"]
    unrelated_keys = [f"knowledge-base/{org_a}/doc.pdf"]

    fake_client = _FakeStorageClient(org_a_keys + org_b_keys + unrelated_keys)

    with patch(
        "simulate.services.erasure.get_storage_client", return_value=fake_client
    ):
        result = purge_organization_environment_storage(
            org_a, test_execution_ids=[str(exec_a)]
        )

    assert result == {
        "removed": len(org_a_keys),
        "errors": 0,
        "has_more": False,
        "next_prefix_cursor": None,
    }
    assert fake_client.keys == set(org_b_keys + unrelated_keys)


@pytest.mark.django_db
def test_purge_task_paginates_and_requeues_with_prefix_cursor_until_drained():
    from simulate.tasks.environment_erasure import (
        purge_organization_environment_storage_task,
    )

    org_a = uuid.uuid4()
    exec_a = str(uuid.uuid4())
    org_a_keys = [
        f"harness-customizations/{org_a}/job-1/item-{i}.tar.gz" for i in range(4)
    ] + [f"harness-bundles/hosted-runner-jobs/{exec_a}/bundle.tar.gz"]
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
            str(org_a),
            test_execution_ids=[exec_a],
            batch_size=2,
            max_batches=1,
        )
        assert first == {
            "removed": 2,
            "errors": 0,
            "has_more": True,
            "next_prefix_cursor": 0,
        }
        mock_delay.assert_called_once_with(
            str(org_a),
            include_org_prefixes=True,
            test_execution_ids=[exec_a],
            prefix_cursor=0,
            batch_size=2,
            max_batches=1,
        )

        second = purge_organization_environment_storage_task(
            str(org_a),
            test_execution_ids=[exec_a],
            prefix_cursor=0,
            batch_size=2,
            max_batches=5,
        )
        assert second == {
            "removed": 3,
            "errors": 0,
            "has_more": False,
            "next_prefix_cursor": None,
        }
        assert fake_client.keys == set()


def test_enqueue_chunks_hosted_runner_jobs_and_keeps_org_task_independent(monkeypatch):
    from simulate.services import erasure
    from simulate.tasks.environment_erasure import (
        purge_organization_environment_storage_task,
    )

    monkeypatch.setattr(erasure, "HOSTED_RUNNER_JOB_ERASE_CHUNK_SIZE", 2)
    org_id = str(uuid.uuid4())
    exec_ids = [f"exec-{i}" for i in range(5)]

    with patch.object(
        purge_organization_environment_storage_task, "delay"
    ) as mock_delay:
        erasure._enqueue_organization_environment_purge(
            org_id, test_execution_ids=exec_ids
        )

    assert mock_delay.call_args_list == [
        call(org_id),
        call(
            org_id,
            include_org_prefixes=False,
            test_execution_ids=["exec-0", "exec-1"],
        ),
        call(
            org_id,
            include_org_prefixes=False,
            test_execution_ids=["exec-2", "exec-3"],
        ),
        call(org_id, include_org_prefixes=False, test_execution_ids=["exec-4"]),
    ]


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
    ws_a = Workspace.objects.create(name="Default", organization=org_a, is_default=True)
    rt_a = RunTest._base_manager.create(
        name="Target Run", organization=org_a, workspace=ws_a
    )
    exec_a = TestExecution._base_manager.create(run_test=rt_a)

    org_b = Organization.objects.create(name="Env Erase Bystander Org")
    ws_b = Workspace.objects.create(name="Default", organization=org_b, is_default=True)
    rt_b = RunTest._base_manager.create(
        name="Bystander Run", organization=org_b, workspace=ws_b
    )
    TestExecution._base_manager.create(run_test=rt_b)

    org_a_id = str(org_a.pk)
    exec_a_id = str(exec_a.id)

    with patch.object(
        purge_organization_environment_storage_task, "delay"
    ) as mock_delay:
        with django_capture_on_commit_callbacks(execute=True):
            hard_erase_organization(org_a)

    assert mock_delay.call_args_list == [
        call(org_a_id),
        call(org_a_id, include_org_prefixes=False, test_execution_ids=[exec_a_id]),
    ]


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

    assert result == {
        "removed": 3,
        "errors": 0,
        "has_more": False,
        "next_prefix_cursor": None,
    }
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

    assert result == {
        "removed": 1,
        "errors": 0,
        "has_more": False,
        "next_prefix_cursor": None,
    }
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

    assert result == {
        "removed": 1,
        "errors": 0,
        "has_more": False,
        "next_prefix_cursor": None,
    }
    assert fake_client.keys == set()


def test_purge_with_nonzero_prefix_cursor_skips_earlier_prefixes():
    from simulate.services.erasure import (
        ENVIRONMENT_STORAGE_PREFIXES,
        purge_organization_environment_storage,
    )

    org_a = uuid.uuid4()
    first_prefix = f"{ENVIRONMENT_STORAGE_PREFIXES[0]}{org_a}/"
    second_prefix = f"{ENVIRONMENT_STORAGE_PREFIXES[1]}{org_a}/"
    first_key = f"{first_prefix}job-1/keep.tar.gz"
    second_key = f"{second_prefix}job-1/remove.tar.gz"
    fake_client = _FakeStorageClient([first_key, second_key])

    # first_prefix is a private prefix, so it occupies two (bucket, prefix) targets
    # (private bucket at index 0, upload bucket at index 1).
    with patch(
        "simulate.services.erasure.get_storage_client", return_value=fake_client
    ):
        result = purge_organization_environment_storage(org_a, prefix_cursor=2)

    assert result == {
        "removed": 1,
        "errors": 0,
        "has_more": False,
        "next_prefix_cursor": None,
    }
    assert first_prefix not in fake_client.listed_prefixes
    assert fake_client.keys == {first_key}


@pytest.mark.django_db
def test_purge_task_requeues_with_later_prefix_cursor():
    from simulate.services.erasure import ENVIRONMENT_STORAGE_PREFIXES
    from simulate.tasks.environment_erasure import (
        purge_organization_environment_storage_task,
    )

    org_a = uuid.uuid4()
    prefix0_keys = [
        f"{ENVIRONMENT_STORAGE_PREFIXES[0]}{org_a}/job-1/a.tar.gz",
        f"{ENVIRONMENT_STORAGE_PREFIXES[0]}{org_a}/job-1/b.tar.gz",
    ]
    prefix1_key = f"{ENVIRONMENT_STORAGE_PREFIXES[1]}{org_a}/job-1/c.tar.gz"
    fake_client = _FakeStorageClient(prefix0_keys + [prefix1_key])

    with (
        patch(
            "simulate.services.erasure.get_storage_client",
            return_value=fake_client,
        ),
        patch.object(
            purge_organization_environment_storage_task, "delay"
        ) as mock_delay,
    ):
        result = purge_organization_environment_storage_task(
            str(org_a), batch_size=2, max_batches=1
        )

    assert result == {
        "removed": 2,
        "errors": 0,
        "has_more": True,
        "next_prefix_cursor": 1,
    }
    mock_delay.assert_called_once_with(
        str(org_a),
        include_org_prefixes=True,
        prefix_cursor=1,
        batch_size=2,
        max_batches=1,
    )
    assert fake_client.keys == {prefix1_key}


@pytest.mark.parametrize(
    "side_effect",
    [
        [RuntimeError("boom"), None, None],
        [None, RuntimeError("boom"), None],
        [None, None, RuntimeError("boom")],
    ],
)
def test_enqueue_failure_isolation_continues_remaining_tasks(monkeypatch, side_effect):
    from simulate.services import erasure
    from simulate.tasks.environment_erasure import (
        purge_organization_environment_storage_task,
    )

    monkeypatch.setattr(erasure, "HOSTED_RUNNER_JOB_ERASE_CHUNK_SIZE", 2)
    org_id = str(uuid.uuid4())
    exec_ids = ["exec-0", "exec-1", "exec-2"]

    with patch.object(
        purge_organization_environment_storage_task,
        "delay",
        side_effect=side_effect,
    ) as mock_delay:
        erasure._enqueue_organization_environment_purge(
            org_id, test_execution_ids=exec_ids
        )

    assert mock_delay.call_args_list == [
        call(org_id),
        call(
            org_id,
            include_org_prefixes=False,
            test_execution_ids=["exec-0", "exec-1"],
        ),
        call(org_id, include_org_prefixes=False, test_execution_ids=["exec-2"]),
    ]


def test_purge_with_include_org_prefixes_false_preserves_org_keys():
    from simulate.services.erasure import (
        ENVIRONMENT_STORAGE_PREFIXES,
        purge_organization_environment_storage,
    )

    org_a = uuid.uuid4()
    exec_a = uuid.uuid4()
    org_key = f"{ENVIRONMENT_STORAGE_PREFIXES[0]}{org_a}/job-1/keep.tar.gz"
    exec_key = f"harness-bundles/hosted-runner-jobs/{exec_a}/bundle.tar.gz"
    fake_client = _FakeStorageClient([org_key, exec_key])

    with patch(
        "simulate.services.erasure.get_storage_client", return_value=fake_client
    ):
        result = purge_organization_environment_storage(
            org_a, include_org_prefixes=False, test_execution_ids=[str(exec_a)]
        )

    assert result == {
        "removed": 1,
        "errors": 0,
        "has_more": False,
        "next_prefix_cursor": None,
    }
    assert fake_client.keys == {org_key}


def test_purge_hosted_runner_job_only_in_private_bucket():
    from simulate.services.erasure import purge_organization_environment_storage

    org_a = uuid.uuid4()
    exec_a = uuid.uuid4()
    exec_key = f"harness-bundles/hosted-runner-jobs/{exec_a}/bundle.tar.gz"
    fake_client = _FakeStorageClient([exec_key])
    assert fake_client.buckets == {PRIVATE_BUCKET: {exec_key}, UPLOAD_BUCKET: set()}

    with patch(
        "simulate.services.erasure.get_storage_client", return_value=fake_client
    ):
        result = purge_organization_environment_storage(
            org_a, include_org_prefixes=False, test_execution_ids=[str(exec_a)]
        )

    assert result == {
        "removed": 1,
        "errors": 0,
        "has_more": False,
        "next_prefix_cursor": None,
    }
    assert fake_client.keys == set()
    assert (
        PRIVATE_BUCKET,
        f"harness-bundles/hosted-runner-jobs/{exec_a}/",
    ) in fake_client.listed


def test_purge_hosted_runner_job_only_in_upload_bucket():
    from simulate.services.erasure import purge_organization_environment_storage

    org_a = uuid.uuid4()
    exec_a = uuid.uuid4()
    legacy_exec_key = f"harness-bundles/hosted-runner-jobs/{exec_a}/legacy.tar.gz"
    fake_client = _FakeStorageClient([], legacy_keys=[legacy_exec_key])
    assert fake_client.buckets == {
        PRIVATE_BUCKET: set(),
        UPLOAD_BUCKET: {legacy_exec_key},
    }

    with patch(
        "simulate.services.erasure.get_storage_client", return_value=fake_client
    ):
        result = purge_organization_environment_storage(
            org_a, include_org_prefixes=False, test_execution_ids=[str(exec_a)]
        )

    assert result == {
        "removed": 1,
        "errors": 0,
        "has_more": False,
        "next_prefix_cursor": None,
    }
    assert fake_client.keys == set()
    assert (
        UPLOAD_BUCKET,
        f"harness-bundles/hosted-runner-jobs/{exec_a}/",
    ) in fake_client.listed


def test_purge_hosted_runner_job_resumes_between_private_and_upload_buckets():
    """Resuming between the private-bucket pass and upload-bucket pass of the same
    hosted-runner-job prefix neither skips the upload pass nor repeats the private pass."""
    from simulate.services.erasure import purge_organization_environment_storage

    org_a = uuid.uuid4()
    exec_a = uuid.uuid4()
    prefix = f"harness-bundles/hosted-runner-jobs/{exec_a}/"
    private_key = f"{prefix}private.tar.gz"
    legacy_key = f"{prefix}legacy.tar.gz"
    fake_client = _FakeStorageClient([private_key], legacy_keys=[legacy_key])

    with patch(
        "simulate.services.erasure.get_storage_client", return_value=fake_client
    ):
        first = purge_organization_environment_storage(
            org_a,
            include_org_prefixes=False,
            test_execution_ids=[str(exec_a)],
            batch_size=1,
            max_batches=1,
        )

    assert first == {
        "removed": 1,
        "errors": 0,
        "has_more": True,
        "next_prefix_cursor": 1,
    }
    assert fake_client.buckets == {
        PRIVATE_BUCKET: set(),
        UPLOAD_BUCKET: {legacy_key},
    }
    assert fake_client.listed == [(PRIVATE_BUCKET, prefix)]

    fake_client.listed.clear()
    with patch(
        "simulate.services.erasure.get_storage_client", return_value=fake_client
    ):
        second = purge_organization_environment_storage(
            org_a,
            include_org_prefixes=False,
            test_execution_ids=[str(exec_a)],
            prefix_cursor=first["next_prefix_cursor"],
            batch_size=1,
            max_batches=1,
        )

    assert second == {
        "removed": 1,
        "errors": 0,
        "has_more": False,
        "next_prefix_cursor": None,
    }
    assert fake_client.keys == set()
    assert fake_client.listed == [(UPLOAD_BUCKET, prefix)]


@pytest.mark.django_db
def test_hard_erase_organization_removes_org_project_and_call_scoped_recordings(
    django_capture_on_commit_callbacks,
):
    from model_hub.models.ai_model import AIModel
    from simulate.models.scenarios import Scenarios
    from simulate.models.test_execution import CallExecution, CallExecutionSnapshot
    from simulate.tasks.environment_erasure import (
        purge_organization_environment_storage_task,
    )
    from tracer.models.project import Project

    org_a = Organization.objects.create(name="Recording Erase Target Org")
    ws_a = Workspace.objects.create(name="Default", organization=org_a, is_default=True)
    proj_a = Project.with_simulation.create(
        name="Target Project",
        organization=org_a,
        workspace=ws_a,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    rt_a = RunTest._base_manager.create(
        name="Target Run", organization=org_a, workspace=ws_a
    )
    exec_a = TestExecution._base_manager.create(run_test=rt_a)
    scenario_a = Scenarios._base_manager.create(
        name="Target Scenario", source="test", organization=org_a, workspace=ws_a
    )
    provider_call_a = f"vapi-call-{uuid.uuid4().hex[:12]}"
    snapshot_provider_call_a = f"retell-snap-{uuid.uuid4().hex[:12]}"
    call_a = CallExecution._base_manager.create(
        test_execution=exec_a,
        scenario=scenario_a,
        service_provider_call_id=provider_call_a,
    )
    CallExecutionSnapshot._base_manager.create(
        call_execution=call_a,
        rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
        service_provider_call_id=snapshot_provider_call_a,
    )

    org_b = Organization.objects.create(name="Recording Erase Bystander Org")
    ws_b = Workspace.objects.create(name="Default", organization=org_b, is_default=True)
    proj_b = Project.with_simulation.create(
        name="Bystander Project",
        organization=org_b,
        workspace=ws_b,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    rt_b = RunTest._base_manager.create(
        name="Bystander Run", organization=org_b, workspace=ws_b
    )
    exec_b = TestExecution._base_manager.create(run_test=rt_b)
    scenario_b = Scenarios._base_manager.create(
        name="Bystander Scenario", source="test", organization=org_b, workspace=ws_b
    )
    call_b = CallExecution._base_manager.create(
        test_execution=exec_b, scenario=scenario_b
    )

    base_url = f"https://storage.googleapis.com/{UPLOAD_BUCKET}"
    room_b = f"room-b-{uuid.uuid4().hex[:10]}"
    cust_b = f"cust-b-{uuid.uuid4().hex[:10]}"
    # Unreferenced URL, room, customer_call_id, and metadata fields do not
    # drive deletion: only call IDs and provider call IDs that pass the
    # ownership check are collected.
    CallExecution._base_manager.create(
        test_execution=exec_a,
        scenario=scenario_a,
        customer_call_id=cust_b,
        recording_url=f"{base_url}/alk-sim/recordings/{org_b.id}/{call_b.id}/combined/b.wav",
        stereo_recording_url=f"{base_url}/call-recordings/{call_b.id}/1700000000_b.mp3",
        call_metadata={
            "alk_recording_artifacts": {
                "stereo": {
                    "object_key": f"alk-sim/recordings/{call_b.id}/combined/b-meta.wav"
                }
            }
        },
        provider_call_data={"livekit": {"room_name": room_b}},
    )

    # Separate audio tracks stored under call_id and service_provider_call_id
    # (none referenced in recording_url) are removed by prefix.
    org_a_recording_keys = [
        f"alk-sim/recordings/{org_a.id}/{call_a.id}/combined/a.wav",
        f"call-recordings/{org_a.id}/{call_a.id}/1700000000_recording.mp3",
        f"call-recordings/{proj_a.id}/vapi/{call_a.id}/stereo.wav",
        f"alk-sim/recordings/{call_a.id}/combined/track-1.wav",
        f"alk-sim/recordings/{call_a.id}/stereo/track-2.wav",
        f"call-recordings/{call_a.id}/1700000000_mono.mp3",
        f"call-recordings/{call_a.id}/1700000000_stereo.mp3",
        f"call-recordings/unknown-project/vapi/{call_a.id}/v1-recording.wav",
        f"call-recordings/unknown-project/retell/{call_a.id}/stereo.wav",
        f"call-recordings/unknown-project/eleven_labs/{call_a.id}/mono.mp3",
        f"call-recordings/unknown-project/twilio/{call_a.id}/mono.mp3",
        f"call-recordings/{provider_call_a}/track-1.mp3",
        f"call-recordings/{provider_call_a}/track-2.wav",
        f"call-recordings/{snapshot_provider_call_a}/old-track.mp3",
    ]
    org_b_recording_keys = [
        f"alk-sim/recordings/{org_b.id}/{call_b.id}/combined/b.wav",
        f"call-recordings/{org_b.id}/{call_b.id}/b.mp3",
        f"call-recordings/{proj_b.id}/vapi/{call_b.id}/b.wav",
        f"alk-sim/recordings/{call_b.id}/combined/b-meta.wav",
        f"call-recordings/{call_b.id}/1700000000_b.mp3",
        f"call-recordings/{room_b}/egress-1/room.mp3",
        f"call-recordings/{cust_b}/1700000000_cust.mp3",
    ]

    fake_client = _FakeStorageClient(org_a_recording_keys + org_b_recording_keys)
    enqueued: list[tuple[tuple, dict]] = []

    def _capture_delay(*args, **kwargs):
        enqueued.append((args, kwargs))

    with (
        patch("simulate.services.erasure.get_storage_client", return_value=fake_client),
        patch.object(
            purge_organization_environment_storage_task,
            "delay",
            side_effect=_capture_delay,
        ),
    ):
        with django_capture_on_commit_callbacks(execute=True):
            hard_erase_organization(org_a)

        idx = 0
        while idx < len(enqueued):
            args, kwargs = enqueued[idx]
            idx += 1
            purge_organization_environment_storage_task(*args, **kwargs)

    assert fake_client.keys == set(org_b_recording_keys)


@pytest.mark.django_db
def test_hard_erase_organization_skips_colliding_and_shared_provider_call_ids(
    django_capture_on_commit_callbacks,
):
    from model_hub.models.ai_model import AIModel
    from simulate.models.scenarios import Scenarios
    from simulate.models.test_execution import CallExecution, CallExecutionSnapshot
    from simulate.tasks.environment_erasure import (
        purge_organization_environment_storage_task,
    )
    from tracer.models.project import Project

    org_a = Organization.objects.create(name="Provider Filter Target Org")
    ws_a = Workspace.objects.create(name="Default", organization=org_a, is_default=True)
    rt_a = RunTest._base_manager.create(
        name="Target Run", organization=org_a, workspace=ws_a
    )
    exec_a = TestExecution._base_manager.create(run_test=rt_a)
    scenario_a = Scenarios._base_manager.create(
        name="Target Scenario", source="test", organization=org_a, workspace=ws_a
    )

    org_b = Organization.objects.create(name="Provider Filter Bystander Org")
    ws_b = Workspace.objects.create(name="Default", organization=org_b, is_default=True)
    proj_b = Project.with_simulation.create(
        name="Bystander Project",
        organization=org_b,
        workspace=ws_b,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    rt_b = RunTest._base_manager.create(
        name="Bystander Run", organization=org_b, workspace=ws_b
    )
    exec_b = TestExecution._base_manager.create(run_test=rt_b)
    scenario_b = Scenarios._base_manager.create(
        name="Bystander Scenario", source="test", organization=org_b, workspace=ws_b
    )
    shared_call_pid = "shared-provider-call-1"
    shared_snap_pid = "shared-snapshot-call-2"
    call_b = CallExecution._base_manager.create(
        test_execution=exec_b,
        scenario=scenario_b,
        service_provider_call_id=shared_call_pid,
    )
    snap_b = CallExecutionSnapshot._base_manager.create(
        call_execution=call_b,
        rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
        service_provider_call_id=shared_snap_pid,
    )

    owned_pid = f"owned-provider-call-{uuid.uuid4().hex[:10]}"
    skipped_provider_ids = [
        str(proj_b.id),
        str(org_b.id),
        str(call_b.id),
        str(snap_b.id),
        shared_call_pid,
        shared_snap_pid,
        "unknown-project",
        "../escape",
    ]
    for pid in [*skipped_provider_ids, owned_pid]:
        CallExecution._base_manager.create(
            test_execution=exec_a,
            scenario=scenario_a,
            service_provider_call_id=pid,
        )

    owned_keys = [
        f"call-recordings/{owned_pid}/track-1.mp3",
        f"call-recordings/{owned_pid}/track-2.mp3",
    ]
    preserved_keys = [
        f"call-recordings/{proj_b.id}/vapi/{call_b.id}/keep.wav",
        f"call-recordings/{org_b.id}/{call_b.id}/keep.mp3",
        f"call-recordings/{call_b.id}/keep.mp3",
        f"call-recordings/{snap_b.id}/keep.mp3",
        f"call-recordings/{shared_call_pid}/keep.mp3",
        f"call-recordings/{shared_snap_pid}/keep.mp3",
        f"call-recordings/unknown-project/vapi/{call_b.id}/keep.wav",
    ]

    fake_client = _FakeStorageClient(owned_keys + preserved_keys)
    enqueued: list[tuple[tuple, dict]] = []

    def _capture_delay(*args, **kwargs):
        enqueued.append((args, kwargs))

    with (
        patch("simulate.services.erasure.get_storage_client", return_value=fake_client),
        patch.object(
            purge_organization_environment_storage_task,
            "delay",
            side_effect=_capture_delay,
        ),
    ):
        with django_capture_on_commit_callbacks(execute=True):
            hard_erase_organization(org_a)

        idx = 0
        while idx < len(enqueued):
            args, kwargs = enqueued[idx]
            idx += 1
            purge_organization_environment_storage_task(*args, **kwargs)

    assert fake_client.keys == set(preserved_keys)


def test_purge_continues_later_batches_in_same_prefix_after_single_stuck_file():
    from simulate.services.erasure import (
        ENVIRONMENT_STORAGE_PREFIXES,
        EnvironmentStoragePurgeError,
        purge_organization_environment_storage,
    )

    org_a = uuid.uuid4()
    prefix0 = f"{ENVIRONMENT_STORAGE_PREFIXES[0]}{org_a}/"
    prefix1 = f"{ENVIRONMENT_STORAGE_PREFIXES[1]}{org_a}/"
    stuck_key = f"{prefix0}job-1/0-stuck.tar.gz"
    ok_1 = f"{prefix0}job-1/1-ok.tar.gz"
    ok_2 = f"{prefix0}job-1/2-ok.tar.gz"
    ok_3 = f"{prefix0}job-1/3-ok.tar.gz"
    fake_client = _FakeStorageClient(
        [stuck_key, ok_1, ok_2, ok_3],
        fail_keys={stuck_key: "InternalError"},
    )

    with patch(
        "simulate.services.erasure.get_storage_client", return_value=fake_client
    ):
        with pytest.raises(EnvironmentStoragePurgeError) as exc_info:
            purge_organization_environment_storage(org_a, batch_size=2)

    assert exc_info.value.result["removed"] == 3
    assert exc_info.value.result["errors"] == 1
    assert exc_info.value.failed_prefixes == (prefix0,)
    assert fake_client.keys == {stuck_key}

    # When an entire batch fails (nothing removed), stop that prefix early
    # while still cleaning subsequent prefixes.
    stuck_a = f"{prefix0}job-2/0-stuck.tar.gz"
    stuck_b = f"{prefix0}job-2/1-stuck.tar.gz"
    later_in_same_prefix = f"{prefix0}job-2/2-later.tar.gz"
    later_prefix_key = f"{prefix1}job-2/3-ok.tar.gz"
    all_fail_client = _FakeStorageClient(
        [stuck_a, stuck_b, later_in_same_prefix, later_prefix_key],
        fail_keys={stuck_a: "InternalError", stuck_b: "InternalError"},
    )

    with patch(
        "simulate.services.erasure.get_storage_client", return_value=all_fail_client
    ):
        with pytest.raises(EnvironmentStoragePurgeError) as whole_batch_exc:
            purge_organization_environment_storage(org_a, batch_size=2)

    assert whole_batch_exc.value.failed_prefixes == (prefix0,)
    assert all_fail_client.keys == {stuck_a, stuck_b, later_in_same_prefix}


def test_purge_continues_other_prefixes_when_one_prefix_list_errors_and_retries():
    from minio.error import S3Error

    from simulate.services.erasure import (
        ENVIRONMENT_STORAGE_PREFIXES,
        purge_organization_environment_storage,
    )

    org_a = uuid.uuid4()
    failing_prefix = f"{ENVIRONMENT_STORAGE_PREFIXES[0]}{org_a}/"
    later_prefix = f"{ENVIRONMENT_STORAGE_PREFIXES[1]}{org_a}/"
    failing_key = f"{failing_prefix}job-1/a.tar.gz"
    later_key = f"{later_prefix}job-1/b.tar.gz"
    recording_key = f"alk-sim/recordings/{org_a}/call-1/combined/audio.wav"

    class _FlakyListClient(_FakeStorageClient):
        def __init__(self, keys: list[str]) -> None:
            super().__init__(keys)
            self.failed_once = False

        def list_objects(self, bucket_name, prefix="", recursive=True):
            if (
                bucket_name == PRIVATE_BUCKET
                and prefix == failing_prefix
                and not self.failed_once
            ):
                self.failed_once = True
                raise S3Error(
                    code="InternalError",
                    message="transient storage failure",
                    resource=bucket_name,
                    request_id="req-1",
                    host_id="host-1",
                    response=None,
                )
            return super().list_objects(bucket_name, prefix=prefix, recursive=recursive)

    fake_client = _FlakyListClient([failing_key, later_key, recording_key])

    with patch(
        "simulate.services.erasure.get_storage_client", return_value=fake_client
    ):
        with pytest.raises(RuntimeError):
            purge_organization_environment_storage(org_a)

        # Later prefixes were cleaned despite the first prefix failing.
        assert fake_client.keys == {failing_key}

        # Retry finishes the failed prefix.
        result = purge_organization_environment_storage(org_a)

    assert result == {
        "removed": 1,
        "errors": 0,
        "has_more": False,
        "next_prefix_cursor": None,
    }
    assert fake_client.keys == set()


@pytest.mark.django_db
def test_purge_task_requeues_later_prefixes_even_when_current_window_has_errors():
    from simulate.services.erasure import ENVIRONMENT_STORAGE_PREFIXES
    from simulate.tasks.environment_erasure import (
        purge_organization_environment_storage_task,
    )

    org_a = uuid.uuid4()
    failing_key = f"{ENVIRONMENT_STORAGE_PREFIXES[0]}{org_a}/job-1/stuck.tar.gz"
    later_key = f"{ENVIRONMENT_STORAGE_PREFIXES[1]}{org_a}/job-1/ok.tar.gz"
    fake_client = _FakeStorageClient(
        [failing_key, later_key], fail_keys={failing_key: "InternalError"}
    )

    with (
        patch("simulate.services.erasure.get_storage_client", return_value=fake_client),
        patch.object(
            purge_organization_environment_storage_task, "delay"
        ) as mock_delay,
    ):
        with pytest.raises(RuntimeError, match="Failed to remove 1"):
            purge_organization_environment_storage_task(
                str(org_a), batch_size=1, max_batches=1
            )

        assert mock_delay.call_count == 1
        requeue_args, requeue_kwargs = mock_delay.call_args
        assert requeue_args == (str(org_a),)
        assert requeue_kwargs["prefix_cursor"] >= 1

        # Temporal retry attempts do not enqueue duplicate continuations.
        mock_delay.reset_mock()
        with (
            patch(
                "simulate.tasks.environment_erasure.activity.in_activity",
                return_value=True,
            ),
            patch(
                "simulate.tasks.environment_erasure.activity.info",
                return_value=SimpleNamespace(attempt=2),
            ),
            pytest.raises(RuntimeError, match="Failed to remove 1"),
        ):
            purge_organization_environment_storage_task(
                str(org_a), batch_size=1, max_batches=1
            )
        mock_delay.assert_not_called()

        # Running the requeued continuation cleans the later prefix.
        continuation = purge_organization_environment_storage_task(
            *requeue_args, **requeue_kwargs
        )

    assert continuation["errors"] == 0
    assert fake_client.keys == {failing_key}


def test_purge_continues_other_prefixes_when_remove_objects_raises_storage_error():
    from minio.error import S3Error

    from simulate.services.erasure import (
        ENVIRONMENT_STORAGE_PREFIXES,
        EnvironmentStoragePurgeError,
        purge_organization_environment_storage,
    )

    org_a = uuid.uuid4()
    failing_key = f"{ENVIRONMENT_STORAGE_PREFIXES[0]}{org_a}/job-1/a.tar.gz"
    later_key = f"{ENVIRONMENT_STORAGE_PREFIXES[1]}{org_a}/job-1/b.tar.gz"

    class _FlakyRemoveClient(_FakeStorageClient):
        def __init__(self, keys: list[str]) -> None:
            super().__init__(keys)
            self.failed_once = False

        def remove_objects(self, bucket_name, delete_object_list):
            objs = list(delete_object_list)
            names = [
                getattr(obj, "_name", None) or getattr(obj, "name", None)
                for obj in objs
            ]
            if failing_key in names and not self.failed_once:
                self.failed_once = True
                raise S3Error(
                    code="InternalError",
                    message="transient remove failure",
                    resource=bucket_name,
                    request_id="req-2",
                    host_id="host-2",
                    response=None,
                )
            return super().remove_objects(bucket_name, objs)

    fake_client = _FlakyRemoveClient([failing_key, later_key])

    with patch(
        "simulate.services.erasure.get_storage_client", return_value=fake_client
    ):
        with pytest.raises(EnvironmentStoragePurgeError) as exc_info:
            purge_organization_environment_storage(org_a)

        assert exc_info.value.failed_prefixes == (
            f"{ENVIRONMENT_STORAGE_PREFIXES[0]}{org_a}/",
        )
        assert fake_client.keys == {failing_key}

        result = purge_organization_environment_storage(org_a)

    assert result["errors"] == 0
    assert fake_client.keys == set()


def test_enqueue_chunks_recording_scopes_independently(monkeypatch):
    from simulate.services import erasure
    from simulate.tasks.environment_erasure import (
        purge_organization_environment_storage_task,
    )
    from tracer.models.observability_provider import ProviderChoices

    for choice in ProviderChoices.values:
        assert str(choice).lower() in erasure.UNKNOWN_PROJECT_RECORDING_PROVIDERS
    assert "unknown-provider" in erasure.UNKNOWN_PROJECT_RECORDING_PROVIDERS
    assert (
        erasure.CALL_RECORDING_ERASE_CHUNK_SIZE
        * (2 + len(erasure.UNKNOWN_PROJECT_RECORDING_PROVIDERS))
        <= 500
    )

    monkeypatch.setattr(erasure, "PROJECT_RECORDING_ERASE_CHUNK_SIZE", 2)
    monkeypatch.setattr(erasure, "CALL_RECORDING_ERASE_CHUNK_SIZE", 2)
    monkeypatch.setattr(erasure, "PROVIDER_CALL_RECORDING_ERASE_CHUNK_SIZE", 2)
    org_id = str(uuid.uuid4())

    with patch.object(
        purge_organization_environment_storage_task, "delay"
    ) as mock_delay:
        erasure._enqueue_organization_environment_purge(
            org_id,
            project_ids=["p0", "p1", "p2"],
            call_ids=["c0", "c1", "c2"],
            provider_call_ids=["v0", "v1", "v2"],
        )

    assert mock_delay.call_args_list == [
        call(org_id),
        call(org_id, include_org_prefixes=False, project_ids=["p0", "p1"]),
        call(org_id, include_org_prefixes=False, project_ids=["p2"]),
        call(org_id, include_org_prefixes=False, call_ids=["c0", "c1"]),
        call(org_id, include_org_prefixes=False, call_ids=["c2"]),
        call(org_id, include_org_prefixes=False, provider_call_ids=["v0", "v1"]),
        call(org_id, include_org_prefixes=False, provider_call_ids=["v2"]),
    ]
