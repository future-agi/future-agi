"""Tests for blind policy_only evaluation of forked community Environment Hub entries."""

from __future__ import annotations

import hashlib
import io
import json
import re
import tarfile
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from django.test import RequestFactory, TestCase
from django.utils import timezone

from accounts.models import Organization, User, Workspace
from omega_hub.models import Publisher
from omega_hub.services import blocklist
from omega_hub.services.refs import semver_key
from simulate.models import (
    EnvHubEntry,
    EnvHubVersion,
    HarnessEnvironmentRelease,
    HarnessLockedVersion,
    HarnessLockedVersionMember,
    HarnessSuiteRelease,
    RlEvaluation,
    RlEvaluationTrial,
    RlSession,
)
from simulate.models.env_hub import (
    EnvHubAnswerExposure,
    EnvHubCertification,
    EnvHubEntryStatus,
    EnvHubPackaging,
    EnvHubVisibility,
)
from simulate.models.harness_versioning import HashKind, TaskSplit
from simulate.services import (
    harness_releases,
    rl_evaluations,
    rl_sessions,
    rl_test_trials,
    rl_ui_runs,
)
from simulate.services.env_hub import publishing
from simulate.services.harness_versioning.locked_versions import lock_version
from simulate.tests.test_harness_locked_versions import _environment, _scenarios, _suite
from simulate.tests.test_rl_evaluation_policy_only import (
    POLICY,
)
from simulate.tests.test_rl_evaluation_policy_only import (
    checkpoint as _checkpoint_fixture,
)
from simulate.tests.test_rl_evaluation_policy_only import (
    kicked as _kicked_fixture,
)
from simulate.tests.test_rl_evaluation_policy_only import (
    no_sleep as _no_sleep_fixture,
)
from simulate.tests.test_rl_evaluation_policy_only import (
    openai_tools as _openai_tools_fixture,
)
from simulate.tests.test_rl_front_door import (
    BASE,
    _Client,
    _key,
    trainer_client,
)
from simulate.tests.test_rl_front_door import (
    provider as _provider_fixture,
)
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db

provider = _provider_fixture
checkpoint = _checkpoint_fixture
kicked = _kicked_fixture
no_sleep = _no_sleep_fixture
openai_tools = _openai_tools_fixture

BLOCK_CATEGORY = "security issue"
PRIVATE_BLOCK_NOTE = "INTERNAL-BLOCK-NOTE-NEVER-LEAK-7741"
FIXTURE_DIGEST = "sha256:" + ("f" * 64)
SOURCE_PACKAGE_DIGEST = "sha256:" + ("a" * 64)
SOURCE_ARCHIVE_HEX = "b" * 64
SOURCE_ARCHIVE_SHA256 = f"sha256:{SOURCE_ARCHIVE_HEX}"
OPAQUE_TASK_ID_RE = re.compile(r"^[0-9a-f]{24}$")


@pytest.fixture(autouse=True)
def _base_settings(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = False
    settings.ENV_HUB_PUBLIC_PUBLISH = False
    settings.ENV_HUB_PRIVATE_PUBLISH = True


@pytest.fixture
def release_archives(monkeypatch) -> dict[str, bytes]:
    store: dict[str, bytes] = {}
    monkeypatch.setattr(harness_releases, "_upload", store.__setitem__)
    monkeypatch.setattr(harness_releases, "_download", store.__getitem__)
    return store


def _archive_directory(directory: Path) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for file_path in sorted(directory.rglob("*")):
            if file_path.is_file():
                payload = file_path.read_bytes()
                info = tarfile.TarInfo(name=file_path.relative_to(directory).as_posix())
                info.size = len(payload)
                info.mtime = 0
                info.mode = 0o644
                archive.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


def _write_sealed_manifest(
    directory: Path,
    manifest_filename: str,
    files: Mapping[str, bytes],
    manifest_fields: Mapping[str, Any],
) -> dict[str, Any]:
    directory.mkdir(parents=True, exist_ok=True)
    file_records: list[dict[str, Any]] = []
    for relative_path, content in sorted(files.items()):
        target = directory / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        file_records.append(
            {
                "path": relative_path,
                "sha256": hashlib.sha256(content).hexdigest(),
                "size": len(content),
            }
        )
    document: dict[str, Any] = {
        **dict(manifest_fields),
        "files": file_records,
    }
    document["digest"] = harness_releases._release_digest(document)
    (directory / manifest_filename).write_text(
        json.dumps(document, sort_keys=True), encoding="utf-8"
    )
    return document


def _build_env_release_dir(
    directory: Path,
    *,
    env_name: str,
) -> dict[str, Any]:
    files = {
        "tools.json": json.dumps(
            [
                {
                    "name": "lookup_order",
                    "description": "Look up an order.",
                    "mutates_state": False,
                    "parameters": {"type": "object", "properties": {}},
                }
            ]
        ).encode("utf-8"),
        "policy.json": json.dumps({"rules": []}).encode("utf-8"),
    }
    return _write_sealed_manifest(
        directory,
        "release.json",
        files,
        {
            "schema_version": harness_releases.ENVIRONMENT_RELEASE_SCHEMA,
            "name": env_name,
            "source": harness_releases.ENV_PACKAGE_SOURCE,
            "world_runtime": "env_package_world",
        },
    )


def _build_suite_release_dir(
    directory: Path,
    *,
    environment_digest: str,
    suite_name: str,
    scenario_specs: list[dict[str, str]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    scenario_entries: list[dict[str, Any]] = []
    files: dict[str, bytes] = {}
    personas: list[dict[str, Any]] = []

    for spec in scenario_specs:
        scenario_key = spec["key"]
        folder = f"scenarios/{scenario_key}"
        scenario_entries.append(
            {
                "key": scenario_key,
                "origin": "base",
                "path": folder,
                "use_case": spec.get("use_case", "support"),
                "title": spec["title"],
                "prompt": spec["prompt"],
                "rubric": spec["rubric"],
            }
        )
        files[f"{folder}/scenario.json"] = json.dumps(
            {
                "id": scenario_key,
                "title": spec["title"],
                "instruction": spec["prompt"],
                "rubric": spec["rubric"],
            }
        ).encode("utf-8")
        personas.append(
            {
                "scenario_key": scenario_key,
                "name": spec["persona_name"],
                "situation": spec["persona_situation"],
            }
        )

    files["proofs.json"] = json.dumps(
        {
            "parity_proof": {
                "engine": harness_releases.ENV_PACKAGE_PROOF_ENGINE,
                "parity_matched": True,
                "known_failure_matched": True,
                "fixture_digest": FIXTURE_DIGEST,
            }
        },
        sort_keys=True,
    ).encode("utf-8")
    files["provision.json"] = json.dumps({"personas": personas}, sort_keys=True).encode(
        "utf-8"
    )

    manifest = _write_sealed_manifest(
        directory,
        "suite.json",
        files,
        {
            "schema_version": harness_releases.SUITE_RELEASE_SCHEMA,
            "name": suite_name,
            "source": harness_releases.ENV_PACKAGE_SOURCE,
            "environment": {"digest": environment_digest},
            "scenarios": scenario_entries,
        },
    )
    return manifest, personas


def _make_scenario_specs(count: int, *, prefix: str = "comm") -> list[dict[str, str]]:
    return [
        {
            "key": f"{prefix}-task-{index:02d}-CANARYID-{index:02d}x7",
            "title": f"CANARY-TITLE-{prefix}-{index:02d}-91af",
            "prompt": f"CANARY-PROMPT-{prefix}-{index:02d}-secret-instruction",
            "rubric": f"CANARY-RUBRIC-{prefix}-{index:02d}-grading-secret",
            "persona_name": f"CANARY-PERSONA-{prefix}-{index:02d}",
            "persona_situation": f"CANARY-SITUATION-{prefix}-{index:02d}",
            "use_case": "support",
        }
        for index in range(count)
    ]


@dataclass
class CommunityForkBundle:
    author_org: Organization
    author_publisher: Publisher
    caller_org: Organization
    caller_workspace: Workspace
    caller_publisher: Publisher
    source_entry: EnvHubEntry
    source_version: EnvHubVersion
    source_env_release: HarnessEnvironmentRelease
    source_suite_release: HarnessSuiteRelease
    source_public_suite_release: HarnessSuiteRelease
    fork_entry: EnvHubEntry
    fork_version: EnvHubVersion
    fork_lock: HarnessLockedVersion
    env_name: str
    test_keys: list[str]
    held_out_canaries: list[str]


def _lock_fork_releases(
    *,
    user: User,
    workspace: Workspace,
    storage: Any,
    env_release: HarnessEnvironmentRelease,
    suite_release: HarnessSuiteRelease,
    train_keys: list[str],
    env_key: str | None = None,
) -> HarnessLockedVersion:
    environment = _environment(
        user, workspace, storage, key=env_key or f"fork-{uuid.uuid4().hex[:8]}"
    )
    _suite(environment, _scenarios(max(len(train_keys), 20)))
    lock_version(
        environment,
        environment_version_id=environment.environment_version_id,
        suite_version_id=environment.suite_version_id,
        user=user,
    )
    locked = HarnessLockedVersion.no_workspace_objects.get(environment=environment)
    for version, digest in (
        (locked.environment_version, env_release.digest),
        (locked.suite_version, suite_release.digest),
    ):
        version.hash = digest
        version.hash_kind = HashKind.RELEASE
        version.save(update_fields=["hash", "hash_kind"])
    # Ensure the fork's own lock has zero test tasks (train-only fork).
    HarnessLockedVersionMember.no_workspace_objects.filter(
        locked_version=locked
    ).update(split=TaskSplit.TRAIN)
    return HarnessLockedVersion.no_workspace_objects.select_related(
        "environment", "environment_version", "suite_version"
    ).get(id=locked.id)


def _create_community_fork_bundle(
    *,
    tmp_path: Path,
    user: User,
    workspace: Workspace,
    storage: Any,
    release_archives: dict[str, bytes],
    publisher_tier: str = Publisher.Tier.COMMUNITY,
    publisher_handle: str = "commpub",
    entry_name: str = "parcel-bench",
    env_release_name: str = "parcel_bench",
    scenario_count: int = 20,
    source_visibility: str = EnvHubVisibility.PUBLIC,
    package_digest: str = SOURCE_PACKAGE_DIGEST,
    archive_sha256: str = SOURCE_ARCHIVE_SHA256,
    fork_handle: str = "callerorg",
    fork_name: str | None = None,
    idempotency_key: str | None = None,
) -> CommunityForkBundle:
    clear_workspace_context()
    author_org = Organization.objects.create(name=f"Author Org {uuid.uuid4().hex[:8]}")
    author_ws = Workspace.objects.create(
        name=f"Author WS {uuid.uuid4().hex[:8]}",
        organization=author_org,
        created_by=user,
    )
    author_publisher, _ = Publisher.objects.get_or_create(
        handle=publisher_handle,
        defaults={
            "kind": Publisher.Kind.ORGANIZATION,
            "owner_org": author_org,
            "display_name": f"Publisher {publisher_handle}",
            "tier": publisher_tier,
        },
    )
    caller_publisher, _ = Publisher.objects.get_or_create(
        handle=fork_handle,
        defaults={
            "kind": Publisher.Kind.ORGANIZATION,
            "owner_org": workspace.organization,
            "display_name": f"Caller {fork_handle}",
            "tier": Publisher.Tier.COMMUNITY,
        },
    )

    build_root = tmp_path / f"build-{uuid.uuid4().hex[:8]}"
    env_dir = build_root / "env"
    full_suite_dir = build_root / "full_suite"
    pub_suite_dir = build_root / "pub_suite"

    env_manifest = _build_env_release_dir(env_dir, env_name=env_release_name)
    all_specs = _make_scenario_specs(
        scenario_count, prefix=entry_name.replace("-", "_")
    )
    full_manifest, full_personas = _build_suite_release_dir(
        full_suite_dir,
        environment_digest=env_manifest["digest"],
        suite_name=f"{env_release_name}_full",
        scenario_specs=all_specs,
    )

    with harness_releases.owned_by_organization(author_org):
        source_env_key = f"harness-releases/{author_org.id}/environment/{env_manifest['digest'].removeprefix('sha256:')}.tar.gz"
        release_archives[source_env_key] = _archive_directory(env_dir)
        source_env_release = HarnessEnvironmentRelease.no_workspace_objects.create(
            organization=author_org,
            workspace=author_ws,
            digest=env_manifest["digest"],
            name=env_release_name,
            object_key=source_env_key,
            manifest=env_manifest,
            tools=json.loads((env_dir / "tools.json").read_text(encoding="utf-8")),
            policy={"rules": []},
        )

        source_full_key = f"harness-releases/{author_org.id}/suite/{full_manifest['digest'].removeprefix('sha256:')}.tar.gz"
        release_archives[source_full_key] = _archive_directory(full_suite_dir)
        source_suite_release = HarnessSuiteRelease.no_workspace_objects.create(
            organization=author_org,
            workspace=author_ws,
            digest=full_manifest["digest"],
            name=f"{env_release_name}_full",
            environment=source_env_release,
            object_key=source_full_key,
            manifest=full_manifest,
            personas=full_personas,
        )

    roster = rl_sessions.release_roster(source_suite_release)
    test_keys = sorted(key for key, split in roster.items() if split == TaskSplit.TEST)
    train_keys = sorted(
        key for key, split in roster.items() if split == TaskSplit.TRAIN
    )

    train_specs = [spec for spec in all_specs if spec["key"] in set(train_keys)]
    if not train_specs:
        train_specs = all_specs[:1]
    pub_manifest, pub_personas = _build_suite_release_dir(
        pub_suite_dir,
        environment_digest=env_manifest["digest"],
        suite_name=f"{env_release_name}_public",
        scenario_specs=train_specs,
    )
    with harness_releases.owned_by_organization(author_org):
        source_pub_key = f"harness-releases/{author_org.id}/suite/{pub_manifest['digest'].removeprefix('sha256:')}.tar.gz"
        release_archives[source_pub_key] = _archive_directory(pub_suite_dir)
        source_public_suite_release = HarnessSuiteRelease.no_workspace_objects.create(
            organization=author_org,
            workspace=author_ws,
            digest=pub_manifest["digest"],
            name=f"{env_release_name}_public",
            environment=source_env_release,
            object_key=source_pub_key,
            manifest=pub_manifest,
            personas=pub_personas,
        )

    now = timezone.now()
    entry_owner_org = (
        author_org if source_visibility == EnvHubVisibility.PRIVATE else None
    )
    entry_owner_ws = (
        author_ws if source_visibility == EnvHubVisibility.PRIVATE else None
    )
    source_entry = EnvHubEntry.objects.create(
        publisher=author_publisher,
        name=entry_name,
        visibility=source_visibility,
        owner_org=entry_owner_org,
        owner_workspace=entry_owner_ws,
        title=f"Community {entry_name}",
        summary="Community environment with sealed held-out split.",
        status=EnvHubEntryStatus.LISTED,
    )
    source_version = EnvHubVersion.objects.create(
        entry=source_entry,
        version="1.0.0",
        semver_key=semver_key("1.0.0"),
        package_digest=package_digest,
        archive_sha256=archive_sha256,
        packaging_kind=EnvHubPackaging.PYTHON_WHEEL,
        runtime_kind="env_package_world",
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        domain="enterprise",
        modalities=["text", "tool"],
        task_count=len(all_specs),
        split_counts={"train": len(train_keys), "test": len(test_keys)},
        certification_status=EnvHubCertification.CERTIFIED,
        certified_at=now,
        answer_exposure=EnvHubAnswerExposure.WITHHELD,
        environment_release=source_env_release,
        suite_release=source_suite_release,
        public_suite_release=source_public_suite_release,
        environment_digest=source_env_release.digest,
        suite_digest=source_suite_release.digest,
        published_at=now,
    )
    source_entry.latest_version = source_version
    source_entry.save(update_fields=["latest_version"])

    fork_version, _ = publishing.fork_version(
        source_version,
        organization=workspace.organization,
        workspace=workspace,
        idempotency_key=idempotency_key or f"fork-{uuid.uuid4().hex}",
        actor=user,
        target_handle=caller_publisher.handle,
        target_name=fork_name,
    )
    fork_lock = _lock_fork_releases(
        user=user,
        workspace=workspace,
        storage=storage,
        env_release=fork_version.environment_release,
        suite_release=fork_version.suite_release,
        train_keys=train_keys,
    )

    test_key_set = set(test_keys)
    held_out_canaries: list[str] = []
    for spec in all_specs:
        if spec["key"] in test_key_set:
            held_out_canaries.extend(
                [
                    spec["key"],
                    spec["title"],
                    spec["prompt"],
                    spec["rubric"],
                    spec["persona_name"],
                    spec["persona_situation"],
                ]
            )

    return CommunityForkBundle(
        author_org=author_org,
        author_publisher=author_publisher,
        caller_org=workspace.organization,
        caller_workspace=workspace,
        caller_publisher=caller_publisher,
        source_entry=source_entry,
        source_version=source_version,
        source_env_release=source_env_release,
        source_suite_release=source_suite_release,
        source_public_suite_release=source_public_suite_release,
        fork_entry=fork_version.entry,
        fork_version=fork_version,
        fork_lock=fork_lock,
        env_name=env_release_name,
        test_keys=test_keys,
        held_out_canaries=held_out_canaries,
    )


def _walk_strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for key, item in value.items():
            yield str(key)
            yield from _walk_strings(item)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _walk_strings(item)


def _assert_no_canaries(payload: Any, canaries: list[str], *, context: str) -> None:
    serialized = json.dumps(payload, default=str)
    all_strings = list(_walk_strings(payload))
    for canary in canaries:
        assert canary not in serialized, f"Leaked {canary!r} in {context}"
        for text in all_strings:
            assert canary not in text, f"Leaked {canary!r} in {context}"


def _start_eval(client: _Client, env_name: str, body: dict[str, Any] | None = None):
    payload = {
        "env_name": env_name,
        "checkpoint_id": "ckpt-community-1",
        "mode": "policy_only",
        "policy": POLICY,
        **(body or {}),
    }
    with TestCase.captureOnCommitCallbacks(execute=True):
        return client.post(
            f"{BASE}/evaluations",
            json.dumps(payload),
            content_type="application/json",
        )


def _claim_trials(evaluation: RlEvaluation) -> list[RlEvaluationTrial]:
    with TestCase.captureOnCommitCallbacks(execute=True):
        rl_evaluations.advance_one(evaluation.id)
    return list(
        RlEvaluationTrial.no_workspace_objects.filter(
            evaluation=evaluation, state=RlEvaluationTrial.State.RUNNING
        ).order_by("trial_index", "task")
    )


def _play_all_trials(evaluation: RlEvaluation) -> RlEvaluation:
    for _ in range(50):
        claimed = _claim_trials(evaluation)
        if not claimed:
            break
        for trial in claimed:
            rl_test_trials.play_trial(str(trial.id), trial.claimed_at)
    evaluation.refresh_from_db()
    return evaluation


# --- 1. Flag gating (ENV_HUB_PUBLIC_PUBLISH) ------------------------------------------------


def test_flag_off_refuses_community_fork_when_authored_policy_only_off(
    tmp_path, user, workspace, storage, release_archives, kicked, settings
):
    settings.ENV_HUB_PUBLIC_PUBLISH = False
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = False
    bundle = _create_community_fork_bundle(
        tmp_path=tmp_path,
        user=user,
        workspace=workspace,
        storage=storage,
        release_archives=release_archives,
    )
    client = trainer_client(user, workspace, "user")

    response = _start_eval(client, bundle.env_name)

    assert response.status_code == 422
    payload = response.json()
    assert payload["error"] == "evaluation_mode_unavailable"
    assert not RlEvaluation.no_workspace_objects.exists()
    _assert_no_canaries(payload, bundle.held_out_canaries, context="flag_off_error")


def test_flag_off_does_not_redirect_to_community_source_when_authored_policy_only_on(
    tmp_path, user, workspace, storage, release_archives, kicked, settings
):
    settings.ENV_HUB_PUBLIC_PUBLISH = False
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = True
    bundle = _create_community_fork_bundle(
        tmp_path=tmp_path,
        user=user,
        workspace=workspace,
        storage=storage,
        release_archives=release_archives,
    )
    client = trainer_client(user, workspace, "user")

    response = _start_eval(client, bundle.env_name)

    assert response.status_code == 409
    assert response.json()["error"] == "evaluation_no_test_tasks"
    assert not RlEvaluation.no_workspace_objects.exists()


# --- 2. Flag ON: blind evaluation against source sealed suite + zero leak -------------------


def test_flag_on_evaluates_community_fork_against_source_sealed_suite_and_leaks_no_held_out_material(
    tmp_path,
    user,
    workspace,
    storage,
    release_archives,
    provider,
    checkpoint,
    kicked,
    settings,
):
    settings.ENV_HUB_PUBLIC_PUBLISH = True
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = False
    bundle = _create_community_fork_bundle(
        tmp_path=tmp_path,
        user=user,
        workspace=workspace,
        storage=storage,
        release_archives=release_archives,
    )
    assert len(bundle.test_keys) >= 4
    # Confirm the fork lock itself has zero test tasks.
    assert (
        sum(
            1
            for split in rl_sessions.Playable.of(bundle.fork_lock).roster.values()
            if split == TaskSplit.TEST
        )
        == 0
    )

    client = trainer_client(user, workspace, "user")

    # Verify _policy_target resolves directly to the community source's sealed releases.
    api_key = _key(workspace.organization, workspace, user, "user")
    direct_req = RequestFactory().post(f"{BASE}/evaluations")
    direct_req.organization = workspace.organization
    direct_req.workspace = workspace
    direct_req.org_api_key = api_key
    direct_req.user = user
    target = rl_evaluations._policy_target(direct_req, bundle.env_name)
    assert target.lock is None
    assert target.target_key == f"release:{bundle.source_suite_release.id}"
    assert target.environment_release == bundle.source_env_release
    assert target.suite_release == bundle.source_suite_release
    assert target.organization == workspace.organization
    assert target.workspace == workspace
    assert target.test_keys == bundle.test_keys
    assert target.release == {
        "environment": {
            "name": bundle.source_env_release.name,
            "digest": bundle.source_env_release.digest,
        },
        "suite": {
            "name": bundle.source_suite_release.name,
            "digest": bundle.source_suite_release.digest,
        },
    }

    # POST /evaluations creates the blind evaluation against the source suite.
    create_resp = _start_eval(client, bundle.env_name)
    assert create_resp.status_code == 202, create_resp.content
    create_body = create_resp.json()
    _assert_no_canaries(
        create_body, bundle.held_out_canaries, context="create_response"
    )
    assert create_body["state"] == RlEvaluation.State.RUNNING
    assert create_body["test_tasks"] == len(bundle.test_keys)
    assert create_body["total"] == len(bundle.test_keys)
    assert create_body["passed"] is None
    assert create_body["failed"] is None
    assert create_body["per_task"] == []

    evaluation = RlEvaluation.no_workspace_objects.get(id=create_body["evaluation_id"])
    assert evaluation.locked_version is None
    assert evaluation.environment_release_id == bundle.source_env_release.id
    assert evaluation.suite_release_id == bundle.source_suite_release.id
    assert evaluation.target_key == f"release:{bundle.source_suite_release.id}"
    assert evaluation.organization_id == workspace.organization_id
    assert evaluation.workspace_id == workspace.id

    # GET while running leaks no held-out material.
    running_resp = client.get(f"{BASE}/evaluations/{evaluation.id}")
    assert running_resp.status_code == 200
    running_body = running_resp.json()
    _assert_no_canaries(running_body, bundle.held_out_canaries, context="get_running")

    # Play all held-out trials end-to-end against the source's sealed suite.
    evaluation = _play_all_trials(evaluation)
    assert evaluation.state == RlEvaluation.State.COMPLETED

    # GET after completion returns counts, Wilson 95% interval, and opaque task ids only.
    completed_resp = client.get(f"{BASE}/evaluations/{evaluation.id}")
    assert completed_resp.status_code == 200
    completed_body = completed_resp.json()
    assert completed_body["state"] == RlEvaluation.State.COMPLETED
    assert completed_body["test_tasks"] == len(bundle.test_keys)
    assert completed_body["total"] == len(bundle.test_keys)
    assert completed_body["graded"] == len(bundle.test_keys)
    assert completed_body["passed"] == len(bundle.test_keys)
    assert completed_body["failed"] == 0
    assert completed_body["ungraded"] == 0
    assert completed_body["pass_rate"] == 1.0
    low, high = completed_body["pass_rate_wilson_95"]
    assert 0.0 <= low <= completed_body["pass_rate"] <= high <= 1.0
    assert len(completed_body["per_task"]) == len(bundle.test_keys)
    for row in completed_body["per_task"]:
        assert set(row.keys()) == {"task_id", "trials", "passed", "failed", "ungraded"}
        assert OPAQUE_TASK_ID_RE.fullmatch(row["task_id"])
    assert completed_body["provenance"] == {
        "environment": {
            "name": bundle.source_env_release.name,
            "digest": bundle.source_env_release.digest,
        },
        "suite": {
            "name": bundle.source_suite_release.name,
            "digest": bundle.source_suite_release.digest,
        },
    }
    _assert_no_canaries(
        completed_body, bundle.held_out_canaries, context="get_completed"
    )

    # UI list and detail held-out responses also return counts and intervals only.
    ui_target = rl_ui_runs.UiTarget(
        organization=workspace.organization,
        workspace=workspace,
        environment=None,
        lock=None,
        suite_release=bundle.source_suite_release,
        env_name=bundle.env_name,
        target_key=f"release:{bundle.source_suite_release.id}",
        run_target_key=f"release:{bundle.source_suite_release.id}",
        roster=rl_sessions.release_roster(bundle.source_suite_release),
    )
    list_body = rl_ui_runs.list_held_out(direct_req, ui_target)
    assert list_body["count"] == 1
    assert list_body["results"][0]["pass_rate"] == 1.0
    assert list_body["results"][0]["ci95"] == completed_body["pass_rate_wilson_95"]
    _assert_no_canaries(list_body, bundle.held_out_canaries, context="list_held_out")

    detail_body = rl_ui_runs.get_held_out(direct_req, ui_target, evaluation.id)
    assert detail_body["pass_rate"] == 1.0
    _assert_no_canaries(detail_body, bundle.held_out_canaries, context="get_held_out")

    # Test sessions remain completely invisible on /sessions list and detail.
    sessions_resp = client.get(f"{BASE}/sessions")
    assert sessions_resp.status_code == 200
    _assert_no_canaries(
        sessions_resp.json(), bundle.held_out_canaries, context="sessions_list"
    )
    trial_session_ids = list(
        RlSession.no_workspace_objects.filter(test_evaluation=evaluation).values_list(
            "id", flat=True
        )
    )
    assert len(trial_session_ids) == len(bundle.test_keys)
    for session_id in trial_session_ids:
        assert client.get(f"{BASE}/sessions/{session_id}").status_code == 404


def test_multi_hop_fork_walks_parent_version_to_community_source(
    tmp_path, user, workspace, storage, release_archives, kicked, settings
):
    settings.ENV_HUB_PUBLIC_PUBLISH = True
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = False
    bundle = _create_community_fork_bundle(
        tmp_path=tmp_path,
        user=user,
        workspace=workspace,
        storage=storage,
        release_archives=release_archives,
    )
    # Create a second-hop private fork from the caller's first private fork.
    second_fork, created = publishing.fork_version(
        bundle.fork_version,
        organization=workspace.organization,
        workspace=workspace,
        idempotency_key="second-hop-fork-1",
        actor=user,
        target_handle=bundle.caller_publisher.handle,
        target_name="parcel-bench-second-hop",
    )
    assert created is True
    assert second_fork.parent_version_id == bundle.fork_version.id
    # Keep the first fork active as an intermediate hop while ensuring only second_fork matches.
    EnvHubVersion.no_workspace_objects.filter(id=bundle.fork_version.id).update(
        suite_release=None,
        public_suite_release=None,
        suite_digest="sha256:" + ("0" * 64),
    )

    client = trainer_client(user, workspace, "user")
    response = _start_eval(client, bundle.env_name)

    assert response.status_code == 202, response.content
    evaluation = RlEvaluation.no_workspace_objects.get(
        id=response.json()["evaluation_id"]
    )
    assert evaluation.suite_release_id == bundle.source_suite_release.id
    assert evaluation.environment_release_id == bundle.source_env_release.id
    assert evaluation.test_tasks == len(bundle.test_keys)


def test_flag_on_evaluates_verified_publisher_public_fork(
    tmp_path, user, workspace, storage, release_archives, kicked, settings
):
    settings.ENV_HUB_PUBLIC_PUBLISH = True
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = False
    bundle = _create_community_fork_bundle(
        tmp_path=tmp_path,
        user=user,
        workspace=workspace,
        storage=storage,
        release_archives=release_archives,
        publisher_tier=Publisher.Tier.VERIFIED,
        publisher_handle="verifiedpub",
        entry_name="verified-env",
        env_release_name="verified_env",
    )
    client = trainer_client(user, workspace, "user")

    response = _start_eval(client, bundle.env_name)

    assert response.status_code == 202, response.content
    evaluation = RlEvaluation.no_workspace_objects.get(
        id=response.json()["evaluation_id"]
    )
    assert evaluation.suite_release_id == bundle.source_suite_release.id


# --- 3. Blocked digest refusal --------------------------------------------------------------


@pytest.mark.parametrize(
    "blocked_field",
    [
        "package_digest",
        "archive_sha256",
        "environment_digest",
        "suite_digest",
        "public_suite_release",
        "fork_package_digest",
    ],
)
def test_blocked_digest_refuses_community_fork_evaluation(
    tmp_path,
    user,
    workspace,
    storage,
    release_archives,
    kicked,
    settings,
    blocked_field,
):
    settings.ENV_HUB_PUBLIC_PUBLISH = True
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = False
    bundle = _create_community_fork_bundle(
        tmp_path=tmp_path,
        user=user,
        workspace=workspace,
        storage=storage,
        release_archives=release_archives,
    )

    if blocked_field == "package_digest":
        blocklist.add_bare(
            user,
            digest=bundle.source_version.package_digest,
            category=BLOCK_CATEGORY,
            note=PRIVATE_BLOCK_NOTE,
        )
    elif blocked_field == "archive_sha256":
        blocklist.add_bare(
            user,
            bundle_sha256=SOURCE_ARCHIVE_HEX,
            category=BLOCK_CATEGORY,
            note=PRIVATE_BLOCK_NOTE,
        )
    elif blocked_field == "environment_digest":
        blocklist.add_bare(
            user,
            digest=bundle.source_env_release.digest,
            category=BLOCK_CATEGORY,
            note=PRIVATE_BLOCK_NOTE,
        )
    elif blocked_field == "suite_digest":
        blocklist.add_bare(
            user,
            digest=bundle.source_suite_release.digest,
            category=BLOCK_CATEGORY,
            note=PRIVATE_BLOCK_NOTE,
        )
    elif blocked_field == "public_suite_release":
        blocklist.add_bare(
            user,
            digest=bundle.source_public_suite_release.digest,
            category=BLOCK_CATEGORY,
            note=PRIVATE_BLOCK_NOTE,
        )
    elif blocked_field == "fork_package_digest":
        fork_pkg_digest = "sha256:" + ("c" * 64)
        EnvHubVersion.no_workspace_objects.filter(id=bundle.fork_version.id).update(
            package_digest=fork_pkg_digest
        )
        blocklist.add_bare(
            user,
            digest=fork_pkg_digest,
            category=BLOCK_CATEGORY,
            note=PRIVATE_BLOCK_NOTE,
        )

    client = trainer_client(user, workspace, "user")
    response = _start_eval(client, bundle.env_name)

    assert response.status_code == 403
    payload = response.json()
    assert payload["error"] == "release_digest_blocked"
    assert payload["retryable"] is False
    assert PRIVATE_BLOCK_NOTE not in json.dumps(payload)
    assert not RlEvaluation.no_workspace_objects.exists()


def test_lifted_block_allows_community_fork_evaluation(
    tmp_path, user, workspace, storage, release_archives, kicked, settings
):
    settings.ENV_HUB_PUBLIC_PUBLISH = True
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = False
    bundle = _create_community_fork_bundle(
        tmp_path=tmp_path,
        user=user,
        workspace=workspace,
        storage=storage,
        release_archives=release_archives,
    )
    block_row = blocklist.add_bare(
        user,
        digest=bundle.source_suite_release.digest,
        category=BLOCK_CATEGORY,
        note=PRIVATE_BLOCK_NOTE,
    )
    client = trainer_client(user, workspace, "user")

    refused = _start_eval(client, bundle.env_name)
    assert refused.status_code == 403
    assert refused.json()["error"] == "release_digest_blocked"

    blocklist.lift(user, block_row.pk)

    allowed = _start_eval(client, bundle.env_name)
    assert allowed.status_code == 202, allowed.content
    assert RlEvaluation.no_workspace_objects.count() == 1


# --- 4. Quarantined / removed / inactive community source refusal ---------------------------


@pytest.mark.parametrize(
    "entry_status, expected_error",
    [
        (EnvHubEntryStatus.QUARANTINED, "community_source_quarantined"),
        (EnvHubEntryStatus.REMOVED, "community_source_removed"),
    ],
)
def test_quarantined_or_removed_community_source_is_refused(
    tmp_path,
    user,
    workspace,
    storage,
    release_archives,
    kicked,
    settings,
    entry_status,
    expected_error,
):
    settings.ENV_HUB_PUBLIC_PUBLISH = True
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = False
    bundle = _create_community_fork_bundle(
        tmp_path=tmp_path,
        user=user,
        workspace=workspace,
        storage=storage,
        release_archives=release_archives,
    )
    EnvHubEntry.no_workspace_objects.filter(id=bundle.source_entry.id).update(
        status=entry_status
    )

    client = trainer_client(user, workspace, "user")
    response = _start_eval(client, bundle.env_name)

    assert response.status_code == 410
    assert response.json()["error"] == expected_error
    assert not RlEvaluation.no_workspace_objects.exists()


@pytest.mark.parametrize("publisher_state", ["suspended", "erased"])
def test_inactive_community_publisher_is_refused(
    tmp_path,
    user,
    workspace,
    storage,
    release_archives,
    kicked,
    settings,
    publisher_state,
):
    settings.ENV_HUB_PUBLIC_PUBLISH = True
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = False
    bundle = _create_community_fork_bundle(
        tmp_path=tmp_path,
        user=user,
        workspace=workspace,
        storage=storage,
        release_archives=release_archives,
    )
    now = timezone.now()
    if publisher_state == "suspended":
        Publisher.all_objects.filter(id=bundle.author_publisher.id).update(
            suspended_at=now
        )
    else:
        Publisher.all_objects.filter(id=bundle.author_publisher.id).update(
            erased_at=now
        )

    client = trainer_client(user, workspace, "user")
    response = _start_eval(client, bundle.env_name)

    assert response.status_code == 410
    assert response.json()["error"] == "community_source_unavailable"
    assert not RlEvaluation.no_workspace_objects.exists()


@pytest.mark.parametrize(
    "mutation, expected_status, expected_error",
    [
        ("unpublished", 410, "community_source_unavailable"),
        ("deleted_env_release", 410, "community_source_unavailable"),
        ("deleted_suite_release", 410, "community_source_unavailable"),
        ("no_test_tasks", 409, "evaluation_no_test_tasks"),
    ],
)
def test_unavailable_or_empty_test_split_community_source_is_refused(
    tmp_path,
    user,
    workspace,
    storage,
    release_archives,
    kicked,
    settings,
    mutation,
    expected_status,
    expected_error,
):
    settings.ENV_HUB_PUBLIC_PUBLISH = True
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = False
    bundle = _create_community_fork_bundle(
        tmp_path=tmp_path,
        user=user,
        workspace=workspace,
        storage=storage,
        release_archives=release_archives,
    )

    if mutation == "unpublished":
        EnvHubVersion.no_workspace_objects.filter(id=bundle.source_version.id).update(
            published_at=None
        )
    elif mutation == "deleted_env_release":
        HarnessEnvironmentRelease._base_manager.filter(
            id=bundle.source_env_release.id
        ).update(deleted=True)
    elif mutation == "deleted_suite_release":
        HarnessSuiteRelease._base_manager.filter(
            id=bundle.source_suite_release.id
        ).update(deleted=True)
    elif mutation == "no_test_tasks":
        # A single-scenario suite produces 0 test tasks in release_roster.
        HarnessSuiteRelease._base_manager.filter(
            id=bundle.source_suite_release.id
        ).update(
            manifest={
                **(bundle.source_suite_release.manifest or {}),
                "scenarios": [{"key": "only-train-task", "use_case": "support"}],
            }
        )

    client = trainer_client(user, workspace, "user")
    response = _start_eval(client, bundle.env_name)

    assert response.status_code == expected_status
    assert response.json()["error"] == expected_error
    assert not RlEvaluation.no_workspace_objects.exists()


def test_quarantined_source_is_refused_even_when_authored_policy_only_enabled(
    tmp_path, user, workspace, storage, release_archives, kicked, settings
):
    settings.ENV_HUB_PUBLIC_PUBLISH = True
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = True
    bundle = _create_community_fork_bundle(
        tmp_path=tmp_path,
        user=user,
        workspace=workspace,
        storage=storage,
        release_archives=release_archives,
    )
    EnvHubEntry.no_workspace_objects.filter(id=bundle.source_entry.id).update(
        status=EnvHubEntryStatus.QUARANTINED
    )

    client = trainer_client(user, workspace, "user")
    response = _start_eval(client, bundle.env_name)

    assert response.status_code == 410
    assert response.json()["error"] == "community_source_quarantined"
    assert not RlEvaluation.no_workspace_objects.exists()


# --- 5. Non-fork, non-community, workspace scope, and cap isolation -------------------------


def test_non_fork_private_authored_environment_still_refused_when_authored_policy_only_off(
    lock, user, workspace, kicked, settings
):
    settings.ENV_HUB_PUBLIC_PUBLISH = True
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = False
    client = trainer_client(user, workspace, "user")

    response = _start_eval(client, "retail")

    assert response.status_code == 422
    assert response.json()["error"] == "evaluation_mode_unavailable"
    assert not RlEvaluation.no_workspace_objects.exists()


def test_private_fork_of_private_entry_still_refused_when_authored_policy_only_off(
    tmp_path, user, workspace, storage, release_archives, kicked, settings
):
    settings.ENV_HUB_PUBLIC_PUBLISH = True
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = False
    bundle = _create_community_fork_bundle(
        tmp_path=tmp_path,
        user=user,
        workspace=workspace,
        storage=storage,
        release_archives=release_archives,
        publisher_handle="privauthor",
        entry_name="private-only-env",
        env_release_name="private_only_env",
        source_visibility=EnvHubVisibility.PRIVATE,
    )
    client = trainer_client(user, workspace, "user")

    response = _start_eval(client, bundle.env_name)

    assert response.status_code == 422
    assert response.json()["error"] == "evaluation_mode_unavailable"
    assert not RlEvaluation.no_workspace_objects.exists()


def test_private_fork_of_official_entry_not_treated_as_community_source(
    tmp_path, user, workspace, storage, release_archives, kicked, settings
):
    settings.ENV_HUB_PUBLIC_PUBLISH = True
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = False
    bundle = _create_community_fork_bundle(
        tmp_path=tmp_path,
        user=user,
        workspace=workspace,
        storage=storage,
        release_archives=release_archives,
        publisher_tier=Publisher.Tier.OFFICIAL,
        publisher_handle="futureagi",
        entry_name="official-env",
        env_release_name="official_env",
    )
    client = trainer_client(user, workspace, "user")

    response = _start_eval(client, bundle.env_name)

    assert response.status_code == 422
    assert response.json()["error"] == "evaluation_mode_unavailable"
    assert not RlEvaluation.no_workspace_objects.exists()


def test_fork_in_other_workspace_cannot_be_resolved_for_blind_evaluation(
    tmp_path, user, workspace, storage, release_archives, kicked, settings
):
    settings.ENV_HUB_PUBLIC_PUBLISH = True
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = False
    other_ws = Workspace.objects.create(
        name="Other Non-Default WS",
        organization=workspace.organization,
        created_by=user,
        is_default=False,
    )
    Workspace.objects.filter(id=workspace.id).update(is_default=False)
    workspace.refresh_from_db()

    bundle = _create_community_fork_bundle(
        tmp_path=tmp_path,
        user=user,
        workspace=workspace,
        storage=storage,
        release_archives=release_archives,
    )
    # Move the private fork entry to other_ws so workspace's lock cannot match it.
    EnvHubEntry.no_workspace_objects.filter(id=bundle.fork_entry.id).update(
        owner_workspace=other_ws
    )

    client = trainer_client(user, workspace, "user")
    response = _start_eval(client, bundle.env_name)

    assert response.status_code == 422
    assert response.json()["error"] == "evaluation_mode_unavailable"
    assert not RlEvaluation.no_workspace_objects.exists()


def test_target_cap_is_shared_across_multiple_forks_of_same_community_source(
    tmp_path, user, workspace, storage, release_archives, kicked, settings
):
    settings.ENV_HUB_PUBLIC_PUBLISH = True
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = False
    settings.RL_TEST_EVALUATIONS_PER_TARGET = 1
    bundle = _create_community_fork_bundle(
        tmp_path=tmp_path,
        user=user,
        workspace=workspace,
        storage=storage,
        release_archives=release_archives,
    )
    second_fork, created = publishing.fork_version(
        bundle.source_version,
        organization=workspace.organization,
        workspace=workspace,
        idempotency_key="second-distinct-fork-cap-test",
        actor=user,
        target_handle=bundle.caller_publisher.handle,
        target_name="parcel-bench-second-fork",
    )
    assert created is True
    second_lock = _lock_fork_releases(
        user=user,
        workspace=workspace,
        storage=storage,
        env_release=second_fork.environment_release,
        suite_release=second_fork.suite_release,
        train_keys=bundle.test_keys,
    )

    client = trainer_client(user, workspace, "user")

    first = client.post(
        f"{BASE}/evaluations",
        json.dumps(
            {
                "env_name": bundle.env_name,
                "checkpoint_id": "ckpt-1",
                "mode": "policy_only",
                "policy": POLICY,
            }
        ),
        content_type="application/json",
        HTTP_X_LOCK_ID=str(bundle.fork_lock.id),
    )
    assert first.status_code == 202, first.content

    second = client.post(
        f"{BASE}/evaluations",
        json.dumps(
            {
                "env_name": bundle.env_name,
                "checkpoint_id": "ckpt-2",
                "mode": "policy_only",
                "policy": POLICY,
            }
        ),
        content_type="application/json",
        HTTP_X_LOCK_ID=str(second_lock.id),
    )
    assert second.status_code == 429
    assert second.json()["error"] == "evaluation_target_cap"


def test_blocklist_failure_fails_closed_for_community_fork(
    tmp_path, user, workspace, storage, release_archives, kicked, settings, monkeypatch
):
    settings.ENV_HUB_PUBLIC_PUBLISH = True
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = False
    bundle = _create_community_fork_bundle(
        tmp_path=tmp_path,
        user=user,
        workspace=workspace,
        storage=storage,
        release_archives=release_archives,
    )

    def _boom(digest=None, bundle_sha256=None):
        raise RuntimeError("blocklist unavailable")

    monkeypatch.setattr(blocklist, "is_blocked", _boom)

    api_key = _key(workspace.organization, workspace, user, "user")
    req = RequestFactory().post(f"{BASE}/evaluations")
    req.organization = workspace.organization
    req.workspace = workspace
    req.org_api_key = api_key
    req.user = user

    with pytest.raises(RuntimeError, match="blocklist unavailable"):
        rl_evaluations._policy_target(req, bundle.env_name)
    assert not RlEvaluation.no_workspace_objects.exists()
