"""Wave 2 Group 1 tests: Bench Releases (P-A) + Lazy Corpora & BYO Bucket Gate (P-C).

Covers:
- CorpusRoster arithmetic against shared ``corpus_roster_vectors.json`` + 12M-scale lazy indexing
  + ``__iter__`` TypeError refusal + split mapping (train -> TRAIN, validation/test -> TEST).
- Playable bench ``world_runtime`` / ``is_bench`` population and ``_release_archives`` root-file
  staging vs byte-identical non-bench staging.
- ``_checked_suite`` bench ``parity_proof`` allowlist (fail-closed) and corpus proof/shard/license
  gates (``CC-BY-NC-4.0`` refused for system releases with ``corpus_license_not_hostable``).
- Composition/customization refusal (``corpus_not_composable``) and non-enumerating ``_suite_summary``.
- ``harness_release_locks.lock_release`` corpus lock schema (``futureagi.corpus-release-lock.v1``)
  and ``verify_playable_pin`` ``X-Lock-Id`` support for corpus releases.
- ``TasksView`` / ``TaskRangeView`` 10k ``split_too_large`` cap, ``TaskGroupsView``,
  ``ReadyRlAccessView`` using ``split_counts()``, and ``HarnessCorporaView`` ``RL_BYO_CORPORA`` gate.
- ``record_call`` / ``record_prompt`` digest-only media recording (max 8, zero base64) and
  ``moves_truncated`` flag at ``_MAX_MOVES`` (500).
- ``rl_corpora.read_grant`` (presigned URLs, 5k cap, 4h cap, egress hosts, redaction; HF BYO grant),
  ``require_corpus_source`` (403/410 enforcement), ``register_byo_corpus`` (signed-in user only,
  SSRF check, system name shadow refusal, exact license acknowledgement).
- ``rl_ready_roster`` corpus refusal and zero non-commercial / forbidden sample data in fixtures.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from simulate.management.commands.register_harness_release import (
    BENCHMARK_PROOF_ENGINES as CMD_BENCHMARK_PROOF_ENGINES,
)
from simulate.models import HarnessEnvironmentRelease, RlSession
from simulate.models.harness_versioning import TaskSplit
from simulate.services import (
    harness_release_locks,
    harness_releases,
    rl_corpora,
    rl_sessions,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.views.rl_front_door import (
    HarnessCorporaView,
    ReadyRlAccessView,
    TaskGroupsView,
    TaskRangeView,
    TasksView,
)

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
VECTORS_PATH = FIXTURES_DIR / "corpus_roster_vectors.json"


# --- Helpers for building valid sealed release dirs in tmp_path --------------------------


def _file_entries(root: Path, exclude: str) -> list[dict[str, object]]:
    entries = []
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        rel = path.relative_to(root).as_posix()
        if rel == exclude:
            continue
        body = path.read_bytes()
        entries.append(
            {
                "path": rel,
                "size": len(body),
                "sha256": hashlib.sha256(body).hexdigest(),
            }
        )
    return entries


def _write_sealed_manifest(root: Path, filename: str, payload: dict) -> dict:
    payload = {**payload, "files": _file_entries(root, filename)}
    digest = harness_releases.release_manifest_digest(payload)
    sealed = {**payload, "digest": digest}
    (root / filename).write_text(json.dumps(sealed, indent=2), encoding="utf-8")
    return sealed


def _make_sealed_env(
    root: Path,
    *,
    name: str = "synthetic_world",
    world_runtime: str | None = None,
) -> dict:
    root.mkdir(parents=True, exist_ok=True)
    (root / "tools.json").write_text("[]", encoding="utf-8")
    (root / "policy.json").write_text("{}", encoding="utf-8")
    manifest: dict = {
        "schema_version": harness_releases.ENVIRONMENT_RELEASE_SCHEMA,
        "name": name,
    }
    if world_runtime:
        manifest["world_runtime"] = world_runtime
    return _write_sealed_manifest(root, "release.json", manifest)


def _make_sealed_bench_suite(
    root: Path,
    *,
    env_digest: str,
    name: str = "bench_suite",
    world_runtime: str = "harbor_bundle_world",
    proof_engine: str = "bench_oracle_nop_contrast",
    parity_matched: bool = True,
    known_failure_matched: bool = True,
    fixture_digest: str | None = None,
) -> dict:
    root.mkdir(parents=True, exist_ok=True)
    scen_dir = root / "scenarios" / "task_1"
    scen_dir.mkdir(parents=True, exist_ok=True)
    (scen_dir / "scenario.json").write_text(
        json.dumps({"use_case": "coding"}), encoding="utf-8"
    )
    parity_proof: dict = {
        "engine": proof_engine,
        "parity_matched": parity_matched,
        "known_failure_matched": known_failure_matched,
    }
    if fixture_digest is not None:
        parity_proof["fixture_digest"] = fixture_digest
    (root / "proofs.json").write_text(
        json.dumps({"parity_proof": parity_proof}), encoding="utf-8"
    )
    (root / "provision.json").write_text(
        json.dumps({"personas": [{"scenario_key": "task_1"}]}), encoding="utf-8"
    )
    manifest = {
        "schema_version": harness_releases.SUITE_RELEASE_SCHEMA,
        "name": name,
        "environment": {"digest": env_digest},
        "world_runtime": world_runtime,
        "scenarios": [{"key": "task_1", "origin": "base", "path": "scenarios/task_1"}],
    }
    return _write_sealed_manifest(root, "suite.json", manifest)


def _make_sealed_corpus_suite(
    root: Path,
    *,
    env_digest: str,
    name: str = "synthetic_corpus_v1",
    spdx: str = "Apache-2.0",
    commercial_use: bool = True,
    text_sha256: str = "a" * 64,
    evaluation_only: bool = False,
    document_overlap: int = 0,
    blind_load_failures: int = 0,
    proof_engine: str = "corpus_index",
    shard_count_override: int | None = None,
    num_blind: int = 5,
) -> tuple[dict, str]:
    root.mkdir(parents=True, exist_ok=True)
    snapshot = "6c5e1f3ffdaf" + "0" * 52
    groups = []
    shards = []
    if not evaluation_only:
        groups.append(
            {
                "key": "en_us.transcription",
                "split": "train",
                "labels": {"language": "en_us", "family": "transcription"},
                "count": 20,
            }
        )
        shards.append(
            {
                "group": 0,
                "first": 0,
                "count": shard_count_override
                if shard_count_override is not None
                else 20,
                "path": "shards/train_0.sqlite.gz",
                "size": 1024,
                "sha256": "1" * 64,
            }
        )
    test_group_idx = len(groups)
    groups.append(
        {
            "key": "en_us.transcription",
            "split": "test",
            "labels": {"language": "en_us", "family": "transcription"},
            "count": 10,
        }
    )
    shards.append(
        {
            "group": test_group_idx,
            "first": 0,
            "count": 10,
            "path": "shards/test_0.sqlite.gz",
            "size": 512,
            "sha256": "2" * 64,
        }
    )
    blind_handles = [
        f"6c5e1f3ffdaf.test.en_us.transcription.{i}" for i in range(num_blind)
    ]
    corpus_doc = {
        "schema_version": rl_corpora.CORPUS_DOCUMENT_SCHEMA,
        "snapshot": snapshot,
        "adapter": "synthetic_asr",
        "adapter_version": 1,
        "split_rule": "document-v1",
        "groups": groups,
        "shards": shards,
        "sources": [
            {
                "path": "data/part-000.parquet",
                "size": 4096,
                "etag": '"abc123"',
                "sha256": None,
            }
        ],
    }
    (root / "corpus.json").write_text(json.dumps(corpus_doc), encoding="utf-8")
    (root / "blind.json").write_text(
        json.dumps({"handles": blind_handles, "count": len(blind_handles)}),
        encoding="utf-8",
    )
    (root / "proofs.json").write_text(
        json.dumps(
            {
                "environment": env_digest,
                "engine": proof_engine,
                "document_overlap": document_overlap,
                "blind_load_failures": blind_load_failures,
            }
        ),
        encoding="utf-8",
    )
    (root / "provision.json").write_text(
        json.dumps({"kind": "corpus", "personas": []}), encoding="utf-8"
    )
    (root / "ATTRIBUTION.md").write_text("Synthetic attribution\n", encoding="utf-8")
    manifest = {
        "schema_version": harness_releases.SUITE_RELEASE_SCHEMA,
        "name": name,
        "source": "corpus",
        "environment": {"digest": env_digest},
        "scenarios": [],
        "corpus": {
            "snapshot": snapshot,
            "adapter": "synthetic_asr",
            "adapter_version": 1,
            "verifier_id": "exact_match.v1",
            "evaluation_only": evaluation_only,
            "license": {
                "spdx": spdx,
                "commercial_use": commercial_use,
                "text_sha256": text_sha256,
                "attribution": "Synthetic attribution",
            },
            "groups": groups,
            "blind_count": len(blind_handles),
        },
    }
    sealed = _write_sealed_manifest(root, "suite.json", manifest)
    return sealed, snapshot


def _tar_bundle_bytes(bundle_root: Path) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for path in sorted(bundle_root.rglob("*")):
            if path.is_file():
                tf.add(path, arcname=path.relative_to(bundle_root).as_posix())
    return buf.getvalue()


# --- 1. CorpusRoster shared vectors & 12M arithmetic tests -------------------------------


def test_corpus_roster_matches_shared_vectors() -> None:
    vectors = json.loads(VECTORS_PATH.read_text(encoding="utf-8"))
    blind = [
        "6c5e1f3ffdaf.test.kn_in.transcription.0",
        "6c5e1f3ffdaf.test.language_id.10",
    ]
    roster = rl_corpora.CorpusRoster(
        snapshot=vectors["snapshot"],
        groups=vectors["groups"],
        blind=blind,
    )

    assert isinstance(roster, rl_sessions._CorpusRosterProtocol)
    assert len(roster.train()) == vectors["expected_counts"]["train"]
    assert (
        len(roster.split_handles("validation"))
        == vectors["expected_counts"]["validation"]
    )
    assert len(roster.split_handles("test")) == vectors["expected_counts"]["test"]
    assert roster.counts() == {
        TaskSplit.TRAIN: vectors["expected_counts"]["train"],
        TaskSplit.TEST: len(blind),
    }

    for case in vectors["index_to_handle"]:
        seq = roster.split_handles(case["split"])
        assert seq[case["index"]] == case["handle"]
        expected_platform_split = (
            TaskSplit.TRAIN if case["split"] == "train" else TaskSplit.TEST
        )
        assert roster.get(case["handle"]) == expected_platform_split
        assert case["handle"] in roster

    for sl in vectors["slice_checks"]:
        seq = roster.split_handles(sl["split"])
        assert seq[sl["start"] : sl["end"]] == sl["handles"]

    for bad in vectors["invalid_handles"]:
        assert roster.get(bad) is None
        assert roster.get(bad, "MISSING") == "MISSING"
        assert bad not in roster

    for oor in vectors["out_of_range_indices"]:
        seq = roster.split_handles(oor["split"])
        idx = oor["index"]
        if idx >= 0:
            with pytest.raises(IndexError):
                _ = seq[idx]

    # __iter__ ALWAYS raises TypeError so no caller can materialize 12M handles
    with pytest.raises(TypeError, match="not enumerable"):
        iter(roster)
    with pytest.raises(TypeError, match="not enumerable"):
        list(roster.values())

    # Public train groups carry prefix-sum start offsets
    train_groups = roster.groups(TaskSplit.TRAIN)
    assert [(g["key"], g["start"], g["count"]) for g in train_groups] == [
        ("kn_in.transcription", 0, 2282),
        ("hi_in.transcription", 2282, 3100),
        ("language_id", 5382, 5382),
    ]


def test_corpus_roster_handles_12m_scale_lazily() -> None:
    groups = [
        {
            "key": f"lang_{i}.ocr",
            "split": "train",
            "labels": {"lang": f"lang_{i}"},
            "count": 1_000_000,
        }
        for i in range(12)
    ]
    groups.append(
        {"key": "eval.ocr", "split": "test", "labels": {"lang": "en"}, "count": 200_000}
    )
    roster = rl_corpora.CorpusRoster(
        snapshot="abcdef012345" + "9" * 52,
        groups=groups,
        blind=["abcdef012345.test.eval.ocr.0"],
    )
    train = roster.train()
    assert len(train) == 12_000_000
    assert train[0] == "abcdef012345.train.lang_0.ocr.0"
    assert train[11_999_999] == "abcdef012345.train.lang_11.ocr.999999"
    assert train[1_999_999:2_000_002] == [
        "abcdef012345.train.lang_1.ocr.999999",
        "abcdef012345.train.lang_2.ocr.0",
        "abcdef012345.train.lang_2.ocr.1",
    ]
    assert "abcdef012345.train.lang_7.ocr.42" in train
    assert "abcdef012345.train.lang_7.ocr.1000000" not in train


def test_fixtures_contain_zero_non_commercial_or_forbidden_corpus_samples() -> None:
    simulate_root = Path(__file__).resolve().parent.parent
    scanned = sorted(simulate_root.rglob("*.json"))
    assert VECTORS_PATH in scanned
    assert len(scanned) >= 2
    for path in scanned:
        # Canonical SPDX digest lookup tables intentionally list CC-BY-NC-4.0's
        # hash so the license validator can recognize and reject NC licenses.
        if path.name == "license_text_sha256.json":
            continue
        # The env hub licence decision vectors list NC ids to pin them as byo_only.
        if path.name == "env_license_vectors.json":
            continue
        # The catalog manifest documents BYO-only non-commercial entries with
        # strictly zero hosted bytes / zero sealed tasks.
        if path.name == "rl_catalog_manifest.json":
            manifest = json.loads(path.read_text(encoding="utf-8"))
            for bundle in manifest.get("bundles", []):
                spdx = str(bundle.get("spdx", "")).lower()
                name = str(bundle.get("name", "")).lower()
                if (
                    "nc" in spdx
                    or "nayana" in name
                    or bundle.get("commercial_use") is False
                ):
                    assert bundle.get("commercial_use") is False, bundle
                    assert bundle.get("sealed") is False, bundle
                    assert bundle.get("backed_task_count") == 0, bundle
                    assert bundle.get("manifest_sha256") is None, bundle
                    split_counts = bundle.get("split_counts") or {}
                    assert split_counts and all(
                        v == 0 for v in split_counts.values()
                    ), bundle
            continue
        content = path.read_text(encoding="utf-8", errors="ignore").lower()
        assert "nayana" not in content, f"Forbidden sample reference in {path}"
        assert "cc-by-nc" not in content, f"Non-commercial license found in {path}"


# --- 2. Playable bench & corpus + _release_archives tests --------------------------------


def test_playable_bench_and_release_archives_staging() -> None:
    env_rel = SimpleNamespace(
        id="env-1",
        parent_id=None,
        name="terminal_bench_2",
        digest="sha256:" + "a" * 64,
        object_key="releases/env.tar.gz",
        manifest={"world_runtime": "harbor_bundle_world"},
    )
    suite_rel = SimpleNamespace(
        id="suite-1",
        environment_id="env-1",
        environment=env_rel,
        name="tb2_v1",
        digest="sha256:" + "b" * 64,
        object_key="releases/suite.tar.gz",
        manifest={"world_runtime": "harbor_bundle_world", "scenarios": []},
        splits={"task_a": "train", "task_b": "test"},
    )
    playable = rl_sessions.Playable.of_release(suite_rel)
    assert playable.is_bench is True
    assert playable.world_runtime == "harbor_bundle_world"
    assert playable.train_tasks() == ["task_a"]
    assert playable.test_tasks() == ["task_b"]

    with patch(
        "simulate.services.harness_releases._download", side_effect=[b"ENV", b"SUITE"]
    ):
        archives = rl_sessions._release_archives(playable)
    assert archives == [
        ("environment_release.tar.gz", b"ENV"),
        ("suite_release.tar.gz", b"SUITE"),
    ]
    with patch(
        "simulate.services.harness_releases._download", side_effect=[b"ENV", b"SUITE"]
    ):
        staged = rl_sessions._staged_archives(playable)
    assert staged == [
        ("environment_release.tar.gz", "", b"ENV"),
        ("suite_release.tar.gz", "", b"SUITE"),
    ]

    # Non-bench release stays byte-identical: ("environment", "environment", ...) + ("suite", "suite", ...)
    std_env = SimpleNamespace(
        id="env-2",
        parent_id=None,
        name="retail",
        digest="sha256:" + "c" * 64,
        object_key="releases/std_env.tar.gz",
        manifest={},
    )
    std_suite = SimpleNamespace(
        id="suite-2",
        environment_id="env-2",
        environment=std_env,
        name="retail_v1",
        digest="sha256:" + "d" * 64,
        object_key="releases/std_suite.tar.gz",
        manifest={"scenarios": [{"key": "s1"}, {"key": "s2"}]},
        splits=None,
    )
    std_playable = rl_sessions.Playable.of_release(std_suite)
    assert std_playable.is_bench is False
    assert std_playable.world_runtime == ""
    with patch(
        "simulate.services.harness_releases._download", side_effect=[b"E2", b"S2"]
    ):
        assert rl_sessions._staged_archives(std_playable) == [
            ("environment", "environment", b"E2"),
            ("suite", "suite", b"S2"),
        ]


# --- 3. _checked_suite bench proof & corpus license/proof gates --------------------------


def test_checked_suite_bench_parity_proof_allowlist(tmp_path: Path) -> None:
    assert CMD_BENCHMARK_PROOF_ENGINES == harness_releases.BENCHMARK_PROOF_ENGINES
    assert harness_releases.BENCHMARK_PROOF_ENGINES == frozenset(
        {"benchmark_grader", "benchmark_grader_parity", "bench_oracle_nop_contrast"}
    )

    env_manifest = _make_sealed_env(
        tmp_path / "env", name="smoldata", world_runtime="harbor_bundle_world"
    )
    # Valid contrast proof passes without PostgreSQL proof
    suite_dir = tmp_path / "suite_ok"
    _make_sealed_bench_suite(
        suite_dir,
        env_digest=env_manifest["digest"],
        proof_engine="bench_oracle_nop_contrast",
        parity_matched=True,
        known_failure_matched=True,
    )
    suite, personas = harness_releases._checked_suite(
        suite_dir, env_manifest["digest"], environment_manifest=env_manifest
    )
    assert suite["world_runtime"] == "harbor_bundle_world"
    assert len(personas) == 1

    # Unknown engine is refused fail-closed
    bad_engine_dir = tmp_path / "suite_bad_engine"
    _make_sealed_bench_suite(
        bad_engine_dir,
        env_digest=env_manifest["digest"],
        proof_engine="untrusted_engine",
    )
    with pytest.raises(HostedHarnessError) as exc_info:
        harness_releases._checked_suite(
            bad_engine_dir, env_manifest["digest"], environment_manifest=env_manifest
        )
    assert exc_info.value.code == "suite_runtime_unproved"

    # parity_matched=False is refused fail-closed
    bad_parity_dir = tmp_path / "suite_bad_parity"
    _make_sealed_bench_suite(
        bad_parity_dir,
        env_digest=env_manifest["digest"],
        parity_matched=False,
    )
    with pytest.raises(HostedHarnessError) as exc_info:
        harness_releases._checked_suite(
            bad_parity_dir, env_manifest["digest"], environment_manifest=env_manifest
        )
    assert exc_info.value.code == "suite_runtime_unproved"

    # P2-1: public_benchmark with world_runtime MUST still require fixture_digest
    pb_bench_dir = tmp_path / "suite_pb_no_digest"
    pb_bench_dir.mkdir(parents=True, exist_ok=True)
    scen_dir = pb_bench_dir / "scenarios" / "task_1"
    scen_dir.mkdir(parents=True, exist_ok=True)
    (scen_dir / "scenario.json").write_text('{"use_case": "coding"}', encoding="utf-8")
    (pb_bench_dir / "proofs.json").write_text(
        json.dumps(
            {
                "parity_proof": {
                    "engine": "bench_oracle_nop_contrast",
                    "parity_matched": True,
                    "known_failure_matched": True,
                }
            }
        ),
        encoding="utf-8",
    )
    (pb_bench_dir / "provision.json").write_text(
        json.dumps({"personas": [{"scenario_key": "task_1"}]}), encoding="utf-8"
    )
    _write_sealed_manifest(
        pb_bench_dir,
        "suite.json",
        {
            "schema_version": harness_releases.SUITE_RELEASE_SCHEMA,
            "name": "pb_bench_no_digest",
            "source": "public_benchmark",
            "environment": {"digest": env_manifest["digest"]},
            "world_runtime": "harbor_bundle_world",
            "scenarios": [
                {"key": "task_1", "origin": "base", "path": "scenarios/task_1"}
            ],
        },
    )
    with pytest.raises(HostedHarnessError) as exc_info:
        harness_releases._checked_suite(
            pb_bench_dir, env_manifest["digest"], environment_manifest=env_manifest
        )
    assert exc_info.value.code == "suite_runtime_unproved"

    # P2-1: non-bench public_benchmark only accepts engine == "benchmark_grader"
    plain_env = _make_sealed_env(tmp_path / "plain_env", name="plain_pb")
    pb_non_bench_dir = tmp_path / "suite_pb_non_bench"
    pb_non_bench_dir.mkdir(parents=True, exist_ok=True)
    scen_dir2 = pb_non_bench_dir / "scenarios" / "task_1"
    scen_dir2.mkdir(parents=True, exist_ok=True)
    (scen_dir2 / "scenario.json").write_text('{"use_case": "coding"}', encoding="utf-8")
    (pb_non_bench_dir / "proofs.json").write_text(
        json.dumps(
            {
                "parity_proof": {
                    "engine": "bench_oracle_nop_contrast",
                    "parity_matched": True,
                    "known_failure_matched": True,
                    "fixture_digest": "sha256:" + "a" * 64,
                }
            }
        ),
        encoding="utf-8",
    )
    (pb_non_bench_dir / "provision.json").write_text(
        json.dumps({"personas": [{"scenario_key": "task_1"}]}), encoding="utf-8"
    )
    _write_sealed_manifest(
        pb_non_bench_dir,
        "suite.json",
        {
            "schema_version": harness_releases.SUITE_RELEASE_SCHEMA,
            "name": "pb_non_bench",
            "source": "public_benchmark",
            "environment": {"digest": plain_env["digest"]},
            "scenarios": [
                {"key": "task_1", "origin": "base", "path": "scenarios/task_1"}
            ],
        },
    )
    with pytest.raises(HostedHarnessError) as exc_info:
        harness_releases._checked_suite(
            pb_non_bench_dir, plain_env["digest"], environment_manifest=plain_env
        )
    assert exc_info.value.code == "suite_runtime_unproved"


def test_checked_suite_corpus_license_and_proof_gates(tmp_path: Path) -> None:
    env_manifest = _make_sealed_env(tmp_path / "env", name="synthetic_asr")

    # Commercial Apache-2.0 system corpus passes
    ok_dir = tmp_path / "corpus_ok"
    _make_sealed_corpus_suite(
        ok_dir,
        env_digest=env_manifest["digest"],
        spdx="Apache-2.0",
        commercial_use=True,
    )
    suite, personas = harness_releases._checked_suite(
        ok_dir,
        env_manifest["digest"],
        environment_manifest=env_manifest,
        organization=None,
    )
    assert suite["source"] == "corpus"
    assert personas == []

    # CC-BY-NC-4.0 MUST be refused for system release (no flag overrides!)
    nc_dir = tmp_path / "corpus_nc"
    _make_sealed_corpus_suite(
        nc_dir,
        env_digest=env_manifest["digest"],
        spdx="CC-BY-NC-4.0",
        commercial_use=False,
    )
    with override_settings(RL_BYO_CORPORA=True):
        with pytest.raises(HostedHarnessError) as exc_info:
            harness_releases._checked_suite(
                nc_dir,
                env_manifest["digest"],
                environment_manifest=env_manifest,
                organization=None,
            )
    assert exc_info.value.code == "corpus_license_not_hostable"

    # Non-zero document overlap refused
    overlap_dir = tmp_path / "corpus_overlap"
    _make_sealed_corpus_suite(
        overlap_dir, env_digest=env_manifest["digest"], document_overlap=1
    )
    with pytest.raises(HostedHarnessError) as exc_info:
        harness_releases._checked_suite(
            overlap_dir,
            env_manifest["digest"],
            environment_manifest=env_manifest,
            organization=None,
        )
    assert exc_info.value.code == "suite_runtime_unproved"

    # Non-zero blind load failures refused
    blind_fail_dir = tmp_path / "corpus_blind_fail"
    _make_sealed_corpus_suite(
        blind_fail_dir, env_digest=env_manifest["digest"], blind_load_failures=2
    )
    with pytest.raises(HostedHarnessError) as exc_info:
        harness_releases._checked_suite(
            blind_fail_dir,
            env_manifest["digest"],
            environment_manifest=env_manifest,
            organization=None,
        )
    assert exc_info.value.code == "suite_runtime_unproved"

    # Group count != shard count refused
    shard_mismatch_dir = tmp_path / "corpus_shard_mismatch"
    _make_sealed_corpus_suite(
        shard_mismatch_dir, env_digest=env_manifest["digest"], shard_count_override=19
    )
    with pytest.raises(HostedHarnessError) as exc_info:
        harness_releases._checked_suite(
            shard_mismatch_dir,
            env_manifest["digest"],
            environment_manifest=env_manifest,
            organization=None,
        )
    assert exc_info.value.code == "release_invalid"


# --- 4. Views: 10k split_too_large cap, TaskGroupsView, ReadyRlAccessView ----------------


def test_tasks_and_task_range_cap_and_task_groups_view() -> None:
    big_roster = rl_corpora.CorpusRoster(
        snapshot="6c5e1f3ffdaf" + "0" * 52,
        groups=[
            {
                "key": "en.asr",
                "split": "train",
                "labels": {"lang": "en"},
                "count": 15_000,
            },
            {"key": "en.asr", "split": "test", "labels": {"lang": "en"}, "count": 50},
        ],
        blind=["6c5e1f3ffdaf.test.en.asr.0"],
    )
    playable = rl_sessions.Playable(
        lock=None,
        roster=big_roster,
        environment_release=SimpleNamespace(
            name="big_asr", digest="sha256:" + "a" * 64
        ),
        suite_release=SimpleNamespace(
            name="v1",
            digest="sha256:" + "b" * 64,
            environment=SimpleNamespace(name="big_asr", digest="sha256:" + "a" * 64),
        ),
    )

    factory = APIRequestFactory()
    user = SimpleNamespace(is_authenticated=True, is_anonymous=False)

    def _call(view_cls, method: str, path: str, data=None):
        req = getattr(factory, method)(path, data=data, format="json")
        force_authenticate(req, user=user)
        req.org_api_key = SimpleNamespace(
            id="key-1", type="rl_trainer", simulation_environment_id=None
        )
        with patch("simulate.views.rl_front_door._playable", return_value=playable):
            return view_cls.as_view()(req, env_name="big_asr@v1")

    # /tasks over 10,000 handles -> 400 split_too_large
    resp = _call(TasksView, "post", "/big_asr@v1/tasks", {"split": "train"})
    assert resp.status_code == 400
    assert resp.data["error"] == "split_too_large"

    # /task_range over 10,000 -> 400 split_too_large
    resp_range_big = _call(
        TaskRangeView,
        "post",
        "/big_asr@v1/task_range",
        {"split": "train", "start": 0, "stop": 10_001},
    )
    assert resp_range_big.status_code == 400
    assert resp_range_big.data["error"] == "split_too_large"

    # /task_range within cap succeeds
    resp_range_ok = _call(
        TaskRangeView,
        "post",
        "/big_asr@v1/task_range",
        {"split": "train", "start": 0, "stop": 3},
    )
    assert resp_range_ok.status_code == 200
    assert json.loads(resp_range_ok.content)["tasks"] == [
        "6c5e1f3ffdaf.train.en.asr.0",
        "6c5e1f3ffdaf.train.en.asr.1",
        "6c5e1f3ffdaf.train.en.asr.2",
    ]

    # /task_groups returns train groups and refuses test split
    resp_groups = _call(TaskGroupsView, "get", "/big_asr@v1/task_groups")
    assert resp_groups.status_code == 200
    assert json.loads(resp_groups.content)["groups"] == [
        {"key": "en.asr", "labels": {"lang": "en"}, "start": 0, "count": 15_000}
    ]
    resp_groups_test = _call(
        TaskGroupsView, "post", "/big_asr@v1/task_groups", {"split": "test"}
    )
    assert resp_groups_test.status_code == 403
    assert resp_groups_test.data["error"] == "test_split_refused"


def test_check_test_create_requires_blind_membership_for_corpora() -> None:
    roster = rl_corpora.CorpusRoster(
        snapshot="6c5e1f3ffdaf" + "0" * 52,
        groups=[
            {"key": "en.asr", "split": "train", "labels": {}, "count": 5},
            {"key": "en.asr", "split": "test", "labels": {}, "count": 10},
        ],
        blind=["6c5e1f3ffdaf.test.en.asr.0", "6c5e1f3ffdaf.test.en.asr.1"],
    )
    playable = rl_sessions.Playable(
        lock=None, roster=roster, environment_release=None, suite_release=None
    )
    assert rl_sessions._check_test_create(
        {"task_spec": "6c5e1f3ffdaf.test.en.asr.0"}, playable
    ) == {"task_spec": "6c5e1f3ffdaf.test.en.asr.0"}

    # Non-blind test handle must be refused
    with pytest.raises(HostedHarnessError) as exc_info:
        rl_sessions._check_test_create(
            {"task_spec": "6c5e1f3ffdaf.test.en.asr.9"}, playable
        )
    assert exc_info.value.code == "unknown_task"


# --- 5. Media digest extraction & moves_truncated at _MAX_MOVES --------------------------


def test_extract_media_digests_caps_at_8_and_never_stores_base64() -> None:
    raw_png = b"\x89PNG\r\n\x1a\nfake-image-payload"
    b64_png = base64.b64encode(raw_png).decode("ascii")
    raw_wav = b"RIFF\x24\x00\x00\x00WAVEfmt "
    b64_wav = base64.b64encode(raw_wav).decode("ascii")

    blocks = [
        {"type": "image", "mimeType": "image/png", "data": b64_png, "detail": {}},
        {
            "type": "text",
            "text": "[audio clip, 1.0 s, 16000 Hz mono WAV, in detail.futureagi_audio]",
            "detail": {
                "futureagi_audio": {
                    "data": b64_wav,
                    "mimeType": "audio/wav",
                    "sampleRate": 16000,
                    "numFrames": 16000,
                }
            },
        },
        *[
            {
                "type": "image",
                "mimeType": "image/jpeg",
                "data": b64_png,
                "detail": {"sha256": f"{i:064x}", "bytes": 100 + i},
            }
            for i in range(12)
        ],
    ]
    extracted = rl_sessions._extract_media_digests(blocks)
    assert len(extracted) == 8
    assert extracted[0] == {
        "mimeType": "image/png",
        "sha256": hashlib.sha256(raw_png).hexdigest(),
        "bytes": len(raw_png),
    }
    assert extracted[1] == {
        "mimeType": "audio/wav",
        "sha256": hashlib.sha256(raw_wav).hexdigest(),
        "bytes": len(raw_wav),
    }
    serialized = json.dumps(extracted)
    assert b64_png not in serialized
    assert b64_wav not in serialized


def test_read_grant_presigns_hosted_corpus_and_caps_ttl() -> None:
    corpus_doc = {
        "schema_version": rl_corpora.CORPUS_DOCUMENT_SCHEMA,
        "snapshot": "6c5e1f3ffdaf" + "0" * 52,
        "adapter": "synthetic_asr",
        "adapter_version": 1,
        "split_rule": "doc-v1",
        "groups": [{"key": "en.asr", "split": "train", "labels": {}, "count": 10}],
        "shards": [
            {
                "group": 0,
                "first": 0,
                "count": 10,
                "path": "shards/s0.sqlite.gz",
                "size": 100,
                "sha256": "1" * 64,
            }
        ],
        "sources": [{"path": "data/p0.parquet", "size": 200, "etag": '"e1"'}],
    }
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        raw = json.dumps(corpus_doc).encode("utf-8")
        info = tarfile.TarInfo("corpus.json")
        info.size = len(raw)
        tf.addfile(info, io.BytesIO(raw))

    suite = SimpleNamespace(
        id="suite-1",
        name="synthetic_v1",
        organization_id=None,
        deleted=False,
        object_key="releases/suite.tar.gz",
        environment=SimpleNamespace(name="synthetic_asr", deleted=False),
        manifest={
            "source": "corpus",
            "corpus": {
                "snapshot": corpus_doc["snapshot"],
                "license": {
                    "spdx": "Apache-2.0",
                    "commercial_use": True,
                    "text_sha256": "a" * 64,
                },
            },
        },
    )
    playable = SimpleNamespace(suite_release=suite)
    seen_ttls: list[timedelta] = []

    def _fake_presign(bucket, key, *, expires):
        seen_ttls.append(expires)
        return f"https://storage.example.com/{bucket}/{key}?X-Amz-Signature=deadbeef"

    with (
        override_settings(RL_CORPUS_BUCKET="private-corpora"),
        patch(
            "simulate.services.harness_releases._download", return_value=buf.getvalue()
        ),
        patch(
            "tfc.utils.storage_client.get_presigned_object_url",
            side_effect=_fake_presign,
        ),
    ):
        bundle = rl_corpora.read_grant(playable, ttl_seconds=99_999)

    assert bundle is not None
    assert set(bundle["grant"]["urls"]) == {"shards/s0.sqlite.gz", "data/p0.parquet"}
    assert bundle["egress_hosts"] == ["storage.example.com"]
    assert len(bundle["redact_values"]) == 2
    assert all(
        ttl == timedelta(seconds=rl_corpora.MAX_GRANT_TTL_SECONDS) for ttl in seen_ttls
    )


# --- 6. DB-backed tests: locks, pins, moves_truncated, BYO gate, commands ----------------


@pytest.mark.django_db
def test_corpus_lock_and_pin_and_composition_refusal(
    organization, tmp_path: Path
) -> None:
    env_dir = tmp_path / "env"
    suite_dir = tmp_path / "suite"
    env_manifest = _make_sealed_env(env_dir, name="synthetic_asr")
    _make_sealed_corpus_suite(
        suite_dir,
        env_digest=env_manifest["digest"],
        name="synthetic_asr_v1",
        spdx="CC-BY-4.0",
        commercial_use=True,
        num_blind=5,
    )

    uploaded: dict[str, bytes] = {}

    def _fake_upload(key: str, body: bytes) -> None:
        uploaded[key] = body

    def _fake_download(key: str) -> bytes:
        return uploaded[key]

    with (
        patch("simulate.services.harness_releases._upload", side_effect=_fake_upload),
        patch(
            "simulate.services.harness_releases._download", side_effect=_fake_download
        ),
    ):
        env_rel, suite_rel = harness_releases.register_release(
            env_dir, suite_dir, organization=None
        )
        lock = harness_release_locks.lock_release(suite_rel)

    assert lock.document["schema_version"] == harness_release_locks.CORPUS_SCHEMA
    assert "splits" not in lock.document
    assert lock.document["train"] == 20
    assert lock.document["test"] == 5

    # Summary reports counts without iterating roster
    summary = harness_releases._suite_summary(
        suite_rel, harness_release_locks.lock_summary(lock)
    )
    assert summary["train_count"] == 20
    assert summary["test_count"] == 5
    assert summary["source"] == "corpus"

    # verify_playable_pin accepts X-Lock-Id matching HarnessReleaseLock.id for corpora
    playable = rl_sessions.Playable.of_release(suite_rel)
    rl_sessions.verify_playable_pin(playable, lock_id=str(lock.id))
    with pytest.raises(HostedHarnessError) as mismatch:
        rl_sessions.verify_playable_pin(
            playable, lock_id="00000000-0000-0000-0000-000000000000"
        )
    assert mismatch.value.code == "lock_mismatch"

    # Composition / customization refused with corpus_not_composable
    with pytest.raises(HostedHarnessError) as comp_err:
        harness_releases.customization_payload(
            organization,
            suite=suite_rel,
            name="custom_copy",
            change="change something",
            idempotency_key="idem-1",
        )
    assert comp_err.value.code == "corpus_not_composable"


@pytest.mark.django_db
def test_record_call_sets_moves_truncated_at_max_moves_and_records_media(
    organization,
) -> None:
    now = datetime.now(UTC)
    session = RlSession.no_workspace_objects.create(
        organization=organization,
        sandbox_token="tok",
        last_seen_at=now,
        expires_at=now + timedelta(minutes=15),
        moves=[{"tool": "noop"} for _ in range(rl_sessions._MAX_MOVES - 1)],
        moves_truncated=False,
        release={},
    )
    img_b64 = base64.b64encode(b"png-bytes").decode("ascii")
    answer = {
        "ok": True,
        "output": {
            "blocks": [
                {"type": "text", "text": "ok"},
                {
                    "type": "image",
                    "mimeType": "image/png",
                    "data": img_b64,
                    "detail": {},
                },
            ]
        },
    }
    sse = f"event: end\ndata: {json.dumps(answer)}\n\n".encode()

    # 500th move fits -> moves_truncated remains False, move carries media digest (no base64)
    rl_sessions.record_call(session.id, b'{"name": "look"}', sse)
    session.refresh_from_db()
    assert len(session.moves) == rl_sessions._MAX_MOVES
    assert session.moves_truncated is False
    assert session.moves[-1]["media"][0]["mimeType"] == "image/png"
    assert img_b64 not in json.dumps(session.moves)

    # 501st move exceeds _MAX_MOVES -> moves_truncated flips to True
    rl_sessions.record_call(session.id, b'{"name": "look"}', sse)
    session.refresh_from_db()
    assert len(session.moves) == rl_sessions._MAX_MOVES
    assert session.moves_truncated is True
    assert rl_sessions.session_view(session)["moves_truncated"] is True


@pytest.mark.django_db
def test_byo_corpus_flag_gate_acknowledgement_and_require_corpus_source(
    organization, user, tmp_path: Path
) -> None:
    bundle_dir = tmp_path / "byo_bundle"
    env_manifest = _make_sealed_env(
        bundle_dir / "environment", name="customer_private_ocr"
    )
    _make_sealed_corpus_suite(
        bundle_dir / "suite",
        env_digest=env_manifest["digest"],
        name="customer_ocr_v1",
        spdx="CC-BY-NC-4.0",
        commercial_use=False,
        text_sha256="f" * 64,
        num_blind=5,
    )
    archive = _tar_bundle_bytes(bundle_dir)

    # 1. RL_BYO_CORPORA=False refuses view and service with 404
    factory = APIRequestFactory()
    req = factory.post(
        "/simulate/api/harness-corpora/",
        data={"archive_b64": base64.b64encode(archive).decode("ascii")},
        format="json",
    )
    force_authenticate(req, user=user)
    with override_settings(RL_BYO_CORPORA=False):
        resp = HarnessCorporaView.as_view()(req)
    assert resp.status_code == 404

    # 2. API key caller refused with 403 user_session_required
    with override_settings(RL_BYO_CORPORA=True):
        with pytest.raises(HostedHarnessError) as api_key_err:
            rl_corpora.register_byo_corpus(
                organization=organization,
                user=user,
                api_key=SimpleNamespace(id="key-1"),
                archive_bytes=archive,
                provider="s3",
                bucket="cust-bucket",
                probe_fn=None,
            )
        assert api_key_err.value.code == "user_session_required"

    # 3. Missing / mismatched license acknowledgement refused
    with override_settings(RL_BYO_CORPORA=True):
        with pytest.raises(HostedHarnessError) as ack_err:
            rl_corpora.register_byo_corpus(
                organization=organization,
                user=user,
                archive_bytes=archive,
                provider="s3",
                bucket="cust-bucket",
                license_acknowledgement={
                    "spdx": "CC-BY-NC-4.0",
                    "text_sha256": "0" * 64,
                    "non_commercial_use_only": True,
                },
                probe_fn=None,
            )
        assert ack_err.value.code == "corpus_license_unacknowledged"

    # 4. Valid registration succeeds atomically and require_corpus_source enforces active source
    with (
        override_settings(RL_BYO_CORPORA=True),
        patch("simulate.services.harness_releases._upload"),
    ):
        env_rel, suite_rel, source = rl_corpora.register_byo_corpus(
            organization=organization,
            user=user,
            archive_bytes=archive,
            provider="s3",
            bucket="cust-bucket",
            region="us-east-1",
            credentials={"access_key": "AKIA_TEST", "secret_key": "SECRET_TEST"},
            license_acknowledgement={
                "spdx": "CC-BY-NC-4.0",
                "text_sha256": "f" * 64,
                "non_commercial_use_only": True,
            },
            probe_fn=None,
        )
    assert env_rel.organization_id == organization.id
    assert suite_rel.organization_id == organization.id
    assert source.acknowledged_by_id == user.id
    assert rl_corpora.require_corpus_source(suite_rel, organization).id == source.id

    # Deleting source causes 410 release_removed on use
    source.delete()
    with pytest.raises(HostedHarnessError) as deleted_err:
        rl_corpora.require_corpus_source(suite_rel, organization)
    assert deleted_err.value.status_code == 410
    assert deleted_err.value.code == "release_removed"


@pytest.mark.django_db
def test_rl_ready_roster_command_refuses_corpus_by_name(tmp_path: Path) -> None:
    pinned = tmp_path / "ready_environments.json"
    pinned.write_text(
        json.dumps(
            {
                "environments": [
                    {
                        "name": "fleurs_asr",
                        "source": "corpus",
                        "environment": "sha256:" + "a" * 64,
                        "suite": "sha256:" + "b" * 64,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(CommandError, match="corpus release"):
        call_command(
            "rl_ready_roster", "--world", "fleurs_asr", "--pinned", str(pinned)
        )


def test_ready_rl_access_view_uses_split_counts_without_iterating_corpus() -> None:
    roster = rl_corpora.CorpusRoster(
        snapshot="6c5e1f3ffdaf" + "0" * 52,
        groups=[
            {"key": "en.asr", "split": "train", "labels": {}, "count": 500_000},
            {"key": "en.asr", "split": "test", "labels": {}, "count": 1_000},
        ],
        blind=["6c5e1f3ffdaf.test.en.asr.0", "6c5e1f3ffdaf.test.en.asr.1"],
    )
    env_rel = SimpleNamespace(
        name="synthetic_asr", digest="sha256:" + "a" * 64, manifest={}
    )
    suite_rel = SimpleNamespace(
        id="11111111-1111-1111-1111-111111111111",
        name="v1",
        digest="sha256:" + "b" * 64,
        environment=env_rel,
        manifest={
            "source": "corpus",
            "corpus": {
                "snapshot": "6c5e1f3ffdaf" + "0" * 52,
                "groups": [
                    {"key": "en.asr", "split": "train", "labels": {}, "count": 500_000},
                    {"key": "en.asr", "split": "test", "labels": {}, "count": 1_000},
                ],
                "blind": ["6c5e1f3ffdaf.test.en.asr.0", "6c5e1f3ffdaf.test.en.asr.1"],
            },
        },
        splits=None,
    )
    sessions_qs = MagicMock()
    sessions_qs.order_by.return_value = []
    factory = APIRequestFactory()
    req = factory.get(f"/simulate/api/rl-access/ready/{suite_rel.id}/")
    force_authenticate(req, user=SimpleNamespace(is_authenticated=True))

    with (
        patch(
            "simulate.views.rl_front_door.rl_ready.ready_access_release",
            return_value=(suite_rel, sessions_qs),
        ),
        patch(
            "simulate.views.rl_front_door.rl_sessions.rl_api_base_url",
            return_value="https://rl.example.com",
        ),
    ):
        resp = ReadyRlAccessView.as_view()(req, suite_release_id=suite_rel.id)

    assert resp.status_code == 200
    assert resp.data["train_tasks"] == 500_000
    assert resp.data["test_tasks"] == 2
    assert len(roster.train()) == 500_000


# --- 7. Wave 2 Review Remediation Regression Tests (P1-3, P1-5, P1-6, P2-11..16) ---------


@pytest.mark.django_db
def test_bench_suite_registration_persists_splits_and_serves_release_roster(
    tmp_path: Path,
) -> None:
    """P1-6: bench registration must persist sealed splits.json into HarnessSuiteRelease.splits
    so Playable.of_release -> release_roster serves the sealed benchmark split."""
    env_dir = tmp_path / "bench_env"
    suite_dir = tmp_path / "bench_suite"
    env_manifest = _make_sealed_env(
        env_dir, name="tb2_world", world_runtime="harbor_bundle_world"
    )
    suite_dir.mkdir(parents=True, exist_ok=True)
    (suite_dir / "proofs.json").write_text(
        json.dumps(
            {
                "parity_proof": {
                    "engine": "bench_oracle_nop_contrast",
                    "parity_matched": True,
                    "known_failure_matched": True,
                }
            }
        ),
        encoding="utf-8",
    )
    (suite_dir / "splits.json").write_text(
        json.dumps(
            {
                "rule": "bench-sealed-v1",
                "splits": {
                    "tb2_train_1": "train",
                    "tb2_test_1": "test",
                    "tb2_test_2": "test",
                },
            }
        ),
        encoding="utf-8",
    )
    _write_sealed_manifest(
        suite_dir,
        "suite.json",
        {
            "schema_version": harness_releases.SUITE_RELEASE_SCHEMA,
            "name": "tb2_v1",
            "environment": {"digest": env_manifest["digest"]},
            "world_runtime": "harbor_bundle_world",
            "scenarios": [],
        },
    )

    with patch("simulate.services.harness_releases._upload"):
        _env_rel, suite_rel = harness_releases.register_release(
            env_dir, suite_dir, organization=None
        )

    assert suite_rel.splits == {
        "tb2_train_1": "train",
        "tb2_test_1": "test",
        "tb2_test_2": "test",
    }
    playable = rl_sessions.Playable.of_release(suite_rel)
    assert playable.is_bench is True
    assert rl_sessions.release_roster(suite_rel) == suite_rel.splits
    assert playable.train_tasks() == ["tb2_train_1"]
    assert playable.test_tasks() == ["tb2_test_1", "tb2_test_2"]


@pytest.mark.django_db
def test_record_prompt_never_writes_prompt_media_on_get(organization) -> None:
    """P1-5: record_prompt (GET /prompt) must not write prompt_media into RlSession.release."""
    now = datetime.now(UTC)
    session = RlSession.no_workspace_objects.create(
        organization=organization,
        sandbox_token="tok-prompt",
        last_seen_at=now,
        expires_at=now + timedelta(minutes=15),
        release={"environment": {"name": "demo"}},
    )
    img_b64 = base64.b64encode(b"png-bytes").decode("ascii")
    image_only = json.dumps(
        [{"type": "image", "mimeType": "image/png", "data": img_b64}]
    ).encode()
    rl_sessions.record_prompt(session.id, image_only)
    session.refresh_from_db()
    assert session.first_message == ""
    assert session.release == {"environment": {"name": "demo"}}
    assert "prompt_media" not in session.release

    text_and_image = json.dumps(
        [
            {"type": "image", "mimeType": "image/png", "data": img_b64},
            {"type": "text", "text": "Transcribe this."},
        ]
    ).encode()
    rl_sessions.record_prompt(session.id, text_and_image)
    session.refresh_from_db()
    assert session.first_message == "Transcribe this."
    assert "prompt_media" not in session.release


def test_byo_ssrf_region_bypass_and_endpoint_and_probe_hardening() -> None:
    """P1-3 + P2-12: S3 region SSRF bypass, private endpoints, and probe failures
    must all refuse with 400 and never leak presigned URLs."""
    # P1-3: S3 region bypass attempt ("10.0.0.5.nip.io#") MUST be refused with 400
    for bad_region in (
        "10.0.0.5.nip.io#",
        "us-east-1:8080",
        "us-east-1/evil",
        "US-EAST-1",
        "a" * 33,
    ):
        with pytest.raises(HostedHarnessError) as err:
            rl_corpora._validate_byo_endpoint(
                "s3", "", "cust-bucket", region=bad_region
            )
        assert err.value.status_code == 400
        assert err.value.code == "corpus_region_invalid"

    # Private IP endpoint refused with 400
    with pytest.raises(HostedHarnessError) as err:
        rl_corpora._validate_byo_endpoint(
            "s3", "http://127.0.0.1:9000", "cust-bucket", region="us-east-1"
        )
    assert err.value.status_code == 400
    assert err.value.code == "corpus_endpoint_invalid"

    # MinIO without endpoint refused with 400
    with pytest.raises(HostedHarnessError) as err:
        rl_corpora._validate_byo_endpoint(
            "minio", "", "cust-bucket", region="us-east-1"
        )
    assert err.value.status_code == 400
    assert err.value.code == "corpus_endpoint_invalid"

    # HF off-domain endpoint refused with 400
    with pytest.raises(HostedHarnessError) as err:
        rl_corpora._validate_byo_endpoint(
            "hf", "https://evil.example.com/ds", "org/ds", region=""
        )
    assert err.value.status_code == 400
    assert err.value.code == "corpus_endpoint_invalid"

    # Probe network/SSRF/oversize errors convert to 400 WITHOUT leaking presigned URL
    secret_presigned = (
        "https://s3.us-east-1.amazonaws.com/b/k?X-Amz-Signature=TOPSECRET"
    )
    with patch.object(
        rl_corpora,
        "safe_fetch",
        side_effect=rl_corpora.SsrfBlocked(f"blocked {secret_presigned}"),
    ):
        with pytest.raises(HostedHarnessError) as err:
            rl_corpora._probe_fetch(secret_presigned)
        assert err.value.status_code == 400
        assert "TOPSECRET" not in err.value.message

    with patch.object(
        rl_corpora,
        "safe_fetch",
        side_effect=rl_corpora.BodyTooLarge("too big"),
    ):
        with pytest.raises(HostedHarnessError) as err:
            rl_corpora._probe_fetch(secret_presigned)
        assert err.value.status_code == 400
        assert err.value.code == "corpus_source_probe_failed"
        assert "TOPSECRET" not in err.value.message


def test_corpus_license_fail_closed_nc_variants_and_shard_cap() -> None:
    """P2-11, P2-13, P2-14: missing system license fails closed, case-insensitive NC
    patterns refused, and > MAX_CORPUS_SHARDS refused."""
    # P2-11: system corpus missing license block fails closed with 403
    no_license_suite = SimpleNamespace(
        name="broken_system_corpus",
        organization_id=None,
        deleted=False,
        environment=SimpleNamespace(deleted=False),
        manifest={"source": "corpus", "corpus": {"snapshot": "a" * 64}},
    )
    with pytest.raises(HostedHarnessError) as err:
        rl_corpora.require_corpus_source(no_license_suite, None)
    assert err.value.status_code == 403
    assert err.value.code == "corpus_license_not_hostable"

    # P2-14: case-insensitive NC variants cannot claim commercial_use=True
    for nc_spdx in ("cc-by-nc-4.0", "CC-BY-NC-SA-4.0", "CC-BY-NC-ND-3.0", "Custom-NC"):
        assert rl_corpora.is_non_commercial_spdx(nc_spdx) is True
        with pytest.raises(HostedHarnessError) as err:
            rl_corpora.validate_corpus_license(
                {
                    "spdx": nc_spdx,
                    "commercial_use": True,
                    "text_sha256": "a" * 64,
                },
                is_system_release=False,
                suite_name="test_nc",
            )
        assert err.value.code == "corpus_license_invalid"

    # P2-13: > MAX_CORPUS_SHARDS refused in _collect_grant_paths
    too_many_shards = {
        "sources": [{"path": "data/p0.parquet"}],
        "shards": [
            {"path": f"shards/s{i}.sqlite.gz"}
            for i in range(rl_corpora.MAX_CORPUS_SHARDS + 1)
        ],
    }
    with pytest.raises(HostedHarnessError) as err:
        rl_corpora._collect_grant_paths(too_many_shards)
    assert err.value.code == "corpus_too_many_shards"


@pytest.mark.django_db
def test_byo_view_refuses_api_key_nondict_json_oversized_upload_and_name_shadow(
    organization, user, tmp_path: Path
) -> None:
    """P2-12, P2-14, P2-16, P2-19: HarnessCorporaView enforces user-only (403 on API key),
    rejects non-dict JSON (400, never 500), checks upload size before .read(), and
    blocks case-insensitive system name shadowing (409)."""
    factory = APIRequestFactory()

    # 1. API key caller refused with 403 user_session_required at view gate
    req_key = factory.post(
        "/simulate/api/harness-corpora/",
        data={"provider": "s3", "bucket": "b", "archive_b64": "e30="},
        format="json",
    )
    force_authenticate(req_key, user=user)
    req_key.org_api_key = SimpleNamespace(id="key-1")
    with override_settings(RL_BYO_CORPORA=True):
        resp_key = HarnessCorporaView.as_view()(req_key)
    assert resp_key.status_code == 403
    assert resp_key.data["error"] == "user_session_required"

    # 2. Non-dict JSON body refused with 400 (never AttributeError 500)
    req_list = factory.post(
        "/simulate/api/harness-corpora/",
        data=json.dumps(["not", "an", "object"]),
        content_type="application/json",
    )
    force_authenticate(req_list, user=user)
    with override_settings(RL_BYO_CORPORA=True):
        resp_list = HarnessCorporaView.as_view()(req_list)
    assert resp_list.status_code == 400

    # 3. Case-insensitive system name shadowing refused with 409
    with harness_releases.owned_by_organization(None):
        HarnessEnvironmentRelease.no_workspace_objects.create(
            organization=None,
            name="Retail",
            digest="sha256:" + "9" * 64,
            object_key="releases/sys_retail.tar.gz",
            manifest={"name": "Retail"},
            tools=[],
            policy={},
        )
    bundle_dir = tmp_path / "shadow_bundle"
    env_manifest = _make_sealed_env(bundle_dir / "environment", name="retail")
    _make_sealed_corpus_suite(
        bundle_dir / "suite",
        env_digest=env_manifest["digest"],
        name="retail_v1",
        spdx="Apache-2.0",
        commercial_use=True,
        num_blind=5,
    )
    archive = _tar_bundle_bytes(bundle_dir)
    with override_settings(RL_BYO_CORPORA=True):
        with pytest.raises(HostedHarnessError) as shadow_err:
            rl_corpora.register_byo_corpus(
                organization=organization,
                user=user,
                archive_bytes=archive,
                provider="s3",
                bucket="cust-bucket",
                region="us-east-1",
                probe_fn=None,
            )
        assert shadow_err.value.status_code == 409
        assert shadow_err.value.code == "corpus_name_conflicts_system"


def test_byo_probe_accepts_realistic_shard_over_1mib_and_caps_over_64mib() -> None:
    """N-1: Realistic 20k-row shards (>1 MiB gzipped) pass probe with max_bytes=declared size;
    shards over 64 MiB are refused upfront before any network call; Parquet footer stays 1 MiB."""
    shard_payload = b"S" * (1_600_000)  # 1.6 MB > 1 MiB
    shard_sha = hashlib.sha256(shard_payload).hexdigest()
    corpus_doc = {
        "shards": [
            {
                "path": "index/shard_00000.sqlite.gz",
                "size": len(shard_payload),
                "sha256": shard_sha,
            }
        ],
        "sources": [
            {
                "path": "data/part_00000.parquet",
                "size": 4096,
            }
        ],
    }

    calls: list[dict[str, Any]] = []

    def _fake_safe_fetch(url: str, **kwargs: Any) -> Any:
        calls.append({"url": url, "max_bytes": kwargs.get("max_bytes")})
        if url.endswith(".sqlite.gz"):
            return SimpleNamespace(status_code=200, content=shard_payload, headers={})
        return SimpleNamespace(status_code=206, content=b"0000PAR1", headers={})

    with patch("simulate.services.rl_corpora.safe_fetch", side_effect=_fake_safe_fetch):
        rl_corpora._default_probe_byo_source(
            provider="hf",
            endpoint="https://huggingface.co/datasets/acme/big-corpus/resolve/main",
            region="",
            bucket="acme/big-corpus",
            prefix="",
            credentials={},
            corpus_doc=corpus_doc,
        )

    assert len(calls) == 2
    assert calls[0]["max_bytes"] == len(shard_payload)
    assert calls[1]["max_bytes"] == rl_corpora.MAX_PROBE_BODY_BYTES

    # Oversized shard (> 64 MiB) is refused upfront with zero network calls.
    oversized_doc = {
        "shards": [
            {
                "path": "index/huge.sqlite.gz",
                "size": rl_corpora.MAX_PROBE_SHARD_BYTES + 1,
                "sha256": "a" * 64,
            }
        ],
        "sources": [{"path": "data/part_00000.parquet", "size": 4096}],
    }
    with patch("simulate.services.rl_corpora.safe_fetch") as mock_fetch:
        with pytest.raises(HostedHarnessError) as oversized_err:
            rl_corpora._default_probe_byo_source(
                provider="hf",
                endpoint="https://huggingface.co/datasets/acme/big-corpus/resolve/main",
                region="",
                bucket="acme/big-corpus",
                prefix="",
                credentials={},
                corpus_doc=oversized_doc,
            )
        assert oversized_err.value.code == "corpus_source_probe_failed"
        assert oversized_err.value.status_code == 400
        mock_fetch.assert_not_called()
