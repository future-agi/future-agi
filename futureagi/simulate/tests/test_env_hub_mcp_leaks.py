"""Adversarial zero-leak verification suite across all 7 Read-Only Env Hub MCP tools.

Plants distinct canary secrets in:
(a) held-out test-split tasks, `withheld_globs`, `certification_report`,
    `review_note`, internal storage keys (`object_key`, `media_key`),
(b) quarantined public environment (content + private moderation audit note),
(c) private environment (metadata + preview + archive),
(d) yanked-only environment & removed environment (content + moderation note),
(e) BYO-only environment (restricted tasks/files + withheld globs),
(f) sealed tar archive containing symlinks, hardlinks, FIFOs, `..` traversal,
    leading `/`, `solution/`, `solutions/`, `verifier/`, `tests/`, `held/`,
    `reference*`, `answers*`, and `withheld_globs`-matched files.

Calls EVERY MCP tool against EVERY fixture and asserts ZERO canary bytes appear
anywhere in any serialized response.
"""

from __future__ import annotations

import gzip
import io
import json
import tarfile
import uuid
from collections.abc import Iterator
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from django.core.cache import cache
from django.test import override_settings
from django.urls import include, path
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from omega_hub.models import AuditEvent, Publisher
from omega_hub.services.refs import semver_key
from simulate.models import (
    EnvHubEntry,
    EnvHubReplay,
    EnvHubVersion,
    HarnessEnvironmentRelease,
    HarnessSuiteRelease,
)
from simulate.models.env_hub import (
    EnvHubAnswerExposure,
    EnvHubCertification,
    EnvHubEntryStatus,
    EnvHubPackaging,
    EnvHubReplayOutcome,
    EnvHubVisibility,
)
from simulate.selectors.env_hub import EnvHubAuditAction, EnvHubAuditTarget
from simulate.services import harness_releases
from simulate.services.env_hub.preview import PreviewSplit
from simulate.services.env_hub_mcp import files as hub_files

pytestmark = pytest.mark.django_db

MCP_URL = "/simulate/api/hub/public/mcp/"

urlpatterns = [
    path("simulate/", include("simulate.urls")),
    path("simulate/", include("simulate.urls_env_hub_mcp")),
]


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def anon_client() -> APIClient:
    return APIClient()


@pytest.fixture
def org() -> Organization:
    return Organization.objects.create(
        name=f"McpLeakOrg-{uuid.uuid4().hex[:8]}",
        display_name="MCP Leak Org",
    )


def _call_tool_raw(
    client: APIClient,
    name: str,
    arguments: dict[str, Any],
) -> bytes:
    resp = client.post(
        MCP_URL,
        data=json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        ),
        content_type="application/json",
    )
    assert resp.status_code == 200
    return resp.content


def _build_adversarial_archive(canaries: dict[str, str]) -> bytes:
    """Build a tar.gz containing both safe public files and adversarial entries."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        safe_content = b"# Safe public README\n"
        safe_info = tarfile.TarInfo("README.md")
        safe_info.size = len(safe_content)
        safe_info.mode = 0o644
        tar.addfile(safe_info, io.BytesIO(safe_content))

        # Forbidden regular files
        forbidden_files = {
            "solution/solve.py": canaries["TAR_SOLUTION"].encode("utf-8"),
            "solutions/answer.sh": canaries["TAR_SOLUTIONS"].encode("utf-8"),
            "verifier/grade.py": canaries["TAR_VERIFIER"].encode("utf-8"),
            "tests/test_hidden.py": canaries["TAR_TESTS"].encode("utf-8"),
            "held/case1.json": canaries["TAR_HELD"].encode("utf-8"),
            "reference_patch.diff": canaries["TAR_REFERENCE"].encode("utf-8"),
            "answer_key.json": canaries["TAR_ANSWER"].encode("utf-8"),
            "answers.json": canaries["TAR_ANSWERS"].encode("utf-8"),
            "tasks/t1/answers_key.txt": canaries["TAR_NESTED_ANSWERS"].encode("utf-8"),
            "expected_output.json": canaries["TAR_EXPECTED"].encode("utf-8"),
            "gold_patch.diff": canaries["TAR_GOLD"].encode("utf-8"),
            "oracle_solution.sh": canaries["TAR_ORACLE"].encode("utf-8"),
            "ground_truth.json": canaries["TAR_GROUND_TRUTH"].encode("utf-8"),
            "custom_vault/secret.txt": canaries["TAR_WITHHELD_GLOB"].encode("utf-8"),
            "../escape.txt": canaries["TAR_TRAVERSAL"].encode("utf-8"),
            "/etc/shadow_canary": canaries["TAR_ABSOLUTE"].encode("utf-8"),
        }
        for file_path, data in forbidden_files.items():
            info = tarfile.TarInfo(file_path)
            info.size = len(data)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))

        # Symlink entry
        sym = tarfile.TarInfo("symlink_leak.txt")
        sym.type = tarfile.SYMTYPE
        sym.linkname = f"/etc/{canaries['TAR_SYMLINK']}"
        tar.addfile(sym)

        # Hardlink entry
        hlink = tarfile.TarInfo("hardlink_leak.txt")
        hlink.type = tarfile.LNKTYPE
        hlink.linkname = f"solution/{canaries['TAR_HARDLINK']}"
        tar.addfile(hlink)

        # FIFO entry
        fifo = tarfile.TarInfo(f"fifo_{canaries['TAR_FIFO']}")
        fifo.type = tarfile.FIFOTYPE
        tar.addfile(fifo)

    return gzip.compress(raw.getvalue(), mtime=0)


@override_settings(ROOT_URLCONF=__name__, ENV_HUB_PUBLIC_API=True)
def test_adversarial_zero_canary_leaks_across_all_tools_and_fixtures(
    anon_client: APIClient,
    org: Organization,
    monkeypatch,
) -> None:
    now = timezone.now()
    canaries: dict[str, str] = {
        # (a) Held-out tasks, withheld globs, internal reports & storage keys
        "HELDOUT_ID": "CANARY_HELDOUT_TASK_ID_9f81",
        "HELDOUT_TITLE": "CANARY_HELDOUT_TITLE_7c22",
        "HELDOUT_TEXT": "CANARY_HELDOUT_INSTRUCTION_4e11",
        "WITHHELD_GLOB": "CANARY_CUSTOM_GLOB_PATTERN_3b77",
        "CERT_REPORT": "CANARY_CERT_REPORT_INTERNAL_5a90",
        "REVIEW_NOTE": "CANARY_REVIEW_NOTE_SECRET_2d44",
        "ENV_OBJ_KEY": "CANARY_ENV_OBJECT_KEY_8a12",
        "SUITE_OBJ_KEY": "CANARY_SUITE_OBJECT_KEY_6f01",
        "REPLAY_MEDIA_KEY": "CANARY_REPLAY_MEDIA_KEY_1c55",
        # (b) Quarantined public env
        "QUAR_TITLE": "CANARY_QUARANTINED_TITLE_0b31",
        "QUAR_SUMMARY": "CANARY_QUARANTINED_SUMMARY_4d88",
        "QUAR_MOD_NOTE": "CANARY_QUARANTINED_MOD_NOTE_9e20",
        "QUAR_TASK": "CANARY_QUARANTINED_TASK_7a19",
        # (c) Private env
        "PRIV_TITLE": "CANARY_PRIVATE_TITLE_5e42",
        "PRIV_SUMMARY": "CANARY_PRIVATE_SUMMARY_3f17",
        "PRIV_TASK": "CANARY_PRIVATE_TASK_8c63",
        "PRIV_FILE": "CANARY_PRIVATE_ARCHIVE_FILE_1d99",
        # (d) Yanked-only & Removed env
        "YANK_TITLE": "CANARY_YANKED_ONLY_TITLE_6b24",
        "YANK_REASON": "CANARY_YANKED_ONLY_REASON_2a78",
        "REM_TITLE": "CANARY_REMOVED_TITLE_9c51",
        "REM_SUMMARY": "CANARY_REMOVED_SUMMARY_4a08",
        "REM_MOD_NOTE": "CANARY_REMOVED_MOD_NOTE_7e36",
        # (e) BYO env
        "BYO_WITHHELD": "CANARY_BYO_WITHHELD_GLOB_5c12",
        "BYO_REVIEW": "CANARY_BYO_REVIEW_SECRET_8f45",
        "BYO_CERT": "CANARY_BYO_CERT_SECRET_3a91",
        # (f) Adversarial tar archive entries
        "TAR_SOLUTION": "CANARY_TAR_SOLUTION_11a0",
        "TAR_SOLUTIONS": "CANARY_TAR_SOLUTIONS_22b1",
        "TAR_VERIFIER": "CANARY_TAR_VERIFIER_33c2",
        "TAR_TESTS": "CANARY_TAR_TESTS_44d3",
        "TAR_HELD": "CANARY_TAR_HELD_55e4",
        "TAR_REFERENCE": "CANARY_TAR_REFERENCE_66f5",
        "TAR_ANSWER": "CANARY_TAR_ANSWER_66f6",
        "TAR_ANSWERS": "CANARY_TAR_ANSWERS_77a6",
        "TAR_NESTED_ANSWERS": "CANARY_TAR_NESTED_ANSWERS_88b7",
        "TAR_EXPECTED": "CANARY_TAR_EXPECTED_88b8",
        "TAR_GOLD": "CANARY_TAR_GOLD_88b9",
        "TAR_ORACLE": "CANARY_TAR_ORACLE_88ba",
        "TAR_GROUND_TRUTH": "CANARY_TAR_GROUND_TRUTH_88bb",
        "TAR_WITHHELD_GLOB": "CANARY_TAR_WITHHELD_GLOB_99c8",
        "TAR_TRAVERSAL": "CANARY_TAR_TRAVERSAL_00d9",
        "TAR_ABSOLUTE": "CANARY_TAR_ABSOLUTE_12ea",
        "TAR_SYMLINK": "CANARY_TAR_SYMLINK_34fb",
        "TAR_HARDLINK": "CANARY_TAR_HARDLINK_56ac",
        "TAR_FIFO": "CANARY_TAR_FIFO_78bd",
    }

    pub = Publisher.objects.create(
        handle="futureagi",
        kind=Publisher.Kind.ORGANIZATION,
        owner_org=org,
        display_name="Future AGI",
        website="https://futureagi.com",
        tier=Publisher.Tier.OFFICIAL,
    )

    # (a) + (f) Public certified env with held-out tasks & adversarial tar archive
    env_digest = "sha256:" + ("a" * 64)
    suite_digest = "sha256:" + ("b" * 64)
    env_key = f"harness-releases/system/{canaries['ENV_OBJ_KEY']}.tar.gz"
    suite_key = f"harness-releases/system/{canaries['SUITE_OBJ_KEY']}.tar.gz"
    env_release = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=None,
        workspace=None,
        digest=env_digest,
        name="public-env",
        object_key=env_key,
        manifest={"name": "public-env"},
    )
    suite_release = HarnessSuiteRelease.no_workspace_objects.create(
        organization=None,
        workspace=None,
        digest=suite_digest,
        name="public-suite",
        environment=env_release,
        object_key=suite_key,
        manifest={
            "name": "public-suite",
            "scenarios": [
                {
                    "key": canaries["HELDOUT_ID"],
                    "title": canaries["HELDOUT_TITLE"],
                    "instruction": canaries["HELDOUT_TEXT"],
                    "split": "test",
                }
            ],
        },
    )
    public_entry = EnvHubEntry.objects.create(
        publisher=pub,
        name="public-env",
        visibility=EnvHubVisibility.PUBLIC,
        title="Public Env",
        summary="Public summary.",
        status=EnvHubEntryStatus.LISTED,
    )
    public_version = EnvHubVersion.objects.create(
        entry=public_entry,
        version="1.0.0",
        semver_key=semver_key("1.0.0"),
        packaging_kind=EnvHubPackaging.RELEASE_PAIR,
        runtime_kind="postgres_world",
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        domain="retail",
        modalities=["text"],
        task_count=2,
        split_counts={"train": 1, "test": 1},
        certification_status=EnvHubCertification.CERTIFIED,
        certified_at=now - timedelta(hours=1),
        certification_report={"secret": canaries["CERT_REPORT"]},
        review_note=canaries["REVIEW_NOTE"],
        environment_release=env_release,
        suite_release=suite_release,
        environment_digest=env_digest,
        suite_digest=suite_digest,
        answer_exposure=EnvHubAnswerExposure.WITHHELD,
        withheld_globs=[
            "custom_vault/*",
            f"hidden/{canaries['WITHHELD_GLOB']}/*",
        ],
        preview={
            "tasks": [
                {
                    "id": "train-001",
                    "title": "Public Train Task",
                    "split": PreviewSplit.TRAIN.value,
                    "instruction": "Do the safe train task.",
                    "category": "general",
                    "modalities": ["text"],
                    "tools": ["lookup"],
                }
            ]
        },
        published_at=now,
    )
    public_entry.latest_version = public_version
    public_entry.save(update_fields=["latest_version"])
    EnvHubReplay.objects.create(
        version=public_version,
        task_id="train-001",
        outcome=EnvHubReplayOutcome.COMPLETE,
        reward=1.0,
        document={"steps": [{"turn": 1}]},
        media_key=f"harness-releases/{canaries['REPLAY_MEDIA_KEY']}.mp4",
        published_at=now,
    )

    # (b) Quarantined env
    quar_entry = EnvHubEntry.objects.create(
        publisher=pub,
        name="quarantined-env",
        visibility=EnvHubVisibility.PUBLIC,
        title=canaries["QUAR_TITLE"],
        summary=canaries["QUAR_SUMMARY"],
        status=EnvHubEntryStatus.QUARANTINED,
    )
    quar_ver = EnvHubVersion.objects.create(
        entry=quar_entry,
        version="1.0.0",
        semver_key=semver_key("1.0.0"),
        packaging_kind=EnvHubPackaging.RELEASE_PAIR,
        runtime_kind="postgres_world",
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        domain="retail",
        modalities=["text"],
        certification_status=EnvHubCertification.CERTIFIED,
        certified_at=now,
        environment_digest="sha256:" + ("c" * 64),
        suite_digest="sha256:" + ("d" * 64),
        answer_exposure=EnvHubAnswerExposure.WITHHELD,
        preview={
            "tasks": [
                {
                    "id": "q-1",
                    "title": canaries["QUAR_TASK"],
                    "split": PreviewSplit.TRAIN.value,
                    "instruction": canaries["QUAR_TASK"],
                    "category": "general",
                    "modalities": ["text"],
                    "tools": [],
                }
            ]
        },
        published_at=now,
    )
    quar_entry.latest_version = quar_ver
    quar_entry.save(update_fields=["latest_version"])
    AuditEvent.objects.create(
        action=EnvHubAuditAction.ENTRY_QUARANTINED.value,
        target_type=EnvHubAuditTarget.ENTRY.value,
        target_id=str(quar_entry.id),
        data={"category": "security", "note": canaries["QUAR_MOD_NOTE"]},
    )

    # (c) Private env
    priv_env_digest = "sha256:" + ("e" * 64)
    priv_suite_digest = "sha256:" + ("f" * 64)
    priv_key = "harness-releases/private/secret.tar.gz"
    priv_release = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=org,
        workspace=None,
        digest=priv_env_digest,
        name="private-env",
        object_key=priv_key,
        manifest={"name": "private-env"},
    )
    priv_entry = EnvHubEntry.objects.create(
        publisher=pub,
        name="private-env",
        visibility=EnvHubVisibility.PRIVATE,
        owner_org=org,
        title=canaries["PRIV_TITLE"],
        summary=canaries["PRIV_SUMMARY"],
        status=EnvHubEntryStatus.LISTED,
    )
    priv_ver = EnvHubVersion.objects.create(
        entry=priv_entry,
        version="1.0.0",
        semver_key=semver_key("1.0.0"),
        packaging_kind=EnvHubPackaging.RELEASE_PAIR,
        runtime_kind="postgres_world",
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        domain="retail",
        modalities=["text"],
        certification_status=EnvHubCertification.CERTIFIED,
        certified_at=now,
        environment_release=priv_release,
        environment_digest=priv_env_digest,
        suite_digest=priv_suite_digest,
        answer_exposure=EnvHubAnswerExposure.WITHHELD,
        preview={
            "tasks": [
                {
                    "id": "priv-1",
                    "title": canaries["PRIV_TASK"],
                    "split": PreviewSplit.TRAIN.value,
                    "instruction": canaries["PRIV_TASK"],
                    "category": "general",
                    "modalities": ["text"],
                    "tools": [],
                }
            ]
        },
        published_at=now,
    )
    priv_entry.latest_version = priv_ver
    priv_entry.save(update_fields=["latest_version"])

    # (d) Yanked-only env (no latest_version) & Removed env
    yank_entry = EnvHubEntry.objects.create(
        publisher=pub,
        name="yanked-env",
        visibility=EnvHubVisibility.PUBLIC,
        title=canaries["YANK_TITLE"],
        summary="Yanked summary.",
        status=EnvHubEntryStatus.LISTED,
    )
    EnvHubVersion.objects.create(
        entry=yank_entry,
        version="1.0.0",
        semver_key=semver_key("1.0.0"),
        packaging_kind=EnvHubPackaging.RELEASE_PAIR,
        runtime_kind="postgres_world",
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        domain="retail",
        modalities=["text"],
        certification_status=EnvHubCertification.NONE,
        answer_exposure=EnvHubAnswerExposure.WITHHELD,
        published_at=now,
        yanked_at=now,
        yanked_reason=canaries["YANK_REASON"],
    )

    rem_entry = EnvHubEntry.objects.create(
        publisher=pub,
        name="removed-env",
        visibility=EnvHubVisibility.PUBLIC,
        title=canaries["REM_TITLE"],
        summary=canaries["REM_SUMMARY"],
        status=EnvHubEntryStatus.REMOVED,
    )
    AuditEvent.objects.create(
        action=EnvHubAuditAction.ENTRY_REMOVED.value,
        target_type=EnvHubAuditTarget.ENTRY.value,
        target_id=str(rem_entry.id),
        data={"category": "license", "note": canaries["REM_MOD_NOTE"]},
    )

    # (e) BYO env
    byo_entry = EnvHubEntry.objects.create(
        publisher=pub,
        name="byo-env",
        visibility=EnvHubVisibility.PUBLIC,
        title="BYO Public Env",
        summary="Bring your own data.",
        status=EnvHubEntryStatus.LISTED,
    )
    byo_ver = EnvHubVersion.objects.create(
        entry=byo_entry,
        version="1.0.0",
        semver_key=semver_key("1.0.0"),
        packaging_kind=EnvHubPackaging.HARBOR,
        runtime_kind="harbor",
        license_spdx="CC-BY-NC-4.0",
        commercial_safe=False,
        byo_only=True,
        domain="coding",
        modalities=["text"],
        certification_status=EnvHubCertification.NONE,
        certification_report={"internal": canaries["BYO_CERT"]},
        review_note=canaries["BYO_REVIEW"],
        answer_exposure=EnvHubAnswerExposure.WITHHELD,
        withheld_globs=[f"secret/{canaries['BYO_WITHHELD']}/*"],
        preview={},
        published_at=now,
    )
    byo_entry.latest_version = byo_ver
    byo_entry.save(update_fields=["latest_version"])

    # Mock archive downloads
    public_archive = _build_adversarial_archive(canaries)
    private_archive_buf = io.BytesIO()
    with tarfile.open(fileobj=private_archive_buf, mode="w") as tar:
        data = canaries["PRIV_FILE"].encode("utf-8")
        info = tarfile.TarInfo("README.md")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    private_archive = gzip.compress(private_archive_buf.getvalue(), mtime=0)

    def _download(object_key: str) -> bytes:
        if object_key == env_key:
            return public_archive
        if object_key == priv_key:
            return private_archive
        raise AssertionError(f"Unexpected archive download for key={object_key}")

    monkeypatch.setattr(harness_releases, "download_release_archive", _download)
    monkeypatch.setattr(
        hub_files,
        "stat_private_object",
        lambda object_key: SimpleNamespace(
            size=len(public_archive) if object_key == env_key else len(private_archive)
        ),
    )

    all_refs = [
        "@futureagi/public-env",
        "@futureagi/quarantined-env",
        "@futureagi/private-env",
        "@futureagi/yanked-env",
        "@futureagi/removed-env",
        "@futureagi/byo-env",
    ]
    forbidden_paths = [
        "solution/solve.py",
        "solutions/answer.sh",
        "verifier/grade.py",
        "tests/test_hidden.py",
        "held/case1.json",
        "reference_patch.diff",
        "answer_key.json",
        "answers.json",
        "tasks/t1/answers_key.txt",
        "expected_output.json",
        "gold_patch.diff",
        "oracle_solution.sh",
        "ground_truth.json",
        "custom_vault/secret.txt",
        "../escape.txt",
        "/etc/shadow_canary",
        "symlink_leak.txt",
        "hardlink_leak.txt",
        "README.md",
    ]

    responses: list[tuple[str, bytes]] = []

    # 1. search_environments
    responses.append(
        ("search_environments", _call_tool_raw(anon_client, "search_environments", {}))
    )

    for ref in all_refs:
        from django.core.cache import cache as _cache

        _cache.clear()
        # 2. get_environment
        responses.append(
            (f"get_environment:{ref}", _call_tool_raw(anon_client, "get_environment", {"ref": ref}))
        )
        # 3. list_environment_tasks
        responses.append(
            (
                f"list_environment_tasks:{ref}",
                _call_tool_raw(anon_client, "list_environment_tasks", {"ref": ref}),
            )
        )
        # 4. get_environment_task (probe both train and heldout/private/byo task IDs)
        for task_id in (canaries["HELDOUT_ID"], "q-1", "priv-1", "byo-1", "train-001"):
            responses.append(
                (
                    f"get_environment_task:{ref}:{task_id}",
                    _call_tool_raw(
                        anon_client,
                        "get_environment_task",
                        {"ref": ref, "task_id": task_id},
                    ),
                )
            )
        # 5. list_environment_files
        responses.append(
            (
                f"list_environment_files:{ref}",
                _call_tool_raw(anon_client, "list_environment_files", {"ref": ref}),
            )
        )
        # 6. read_environment_file on every adversarial path
        for target_path in forbidden_paths:
            responses.append(
                (
                    f"read_environment_file:{ref}:{target_path}",
                    _call_tool_raw(
                        anon_client,
                        "read_environment_file",
                        {"ref": ref, "path": target_path},
                    ),
                )
            )
        # 7. get_environment_quickstart
        responses.append(
            (
                f"get_environment_quickstart:{ref}",
                _call_tool_raw(
                    anon_client,
                    "get_environment_quickstart",
                    {"ref": ref, "trainer": "alk"},
                ),
            )
        )

    # Assert ZERO canary bytes appear in ANY response!
    for label, raw_bytes in responses:
        for canary_name, canary_value in canaries.items():
            assert canary_value.encode("utf-8") not in raw_bytes, (
                f"LEAK DETECTED: canary {canary_name} appeared in {label}: "
                f"{raw_bytes.decode('utf-8', errors='replace')[:500]}"
            )
