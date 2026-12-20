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


class _FakeStorageClient:
    def __init__(
        self, keys: list[str], *, fail_keys: dict[str, str] | None = None
    ) -> None:
        self.keys: set[str] = set(keys)
        self.fail_keys: dict[str, str] = dict(fail_keys or {})
        self.listed_prefixes: list[str] = []
        self.removed_batches: list[list[str]] = []

    def list_objects(self, bucket_name: str, prefix: str = "", recursive: bool = True):
        self.listed_prefixes.append(prefix)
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
                errors.append(SimpleNamespace(name=key, code=self.fail_keys[key]))
            else:
                self.keys.discard(key)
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

    with patch(
        "simulate.services.erasure.get_storage_client", return_value=fake_client
    ):
        result = purge_organization_environment_storage(org_a, prefix_cursor=1)

    assert result == {
        "removed": 1,
        "errors": 0,
        "has_more": False,
        "next_prefix_cursor": None,
    }
    assert first_prefix not in fake_client.listed_prefixes
    assert fake_client.keys == {first_key}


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
