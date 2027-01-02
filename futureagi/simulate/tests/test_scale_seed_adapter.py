"""Real Django ORM integration tests for load/scale_runner/seed_adapter.py."""

from __future__ import annotations

import json
import pathlib
import sys
import uuid
from unittest import mock

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from load.locustfiles import common, j3_scenario_generation  # noqa: E402
from load.scale_runner import seed_adapter  # noqa: E402

from accounts.models import Organization, User  # noqa: E402
from model_hub.models.develop_dataset import Row  # noqa: E402
from simulate.models import (  # noqa: E402
    AgentDefinition,
    CallExecution,
    TestExecution,
)
from simulate.serializers.harness_job import HarnessJobInfoSerializer  # noqa: E402
from simulate.serializers.requests.scenarios import (  # noqa: E402
    ScenarioCreateRequestSerializer,
)
from simulate.services.harness_versioning.locked_versions import (  # noqa: E402
    MIN_TEST_TASKS,
    TaskSplit,
)
from simulate.services.rl_sessions import (  # noqa: E402
    Playable,
    _staged_archives,
    ready_suites,
    release_roster,
)
from tracer.services.simulation_investigation import (  # noqa: E402
    debug_failures_refusal,
)

pytestmark = pytest.mark.django_db


class _FakeMinioResponse:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self) -> bytes:
        return self._data

    def close(self) -> None:
        return None

    def release_conn(self) -> None:
        return None


class _FakeMinioClient:
    def __init__(self, store: dict[tuple[str, str], bytes]) -> None:
        self.store = store

    def bucket_exists(self, _bucket_name: str) -> bool:
        return True

    def put_object(
        self,
        bucket_name: str,
        object_name: str,
        data: object,
        length: int,
        **_kw: object,
    ) -> None:
        raw = data.read(length) if hasattr(data, "read") else bytes(data)  # type: ignore[arg-type]
        self.store[(bucket_name, object_name)] = raw

    def get_object(self, bucket_name: str, object_name: str) -> _FakeMinioResponse:
        key = (bucket_name, object_name)
        if key not in self.store:
            raise KeyError(f"missing object {key}")
        return _FakeMinioResponse(self.store[key])


def _seed(
    tmp_path: pathlib.Path,
    journey: str,
    *,
    num_orgs: int = 1,
    storage_store: dict[tuple[str, str], bytes] | None = None,
) -> dict:
    manifest_out = tmp_path / f"{journey}-manifest.json"
    storage_out = tmp_path / f"{journey}-storage.json"
    fake_client = _FakeMinioClient(storage_store if storage_store is not None else {})
    with (
        mock.patch.object(seed_adapter, "_bootstrap_django", return_value=None),
        mock.patch(
            "tfc.utils.storage_client.get_storage_client",
            return_value=fake_client,
        ),
        mock.patch(
            "simulate.services.hosted_harness_gateway.get_storage_client",
            return_value=fake_client,
        ),
    ):
        manifest = seed_adapter.seed_all(
            journey=journey,
            num_orgs=num_orgs,
            seed=101,
            manifest_out=manifest_out,
            storage_state_out=storage_out,
            frontend_origin="http://frontend:8080",
            reset_first=True,
        )
    assert manifest_out.is_file()
    assert storage_out.is_file()
    return manifest


def test_seed_all_creates_valid_agent_j3_dataset_j4_debug_and_j7_rl_release(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FUTURE_AGI_SCALE_STACK", raising=False)
    with pytest.raises(RuntimeError, match="FUTURE_AGI_SCALE_STACK"):
        seed_adapter.reset_synthetic_orgs()

    monkeypatch.setenv("FUTURE_AGI_SCALE_STACK", "1")
    # Unrelated org must survive synthetic reset.
    bystander_org = Organization.objects.create(name="bystander-real-org")

    # J3: AgentDefinition.inbound is set and source dataset satisfies >=10 rows.
    j3_manifest = _seed(tmp_path, "j3", num_orgs=1)
    j3_org = j3_manifest["orgs"][0]
    agent_def = AgentDefinition.objects.get(id=j3_org["agent_definition_id"])
    assert agent_def.inbound is True
    assert (
        Row.objects.filter(
            dataset_id=j3_org["scenario_dataset_id"], deleted=False
        ).count()
        >= ScenarioCreateRequestSerializer._no_of_rows_min()
    )
    user = User.objects.select_related("organization").get(email=j3_org["user_email"])
    fake_request = mock.Mock(user=user, organization=user.organization)
    serializer = ScenarioCreateRequestSerializer(
        data=j3_scenario_generation.build_create_scenario_payload(j3_org),
        context={"request": fake_request},
    )
    assert serializer.is_valid(), serializer.errors

    # J4: seeded TestExecution satisfies >=15 connected calls and >=1 failing call (no 409).
    j4_manifest = _seed(tmp_path, "j4", num_orgs=2)
    j4_org = j4_manifest["orgs"][0]
    assert j4_org["role"] == "heavy"
    assert j4_manifest["orgs"][1]["role"] == "normal"
    execution = TestExecution.objects.get(id=j4_org["debug_test_execution_id"])
    assert (
        CallExecution.objects.filter(test_execution=execution, deleted=False).count()
        >= 15
    )
    assert debug_failures_refusal(execution) is None

    # J7: ready_suites yields scale_rl_env@scale_v1 with >=MIN_TEST_TASKS test tasks,
    # >=1 train task, harness-releases/ private keys, and stageable MinIO archives.
    storage_store: dict[tuple[str, str], bytes] = {}
    j7_manifest = _seed(tmp_path, "j7", num_orgs=1, storage_store=storage_store)
    j7_org = j7_manifest["orgs"][0]
    assert j7_org["rl_env_name"] == seed_adapter.SCALE_RL_DEPLOYMENT
    matched_suites = list(
        ready_suites(
            environment_name_filter=seed_adapter.SCALE_RL_ENV_NAME,
            suite_name_filter=seed_adapter.SCALE_RL_SUITE_NAME,
        )
    )
    assert len(matched_suites) == 1
    suite_rel = matched_suites[0]
    assert suite_rel.environment.object_key.startswith(
        "harness-releases/system/environment/"
    )
    assert suite_rel.object_key.startswith("harness-releases/system/suite/")
    with mock.patch(
        "simulate.services.harness_releases.get_storage_client",
        return_value=_FakeMinioClient(storage_store),
    ):
        staged = _staged_archives(Playable.of_release(suite_rel))
    assert len(staged) == 2
    assert all(len(body) > 0 for _, _, body in staged)
    roster = release_roster(suite_rel)
    train_tasks = [k for k, split in roster.items() if split == TaskSplit.TRAIN]
    test_tasks = [k for k, split in roster.items() if split == TaskSplit.TEST]
    assert len(test_tasks) >= MIN_TEST_TASKS
    assert len(train_tasks) >= 1
    assert j7_org["rl_task_handle"] in train_tasks

    # J1/smoke response shape contract: HarnessJobInfoSerializer uses job.job_id.
    assert "job_id" in HarnessJobInfoSerializer().fields
    job_uuid = str(uuid.uuid4())
    payload = json.dumps(
        {
            "job": {"job_id": job_uuid, "run_id": str(uuid.uuid4())},
            "status": {"state": "queued"},
        }
    ).encode("utf-8")
    assert common.extract_job_id(payload) == job_uuid
    assert common.extract_job_state(payload) == "queued"

    # Reset deletes synthetic orgs without touching non-scale orgs.
    removed = seed_adapter.reset_synthetic_orgs()
    assert removed >= 1
    assert Organization.objects.filter(id=bystander_org.id).exists()
    assert not User.objects.filter(
        email__endswith=f"@{seed_adapter.SCALE_EMAIL_DOMAIN}"
    ).exists()
