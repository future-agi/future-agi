"""Unit tests for RL catalog manifest, idempotent seeding, legal gate, 0189 linearity, and P2-Q coming_soon."""

from __future__ import annotations

import ast
import hashlib
import io
import json
import tarfile
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from django.test import override_settings

from simulate.models.harness_benchmark import BenchmarkAccessStatus
from simulate.serializers.harness_benchmark import (
    HarnessBenchmarkCatalogEntrySerializer,
)
from simulate.services import public_benchmarks, rl_catalog_seed, rl_corpora
from simulate.services.hosted_harness import HostedHarnessError

SIMULATE_ROOT = Path(__file__).resolve().parents[1]
MANIFEST_PATH = SIMULATE_ROOT / "rl_catalog_manifest.json"
LICENSE_FIXTURE_PATH = (
    Path(__file__).resolve().parent / "fixtures" / "license_text_sha256.json"
)
MIGRATIONS_DIR = SIMULATE_ROOT / "migrations"

EXPECTED_HOSTED_BUNDLES = frozenset(
    {
        "fleurs_asr",
        "sarvam_indic_ocr",
        "smoldataenvs",
        "retro_env",
        "scott_wu_math",
        "openai_math_lean",
        "latex_ocr_fixture",
        "street_geolocation",
        "portsim_barcelona",
        "airops_bts",
        "designworld",
        "wordle",
        "desktop_cua",
        "jupyter_agent",
        "watercolour",
    }
)
EXPECTED_BYO_BUNDLES = frozenset(
    {"nayana_ocr", "fineproof", "mimo_v26_rl", "latex_ocr"}
)


def _sample_catalog_entry(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "id": "synthetic-coming-soon",
        "name": "Synthetic Coming Soon Benchmark",
        "family": "synthetic",
        "domain": "math",
        "modality": "tool",
        "agent_type": "tool_agent",
        "description": "Upcoming benchmark awaiting release sealing.",
        "upstream": "github.com/example/synthetic",
        "upstream_url": "https://github.com/example/synthetic",
        "license": "Apache-2.0",
        "default_revision": "v1.0.0",
        "latest_revision": "v1.0.0",
        "available_revisions": [
            {
                "revision": "v1.0.0",
                "label": "v1.0.0",
                "release_prefix": "syn-v1",
                "released_at": "2026-12-01",
            }
        ],
        "grader_kind": "exact_match",
        "grader_label": "Exact match",
        "metric_name": "pass@1",
        "default_repeats": 1,
        "upstream_total_tasks": 50,
        "default_splits": {"train": 40, "test": 10},
        "known_failure_task": "syn-kf-1",
        "access_status": "coming_soon",
        "access_note": "Sealing in progress; available in next release.",
    }
    base.update(overrides)
    return base


# --- P2-Q: First-class coming_soon AccessStatus ---------------------------------------------


def test_coming_soon_access_status_not_coerced_to_available_and_preserves_note() -> (
    None
):
    raw = _sample_catalog_entry()
    spec = public_benchmarks._spec_from_catalog_entry(raw)

    assert spec.access_status == BenchmarkAccessStatus.COMING_SOON
    assert spec.access_status == "coming_soon"
    assert spec.access_label == "Coming soon"
    assert spec.access_note == "Sealing in progress; available in next release."

    payload = spec.as_catalog_dict()
    assert payload["access_status"] == "coming_soon"
    assert payload["access_note"] == "Sealing in progress; available in next release."

    serializer = HarnessBenchmarkCatalogEntrySerializer(data=payload)
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["access_status"] == "coming_soon"
    assert (
        serializer.validated_data["access_note"]
        == "Sealing in progress; available in next release."
    )


def test_coming_soon_benchmark_is_not_importable_as_available() -> None:
    spec = public_benchmarks._spec_from_catalog_entry(_sample_catalog_entry())
    with (
        patch.object(public_benchmarks, "get_benchmark_spec", return_value=spec),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        public_benchmarks.create_benchmark_import(
            organization=MagicMock(),
            workspace=MagicMock(),
            user=MagicMock(),
            benchmark_id=spec.id,
        )

    assert exc_info.value.code == "benchmark_coming_soon"
    assert exc_info.value.status_code == 403
    assert "Sealing in progress" in exc_info.value.message


# --- Pinned manifest & legal gate -----------------------------------------------------------


def test_pinned_manifest_has_15_hosted_4_byo_canonical_hashes_and_no_12m_claim() -> (
    None
):
    raw_text = MANIFEST_PATH.read_text(encoding="utf-8")
    assert "12,172,041" not in raw_text
    assert "12172041" not in raw_text

    doc = rl_catalog_seed.load_catalog_manifest(MANIFEST_PATH)
    assert doc["schema_version"] == "futureagi.catalog-manifest.v1"

    canonical_hashes = json.loads(LICENSE_FIXTURE_PATH.read_text(encoding="utf-8"))
    entries = doc["entries"]
    hosted_names: set[str] = set()
    byo_names: set[str] = set()

    for entry in entries:
        validated = rl_catalog_seed.validate_catalog_entry(
            entry, canonical_hashes=canonical_hashes
        )
        if validated["commercial_use"]:
            hosted_names.add(validated["name"])
            assert validated["spdx"] in rl_catalog_seed.HOSTABLE_CORPUS_LICENSES
            assert (
                validated["license_text_sha256"] == canonical_hashes[validated["spdx"]]
            )
            if validated["backed_task_count"] > 0:
                assert validated["environment_digest"].startswith("sha256:")
                assert validated["suite_digest"].startswith("sha256:")
                assert validated["sealed_at"] is not None
            else:
                assert entry.get("sealed") is not True
            assert (
                rl_catalog_seed.license_label_for(validated["spdx"], True)
                == "Commercially Clean Hosted"
            )
        else:
            byo_names.add(validated["name"])
            assert validated["backed_task_count"] == 0
            assert (
                rl_catalog_seed.license_label_for(validated["spdx"], False)
                == "BYO Required"
            )

    assert hosted_names == EXPECTED_HOSTED_BUNDLES
    assert byo_names == EXPECTED_BYO_BUNDLES
    assert len(hosted_names) == 15
    assert len(byo_names) == 4


@pytest.mark.parametrize("bad_spdx", ["CC-BY-NC-4.0", "UNVERIFIED", "CC-BY-NC-ND-4.0"])
def test_legal_gate_refuses_non_hostable_license_as_commercial_hosted(
    bad_spdx: str,
) -> None:
    canonical_hashes = json.loads(LICENSE_FIXTURE_PATH.read_text(encoding="utf-8"))
    bad_entry = {
        "name": "bad_hosted_bundle",
        "spdx": bad_spdx,
        "commercial_use": True,
        "license_text_sha256": canonical_hashes.get(bad_spdx, "a" * 64),
        "backed_task_count": 100,
        "upstream_total_tasks": 100,
        "split_counts": {"train": 80, "test": 20},
    }
    with pytest.raises(
        rl_catalog_seed.CatalogSeedError, match="HOSTABLE_CORPUS_LICENSES"
    ):
        rl_catalog_seed.validate_catalog_entry(
            bad_entry, canonical_hashes=canonical_hashes
        )


def test_legal_gate_refuses_mismatched_spdx_sha256_on_hosted_entry() -> None:
    canonical_hashes = json.loads(LICENSE_FIXTURE_PATH.read_text(encoding="utf-8"))
    bad_entry = {
        "name": "tampered_hash_bundle",
        "spdx": "Apache-2.0",
        "commercial_use": True,
        "license_text_sha256": "0" * 64,
        "backed_task_count": 10,
        "upstream_total_tasks": 10,
        "split_counts": {"train": 8, "test": 2},
    }
    with pytest.raises(rl_catalog_seed.CatalogSeedError, match="does not match"):
        rl_catalog_seed.validate_catalog_entry(
            bad_entry, canonical_hashes=canonical_hashes
        )


def test_hosted_entry_with_backed_tasks_requires_digests_and_sealed_at() -> None:
    canonical_hashes = json.loads(LICENSE_FIXTURE_PATH.read_text(encoding="utf-8"))
    base = {
        "name": "wordle",
        "spdx": "Apache-2.0",
        "commercial_use": True,
        "license_text_sha256": canonical_hashes["Apache-2.0"],
        "backed_task_count": 50,
        "upstream_total_tasks": 50,
        "split_counts": {"train": 40, "test": 10},
    }
    with pytest.raises(rl_catalog_seed.CatalogSeedError, match="environment_digest"):
        rl_catalog_seed.validate_catalog_entry(
            {
                **base,
                "environment_digest": "",
                "suite_digest": "",
                "sealed_at": "2026-12-16T20:00:00Z",
            },
            canonical_hashes=canonical_hashes,
        )
    with pytest.raises(rl_catalog_seed.CatalogSeedError, match="sealed_at"):
        rl_catalog_seed.validate_catalog_entry(
            {
                **base,
                "environment_digest": "sha256:" + "a" * 64,
                "suite_digest": "sha256:" + "b" * 64,
                "sealed_at": None,
            },
            canonical_hashes=canonical_hashes,
        )
    with pytest.raises(
        rl_catalog_seed.CatalogSeedError, match="offline synthetic fixtures"
    ):
        rl_catalog_seed.validate_catalog_entry(
            {
                **base,
                "environment_digest": "sha256:" + "a" * 64,
                "suite_digest": "sha256:" + "b" * 64,
                "sealed_at": "2026-12-16T20:00:00Z",
                "offline_fixture_used": True,
            },
            canonical_hashes=canonical_hashes,
        )
    # Unsealed metadata entry with backed_task_count=0 is allowed.
    unsealed = rl_catalog_seed.validate_catalog_entry(
        {
            **base,
            "backed_task_count": 0,
            "split_counts": {"train": 0, "validation": 0, "test": 0},
            "environment_digest": "",
            "suite_digest": "",
            "sealed_at": None,
            "sealed": False,
        },
        canonical_hashes=canonical_hashes,
    )
    assert unsealed["backed_task_count"] == 0
    assert unsealed["sealed_at"] is None


def test_seed_rl_catalog_is_in_operator_startup_mutation_commands() -> None:
    from model_hub.apps import OPERATOR_STARTUP_MUTATION_COMMANDS

    assert "seed_rl_catalog" in OPERATOR_STARTUP_MUTATION_COMMANDS


def test_seed_rl_catalog_idempotency_and_per_entry_failure_isolation(
    tmp_path: Path,
) -> None:
    canonical_hashes = json.loads(LICENSE_FIXTURE_PATH.read_text(encoding="utf-8"))
    manifest = {
        "schema_version": "futureagi.catalog-manifest.v1",
        "bundles": [
            {
                "name": "wordle",
                "spdx": "Apache-2.0",
                "commercial_use": True,
                "license_text_sha256": canonical_hashes["Apache-2.0"],
                "attribution": "FineEnvs wordle",
                "domain": "stateful_game",
                "module": "00-environments-101",
                "backed_task_count": 50,
                "upstream_total_tasks": 50,
                "split_counts": {"train": 40, "test": 10},
                "environment_digest": "sha256:" + "1" * 64,
                "suite_digest": "sha256:" + "2" * 64,
                "alk_commit": "7248f183d",
                "sealed_at": "2026-12-16T20:00:00Z",
            },
            {
                "name": "bad_nc_hosted",
                "spdx": "CC-BY-NC-4.0",
                "commercial_use": True,
                "license_text_sha256": canonical_hashes["CC-BY-NC-4.0"],
                "backed_task_count": 10,
                "upstream_total_tasks": 10,
                "split_counts": {"train": 10, "test": 0},
                "environment_digest": "sha256:" + "3" * 64,
                "suite_digest": "sha256:" + "4" * 64,
                "sealed_at": "2026-12-16T20:00:00Z",
            },
            {
                "name": "nayana_ocr",
                "spdx": "CC-BY-NC-4.0",
                "commercial_use": False,
                "license_text_sha256": canonical_hashes["CC-BY-NC-4.0"],
                "backed_task_count": 0,
                "upstream_total_tasks": 0,
                "split_counts": {"train": 0, "test": 0},
                "environment_digest": "",
                "suite_digest": "",
                "sealed_at": None,
            },
        ],
    }
    manifest_file = tmp_path / "catalog.json"
    manifest_file.write_text(json.dumps(manifest), encoding="utf-8")

    stored: dict[str, dict[str, object]] = {}

    def fake_registered(entry: dict[str, object]) -> bool:
        existing = stored.get(str(entry["name"]))
        if existing is None:
            return False
        keys = (
            "name",
            "spdx",
            "commercial_use",
            "license_text_sha256",
            "attribution",
            "evaluation_only",
            "domain",
            "module",
            "backed_task_count",
            "upstream_total_tasks",
            "split_counts",
            "environment_digest",
            "suite_digest",
            "alk_commit",
            "sealed_at",
        )
        return all(existing.get(k) == entry.get(k) for k in keys)

    upsert_calls: list[str] = []

    def fake_upsert(validated: dict[str, object]) -> bool:
        upsert_calls.append(str(validated["name"]))
        stored[str(validated["name"])] = dict(validated)
        return False

    with (
        patch.object(rl_catalog_seed, "registered", side_effect=fake_registered),
        patch.object(rl_catalog_seed, "_upsert_entry", side_effect=fake_upsert),
    ):
        # Dry run writes nothing
        dry = rl_catalog_seed.seed_rl_catalog(manifest_path=manifest_file, dry_run=True)
        assert dry.registered == ["wordle", "nayana_ocr"]
        assert "bad_nc_hosted" in dry.failed
        assert upsert_calls == []

        # First real run registers valid entries and isolates bad_nc_hosted
        first = rl_catalog_seed.seed_rl_catalog(manifest_path=manifest_file)
        assert first.registered == ["wordle", "nayana_ocr"]
        assert first.present == []
        assert "bad_nc_hosted" in first.failed
        assert upsert_calls == ["wordle", "nayana_ocr"]

        # Second real run finds both present and performs ZERO additional DB writes
        second = rl_catalog_seed.seed_rl_catalog(manifest_path=manifest_file)
        assert second.registered == []
        assert second.present == ["wordle", "nayana_ocr"]
        assert "bad_nc_hosted" in second.failed
        assert upsert_calls == ["wordle", "nayana_ocr"]


# --- Migration 0206 linear single-leaf check ------------------------------------------------


def test_migration_0206_is_create_model_only_and_single_simulate_leaf() -> None:
    """Check 0206_rlcatalogentry only creates its model; simulate keeps one leaf.

    Later simulate migrations may follow 0206, so the leaf is not pinned to it.
    """
    migration_files = sorted(
        p for p in MIGRATIONS_DIR.glob("*.py") if p.name != "__init__.py"
    )
    all_names = {p.stem for p in migration_files}
    depended_on: set[str] = set()
    deps_of_0206: list[tuple[str, str]] = []
    ops_of_0206: list[str] = []

    for path in migration_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == "Migration":
                for stmt in node.body:
                    if isinstance(stmt, ast.Assign):
                        for target in stmt.targets:
                            if (
                                isinstance(target, ast.Name)
                                and target.id == "dependencies"
                            ):
                                if isinstance(stmt.value, (ast.List, ast.Tuple)):
                                    for elt in stmt.value.elts:
                                        if (
                                            isinstance(elt, ast.Tuple)
                                            and len(elt.elts) == 2
                                            and all(
                                                isinstance(c, ast.Constant)
                                                for c in elt.elts
                                            )
                                        ):
                                            app_label = str(elt.elts[0].value)
                                            mig_name = str(elt.elts[1].value)
                                            if app_label == "simulate":
                                                depended_on.add(mig_name)
                                            if path.stem == "0206_rlcatalogentry":
                                                deps_of_0206.append(
                                                    (app_label, mig_name)
                                                )
                            if (
                                path.stem == "0206_rlcatalogentry"
                                and isinstance(target, ast.Name)
                                and target.id == "operations"
                                and isinstance(stmt.value, (ast.List, ast.Tuple))
                            ):
                                for op in stmt.value.elts:
                                    if isinstance(op, ast.Call) and isinstance(
                                        op.func, ast.Attribute
                                    ):
                                        ops_of_0206.append(op.func.attr)

    leaves = all_names - depended_on
    assert len(leaves) == 1, f"Expected a single simulate leaf, got {leaves}"
    assert "0206_rlcatalogentry" in all_names
    assert deps_of_0206 == [("simulate", "0205_harnesscorpussource")]
    assert ops_of_0206 == ["CreateModel"]


def test_lookup_catalog_metadata_reads_manifest_without_recomputing_counts() -> None:
    by_name = rl_catalog_seed._manifest_entries_by_name()
    geo = rl_catalog_seed.lookup_catalog_metadata(
        name="street_geolocation",
        is_system=True,
        by_name=by_name,
        by_suite_digest={},
    )
    assert geo is not None
    assert geo["license_spdx"] == "CC-BY-SA-4.0"
    assert geo["license_label"] == "Commercially Clean Hosted"
    assert geo["commercial_use"] is True
    assert isinstance(geo["backed_task_count"], int) and geo["backed_task_count"] >= 0
    assert geo["upstream_total_tasks"] == 2000

    nayana = rl_catalog_seed.lookup_catalog_metadata(
        name="nayana_ocr",
        is_system=True,
        by_name=by_name,
        by_suite_digest={},
    )
    assert nayana is not None
    assert nayana["license_spdx"] == "CC-BY-NC-4.0"
    assert nayana["license_label"] == "BYO Required"
    assert nayana["commercial_use"] is False
    assert nayana["backed_task_count"] == 0
    assert SimpleNamespace(**nayana).evaluation_only is False


def test_lookup_catalog_metadata_never_enriches_org_release_by_name_collision() -> None:
    by_name = rl_catalog_seed._manifest_entries_by_name()
    digest = "sha256:" + "e" * 64
    by_digest = {digest: by_name["wordle"]}

    # Arbitrary user-created org release named "wordle" must NOT inherit ALK metadata.
    assert (
        rl_catalog_seed.lookup_catalog_metadata(
            name="wordle",
            is_system=False,
            by_name=by_name,
            by_suite_digest=by_digest,
        )
        is None
    )
    # System release matches by name.
    assert (
        rl_catalog_seed.lookup_catalog_metadata(
            name="wordle",
            is_system=True,
            by_name=by_name,
            by_suite_digest=by_digest,
        )
        is not None
    )
    # Cryptographically digest-matched release matches even when is_system=False.
    matched = rl_catalog_seed.lookup_catalog_metadata(
        name="custom-org-copy",
        suite_digest=digest,
        is_system=False,
        by_name=by_name,
        by_suite_digest=by_digest,
    )
    assert matched is not None
    assert matched["license_spdx"] == "Apache-2.0"


def test_registered_checks_all_persisted_fields() -> None:
    entry = {
        "name": "wordle",
        "spdx": "Apache-2.0",
        "commercial_use": True,
        "license_text_sha256": "0" * 64,
        "attribution": "Updated attribution",
        "evaluation_only": False,
        "domain": "stateful_game",
        "module": "00-environments-101",
        "backed_task_count": 50,
        "upstream_total_tasks": 50,
        "split_counts": {"train": 40, "test": 10},
        "environment_digest": "sha256:" + "1" * 64,
        "suite_digest": "sha256:" + "2" * 64,
        "alk_commit": "7248f183d",
        "sealed_at": None,
    }
    fake_qs = MagicMock()
    fake_qs.exists.return_value = True
    fake_suite = SimpleNamespace(pk="suite-uuid-1")
    with (
        patch.object(rl_catalog_seed, "_resolve_system_suite", return_value=fake_suite),
        patch.object(
            rl_catalog_seed.RlCatalogEntry.objects,
            "filter",
            return_value=fake_qs,
        ) as filter_mock,
    ):
        assert rl_catalog_seed.registered(entry) is True

    _, kwargs = filter_mock.call_args
    expected_keys = {
        "name",
        "spdx",
        "commercial_use",
        "license_text_sha256",
        "attribution",
        "evaluation_only",
        "domain",
        "module",
        "backed_task_count",
        "upstream_total_tasks",
        "split_counts",
        "environment_digest",
        "suite_digest",
        "alk_commit",
        "sealed_at",
        "suite_id",
    }
    assert set(kwargs.keys()) == expected_keys
    assert kwargs["suite_id"] == "suite-uuid-1"


# --- Option #1: Bundle download, safe unpack, staging & read_grant fallback ----------------


def _build_tar_gz(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel_path, data in files.items():
            info = tarfile.TarInfo(rel_path)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class _FakeStorageClient:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], tuple[bytes, str]] = {}
        self.put_calls: list[tuple[str, str]] = []
        self.stat_calls: list[tuple[str, str]] = []
        self.get_calls: list[tuple[str, str]] = []

    def bucket_exists(self, bucket: str) -> bool:
        return True

    def stat_object(self, bucket: str, key: str) -> SimpleNamespace:
        self.stat_calls.append((bucket, key))
        if (bucket, key) not in self.objects:
            raise FileNotFoundError(key)
        body, content_type = self.objects[(bucket, key)]
        return SimpleNamespace(size=len(body), content_type=content_type)

    def get_object(self, bucket: str, key: str) -> Any:
        self.get_calls.append((bucket, key))
        if (bucket, key) not in self.objects:
            raise FileNotFoundError(key)
        body, _content_type = self.objects[(bucket, key)]

        class _Resp:
            def read(self) -> bytes:
                return body

            def close(self) -> None:
                return None

            def release_conn(self) -> None:
                return None

        return _Resp()

    def put_object(
        self,
        bucket: str,
        key: str,
        stream: io.BytesIO,
        length: int,
        *,
        content_type: str = "application/octet-stream",
    ) -> None:
        data = stream.read(length)
        self.objects[(bucket, key)] = (data, content_type)
        self.put_calls.append((bucket, key))


def test_download_url_and_archive_metadata_validation_and_byo_refusal(
    tmp_path: Path,
) -> None:
    canonical_hashes = json.loads(LICENSE_FIXTURE_PATH.read_text(encoding="utf-8"))

    # Valid download_url accepted
    ok_manifest = tmp_path / "ok.json"
    ok_manifest.write_text(
        json.dumps(
            {
                "schema_version": "futureagi.catalog-manifest.v1",
                "download_url": "https://github.com/future-agi/agent-learning-kit/releases/download/rl-catalog-v1/",
                "bundles": [],
            }
        ),
        encoding="utf-8",
    )
    loaded = rl_catalog_seed.load_catalog_manifest(ok_manifest)
    assert loaded["download_url"].endswith("/")

    # Invalid download_url values rejected
    for bad_url in (
        "http://example.com/releases/",
        "https://example.com/releases",
        "https:///",
        "",
        "https://example.com/releases/?token=abc",
        123,
    ):
        bad_manifest = tmp_path / "bad_url.json"
        bad_manifest.write_text(
            json.dumps(
                {
                    "schema_version": "futureagi.catalog-manifest.v1",
                    "download_url": bad_url,
                    "bundles": [],
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(rl_catalog_seed.CatalogSeedError, match="download_url"):
            rl_catalog_seed.load_catalog_manifest(bad_manifest)

    # Valid archive metadata on commercial hosted entry
    hosted_base = {
        "name": "wordle",
        "spdx": "Apache-2.0",
        "commercial_use": True,
        "license_text_sha256": canonical_hashes["Apache-2.0"],
        "backed_task_count": 50,
        "upstream_total_tasks": 50,
        "split_counts": {"train": 40, "test": 10},
        "environment_digest": "sha256:" + "1" * 64,
        "suite_digest": "sha256:" + "2" * 64,
        "sealed_at": "2026-12-16T20:00:00Z",
        "archive": "rl-catalog-wordle.tar.gz",
        "archive_sha256": "a" * 64,
        "archive_size": 4096,
    }
    validated = rl_catalog_seed.validate_catalog_entry(
        hosted_base, canonical_hashes=canonical_hashes
    )
    assert validated["archive"] == "rl-catalog-wordle.tar.gz"
    assert validated["archive_sha256"] == "a" * 64
    assert validated["archive_size"] == 4096

    # Invalid archive filenames, hashes, sizes, or partial fields rejected
    for bad_patch in (
        {"archive": "wordle.tar.gz"},
        {"archive": "../rl-catalog-wordle.tar.gz"},
        {"archive": "rl-catalog-WORDLE.tar.gz"},
        {"archive_sha256": "short"},
        {"archive_sha256": "A" * 64},
        {"archive_size": 0},
        {"archive_size": -10},
        {"archive_size": True},
        {"archive_size": rl_catalog_seed.MAX_ARCHIVE_BYTES + 1},
        {"archive_sha256": None},
    ):
        with pytest.raises(rl_catalog_seed.CatalogSeedError):
            rl_catalog_seed.validate_catalog_entry(
                {**hosted_base, **bad_patch}, canonical_hashes=canonical_hashes
            )

    # LEGAL SAFETY INVARIANT: commercial_use=False BYO entries MUST NEVER have archive fields
    byo_base = {
        "name": "nayana_ocr",
        "spdx": "CC-BY-NC-4.0",
        "commercial_use": False,
        "license_text_sha256": canonical_hashes["CC-BY-NC-4.0"],
        "backed_task_count": 0,
        "upstream_total_tasks": 0,
        "split_counts": {"train": 0, "test": 0},
    }
    # Explicit nulls on BYO entry are permitted
    byo_clean = rl_catalog_seed.validate_catalog_entry(
        {
            **byo_base,
            "archive": None,
            "archive_sha256": None,
            "archive_size": None,
        },
        canonical_hashes=canonical_hashes,
    )
    assert byo_clean["archive"] is None

    for forbidden in (
        {"archive": "rl-catalog-nayana_ocr.tar.gz"},
        {"archive_sha256": "b" * 64},
        {"archive_size": 1024},
        {"archive_size": 0},
        {
            "archive": "rl-catalog-nayana_ocr.tar.gz",
            "archive_sha256": "b" * 64,
            "archive_size": 1024,
        },
    ):
        with pytest.raises(rl_catalog_seed.CatalogSeedError, match="BYO-only"):
            rl_catalog_seed.validate_catalog_entry(
                {**byo_base, **forbidden}, canonical_hashes=canonical_hashes
            )


def test_unpack_catalog_bundle_accepts_valid_and_rejects_unsafe_members(
    tmp_path: Path,
) -> None:
    good = _build_tar_gz(
        {
            "environment/release.json": b"{}",
            "suite/suite.json": b"{}",
            "shards/train_0.sqlite.gz": b"shard-bytes",
            "manifest.sha256": b"deadbeef  shards/train_0.sqlite.gz\n",
            "ATTRIBUTION.md": b"Attribution\n",
            "UPSTREAM_LICENSE": b"MIT License\n",
        }
    )
    dest = tmp_path / "good"
    dest.mkdir()
    rl_catalog_seed.unpack_catalog_bundle(good, dest)
    assert (dest / "shards" / "train_0.sqlite.gz").read_bytes() == b"shard-bytes"
    assert (dest / "ATTRIBUTION.md").read_text(encoding="utf-8") == "Attribution\n"
    assert (dest / "UPSTREAM_LICENSE").read_text(encoding="utf-8") == "MIT License\n"

    # Symlink rejected
    sym_buf = io.BytesIO()
    with tarfile.open(fileobj=sym_buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("shards/link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tf.addfile(info)
    with pytest.raises(rl_catalog_seed.CatalogSeedError, match="not a regular file"):
        rl_catalog_seed.unpack_catalog_bundle(sym_buf.getvalue(), tmp_path / "sym")

    # Hardlink rejected
    lnk_buf = io.BytesIO()
    with tarfile.open(fileobj=lnk_buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("shards/hardlink")
        info.type = tarfile.LNKTYPE
        info.linkname = "environment/release.json"
        tf.addfile(info)
    with pytest.raises(rl_catalog_seed.CatalogSeedError, match="not a regular file"):
        rl_catalog_seed.unpack_catalog_bundle(lnk_buf.getvalue(), tmp_path / "lnk")

    # Path traversal (`..`), absolute path, and unexpected root files/dirs rejected
    for bad_path in (
        "shards/../../etc/passwd",
        "/etc/passwd",
        "unexpected.txt",
        "other_dir/file.txt",
    ):
        bad_archive = _build_tar_gz({bad_path: b"nope"})
        with pytest.raises(rl_catalog_seed.CatalogSeedError, match="outside allowed"):
            rl_catalog_seed.unpack_catalog_bundle(bad_archive, tmp_path / "bad_path")

    # Oversized file count rejected
    many = _build_tar_gz(
        {
            "shards/a.bin": b"1",
            "shards/b.bin": b"2",
            "shards/c.bin": b"3",
        }
    )
    with (
        patch.object(rl_catalog_seed, "MAX_BUNDLE_FILES", 2),
        pytest.raises(rl_catalog_seed.CatalogSeedError, match="maximum file count"),
    ):
        rl_catalog_seed.unpack_catalog_bundle(many, tmp_path / "too_many")

    # Oversized total unpacked bytes rejected
    big = _build_tar_gz({"shards/big.bin": b"x" * 64})
    with (
        patch.object(rl_catalog_seed, "MAX_UNPACKED_BYTES", 32),
        pytest.raises(rl_catalog_seed.CatalogSeedError, match="maximum unpacked size"),
    ):
        rl_catalog_seed.unpack_catalog_bundle(big, tmp_path / "too_big")


def test_download_bundle_enforces_exact_size_sha256_and_error_classes() -> None:
    payload = b"catalog-bundle-content"
    sha = hashlib.sha256(payload).hexdigest()
    url = "https://github.com/future-agi/agent-learning-kit/releases/download/v1/rl-catalog-wordle.tar.gz"

    class _FakeStreamResponse:
        def __init__(self, chunks: list[bytes], status_code: int = 200) -> None:
            self._chunks = chunks
            self.status_code = status_code

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                req = httpx.Request("GET", url)
                resp = httpx.Response(self.status_code, request=req)
                raise httpx.HTTPStatusError("not found", request=req, response=resp)

        def iter_bytes(self):
            yield from self._chunks

    class _FakeClient:
        def __init__(self, resp: _FakeStreamResponse) -> None:
            self._resp = resp

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def stream(self, method: str, target_url: str):
            return self._resp

    # Matching size + sha succeeds
    with patch.object(
        rl_catalog_seed.httpx,
        "Client",
        return_value=_FakeClient(_FakeStreamResponse([payload[:8], payload[8:]])),
    ):
        assert (
            rl_catalog_seed.download_bundle(url, sha256=sha, size=len(payload))
            == payload
        )

    # Oversized stream refused early
    with (
        patch.object(
            rl_catalog_seed.httpx,
            "Client",
            return_value=_FakeClient(_FakeStreamResponse([payload, b"extra"])),
        ),
        pytest.raises(rl_catalog_seed.CatalogSeedError, match="larger than"),
    ):
        rl_catalog_seed.download_bundle(url, sha256=sha, size=len(payload))

    # Wrong SHA-256 refused
    with (
        patch.object(
            rl_catalog_seed.httpx,
            "Client",
            return_value=_FakeClient(_FakeStreamResponse([payload])),
        ),
        pytest.raises(rl_catalog_seed.CatalogSeedError, match="not the archive"),
    ):
        rl_catalog_seed.download_bundle(url, sha256="0" * 64, size=len(payload))

    # HTTP 404 converts to CatalogSeedError (isolated, not UNREACHABLE)
    with (
        patch.object(
            rl_catalog_seed.httpx,
            "Client",
            return_value=_FakeClient(_FakeStreamResponse([], status_code=404)),
        ),
        pytest.raises(rl_catalog_seed.CatalogSeedError, match="HTTP 404"),
    ):
        rl_catalog_seed.download_bundle(url, sha256=sha, size=len(payload))


def test_seed_rl_catalog_download_bundles_idempotency_isolation_and_unreachable(
    tmp_path: Path,
) -> None:
    canonical_hashes = json.loads(LICENSE_FIXTURE_PATH.read_text(encoding="utf-8"))

    fleurs_env_digest = "sha256:" + "1" * 64
    fleurs_suite_digest = "sha256:" + "2" * 64
    fleurs_archive = _build_tar_gz(
        {
            "environment/release.json": json.dumps(
                {"digest": fleurs_env_digest}
            ).encode(),
            "suite/suite.json": json.dumps(
                {"source": "corpus", "digest": fleurs_suite_digest}
            ).encode(),
            "suite/corpus.json": json.dumps(
                {
                    "schema_version": rl_corpora.CORPUS_DOCUMENT_SCHEMA,
                    "sources": [
                        {
                            "path": "af_za/train/0.parquet",
                            "size": 1024,
                            "etag": '"e1"',
                            "remote_url": "https://huggingface.co/api/datasets/google/fleurs/parquet/af_za/train/0.parquet",
                        }
                    ],
                    "shards": [],
                }
            ).encode(),
            "shards/train_0.sqlite.gz": b"fleurs-train-shard",
            "shards/test_0.sqlite.gz": b"fleurs-test-shard",
            "ATTRIBUTION.md": b"FLEURS CC-BY-4.0\n",
        }
    )

    wordle_env_digest = "sha256:" + "3" * 64
    wordle_suite_digest = "sha256:" + "4" * 64
    wordle_archive = _build_tar_gz(
        {
            "environment/release.json": json.dumps(
                {"digest": wordle_env_digest}
            ).encode(),
            "suite/suite.json": json.dumps(
                {"source": "bench", "digest": wordle_suite_digest}
            ).encode(),
            "shards/tasks.json": b'{"tasks": 50}',
        }
    )

    tampered_archive = _build_tar_gz({"shards/x.bin": b"tampered"})

    manifest = {
        "schema_version": "futureagi.catalog-manifest.v1",
        "download_url": "https://github.com/future-agi/agent-learning-kit/releases/download/rl-catalog-v1/",
        "bundles": [
            {
                "name": "fleurs_asr",
                "spdx": "CC-BY-4.0",
                "commercial_use": True,
                "license_text_sha256": canonical_hashes["CC-BY-4.0"],
                "attribution": "Google FLEURS",
                "domain": "multilingual_asr",
                "module": "06-multilingual",
                "backed_task_count": 100,
                "upstream_total_tasks": 100,
                "split_counts": {"train": 80, "test": 20},
                "environment_digest": fleurs_env_digest,
                "suite_digest": fleurs_suite_digest,
                "alk_commit": "abc123",
                "sealed_at": "2026-12-17T14:21:17Z",
                "archive": "rl-catalog-fleurs_asr.tar.gz",
                "archive_sha256": hashlib.sha256(fleurs_archive).hexdigest(),
                "archive_size": len(fleurs_archive),
            },
            {
                "name": "tampered_bundle",
                "spdx": "Apache-2.0",
                "commercial_use": True,
                "license_text_sha256": canonical_hashes["Apache-2.0"],
                "backed_task_count": 10,
                "upstream_total_tasks": 10,
                "split_counts": {"train": 10, "test": 0},
                "environment_digest": "sha256:" + "5" * 64,
                "suite_digest": "sha256:" + "6" * 64,
                "alk_commit": "abc123",
                "sealed_at": "2026-12-17T14:21:17Z",
                "archive": "rl-catalog-tampered_bundle.tar.gz",
                "archive_sha256": "f" * 64,  # intentionally mismatched
                "archive_size": len(tampered_archive),
            },
            {
                "name": "wordle",
                "spdx": "Apache-2.0",
                "commercial_use": True,
                "license_text_sha256": canonical_hashes["Apache-2.0"],
                "backed_task_count": 50,
                "upstream_total_tasks": 50,
                "split_counts": {"train": 40, "test": 10},
                "environment_digest": wordle_env_digest,
                "suite_digest": wordle_suite_digest,
                "alk_commit": "abc123",
                "sealed_at": "2026-12-17T14:21:17Z",
                "archive": "rl-catalog-wordle.tar.gz",
                "archive_sha256": hashlib.sha256(wordle_archive).hexdigest(),
                "archive_size": len(wordle_archive),
            },
            {
                "name": "nayana_ocr",
                "spdx": "CC-BY-NC-4.0",
                "commercial_use": False,
                "license_text_sha256": canonical_hashes["CC-BY-NC-4.0"],
                "backed_task_count": 0,
                "upstream_total_tasks": 0,
                "split_counts": {"train": 0, "test": 0},
                "environment_digest": "",
                "suite_digest": "",
                "sealed_at": None,
            },
        ],
    }
    manifest_file = tmp_path / "catalog.json"
    manifest_file.write_text(json.dumps(manifest), encoding="utf-8")

    archive_map = {
        "rl-catalog-fleurs_asr.tar.gz": fleurs_archive,
        "rl-catalog-tampered_bundle.tar.gz": tampered_archive,
        "rl-catalog-wordle.tar.gz": wordle_archive,
    }
    fetch_calls: list[str] = []

    def fake_fetch(url: str, *, sha256: str, size: int) -> bytes:
        fetch_calls.append(url)
        filename = url.rsplit("/", 1)[-1]
        return archive_map[filename]

    fake_storage = _FakeStorageClient()
    stored_rows: dict[str, dict[str, object]] = {}
    registered_suites: dict[str, SimpleNamespace] = {}
    locked_suites: list[str] = []

    def fake_resolve_suite(digest: str):
        return registered_suites.get(digest)

    def fake_register_release(env_dir: Path, suite_dir: Path, *, organization=None):
        env_doc = json.loads((env_dir / "release.json").read_text(encoding="utf-8"))
        suite_doc = json.loads((suite_dir / "suite.json").read_text(encoding="utf-8"))
        env_obj = SimpleNamespace(digest=env_doc["digest"])
        suite_obj = SimpleNamespace(pk="suite-pk-1", digest=suite_doc["digest"])
        registered_suites[suite_doc["digest"]] = suite_obj
        return env_obj, suite_obj

    def fake_lock_release(suite):
        locked_suites.append(suite.digest)

    def fake_registered(entry: dict[str, object]) -> bool:
        existing = stored_rows.get(str(entry["name"]))
        if existing is None:
            return False
        expected_suite = fake_resolve_suite(str(entry.get("suite_digest") or ""))
        return existing.get("suite_id") == getattr(expected_suite, "pk", None)

    def fake_upsert(validated: dict[str, object]) -> bool:
        suite_obj = fake_resolve_suite(str(validated.get("suite_digest") or ""))
        stored_rows[str(validated["name"])] = {
            **validated,
            "suite_id": getattr(suite_obj, "pk", None),
        }
        return suite_obj is not None

    with (
        patch.object(rl_catalog_seed, "ensure_bucket"),
        patch.object(
            rl_catalog_seed, "_resolve_system_suite", side_effect=fake_resolve_suite
        ),
        patch.object(rl_catalog_seed, "registered", side_effect=fake_registered),
        patch.object(rl_catalog_seed, "_upsert_entry", side_effect=fake_upsert),
        patch.object(rl_catalog_seed.transaction, "atomic"),
        patch(
            "simulate.services.harness_releases.register_release",
            side_effect=fake_register_release,
        ),
        patch(
            "simulate.services.harness_release_locks.lock_release",
            side_effect=fake_lock_release,
        ),
    ):
        # Run 1: stages fleurs_asr & wordle, isolates tampered_bundle, seeds BYO metadata
        first = rl_catalog_seed.seed_rl_catalog(
            manifest_path=manifest_file,
            download_bundles=True,
            fetch=fake_fetch,
            storage_client=fake_storage,
            bucket="test-bucket",
        )
        assert first.registered == ["fleurs_asr", "wordle", "nayana_ocr"]
        assert first.locked == ["fleurs_asr"]
        assert "tampered_bundle" in first.failed
        assert "SHA-256" in first.failed["tampered_bundle"]
        assert locked_suites == [fleurs_suite_digest]

        # Verify uploaded shards + markers
        assert (
            "test-bucket",
            "rl-catalog/fleurs_asr/shards/train_0.sqlite.gz",
        ) in fake_storage.objects
        assert (
            "test-bucket",
            "rl-catalog/fleurs_asr/shards/test_0.sqlite.gz",
        ) in fake_storage.objects
        marker_key = f"rl-catalog/fleurs_asr/.staged.{fleurs_suite_digest}.json"
        assert ("test-bucket", marker_key) in fake_storage.objects
        marker = json.loads(fake_storage.objects[("test-bucket", marker_key)][0])
        assert marker == {
            "name": "fleurs_asr",
            "suite_digest": fleurs_suite_digest,
            "environment_digest": fleurs_env_digest,
            "archive_sha256": hashlib.sha256(fleurs_archive).hexdigest(),
            "file_count": 2,
            "suite_source": "corpus",
            "corpus_registered": True,
            "missing_sources": [],
        }
        assert (
            "test-bucket",
            "rl-catalog/wordle/shards/tasks.json",
        ) in fake_storage.objects
        # BYO entry must never upload anything
        assert not any(
            key.startswith("rl-catalog/nayana_ocr/") for _, key in fake_storage.objects
        )

        # Run 2: already staged -> ZERO downloads & ZERO storage puts for fleurs_asr & wordle
        fetch_calls.clear()
        put_count_before = len(fake_storage.put_calls)
        second = rl_catalog_seed.seed_rl_catalog(
            manifest_path=manifest_file,
            only=["fleurs_asr", "wordle", "nayana_ocr"],
            download_bundles=True,
            fetch=fake_fetch,
            storage_client=fake_storage,
            bucket="test-bucket",
        )
        assert second.registered == []
        assert second.present == ["fleurs_asr", "wordle", "nayana_ocr"]
        assert second.failed == {}
        assert fetch_calls == []
        assert len(fake_storage.put_calls) == put_count_before

        # Unreachable host short-circuits remaining downloads after first failure,
        # while still upserting validated catalog metadata rows for offline deploys (P2-1).
        unreachable_calls: list[str] = []

        def offline_fetch(url: str, *, sha256: str, size: int) -> bytes:
            unreachable_calls.append(url)
            raise httpx.ConnectError("network unreachable")

        fresh_storage = _FakeStorageClient()
        stored_rows.clear()
        registered_suites.clear()
        offline = rl_catalog_seed.seed_rl_catalog(
            manifest_path=manifest_file,
            only=["fleurs_asr", "wordle", "nayana_ocr"],
            download_bundles=True,
            fetch=offline_fetch,
            storage_client=fresh_storage,
            bucket="test-bucket",
        )
        assert len(unreachable_calls) == 1
        assert "unreachable" in offline.failed["fleurs_asr"]
        assert offline.failed["wordle"].startswith("not tried:")
        assert offline.registered == ["fleurs_asr", "wordle", "nayana_ocr"]
        assert offline.locked == []
        assert set(stored_rows.keys()) == {"fleurs_asr", "wordle", "nayana_ocr"}

        # Unconfigured bucket fails cleanly with catalog_bucket_unconfigured, zero downloads,
        # and still upserts the validated catalog metadata row (P2-1).
        bucket_fetch_calls: list[str] = []

        def tracked_fetch(url: str, *, sha256: str, size: int) -> bytes:
            bucket_fetch_calls.append(url)
            return fake_fetch(url, sha256=sha256, size=size)

        stored_rows.clear()
        with (
            override_settings(RL_CORPUS_BUCKET=""),
            patch.dict("os.environ", {"RL_CORPUS_BUCKET": "", "S3_BUCKET": ""}),
        ):
            no_bucket = rl_catalog_seed.seed_rl_catalog(
                manifest_path=manifest_file,
                only=["fleurs_asr"],
                download_bundles=True,
                fetch=tracked_fetch,
                storage_client=_FakeStorageClient(),
                bucket=None,
            )
        assert no_bucket.failed == {"fleurs_asr": "catalog_bucket_unconfigured"}
        assert no_bucket.registered == ["fleurs_asr"]
        assert "fleurs_asr" in stored_rows
        assert bucket_fetch_calls == []


def test_seed_rl_catalog_management_command_download_bundles_flag() -> None:
    from simulate.management.commands.seed_rl_catalog import Command

    cmd = Command()
    parser = cmd.create_parser("manage.py", "seed_rl_catalog")
    default_opts = parser.parse_args([])
    assert default_opts.download_bundles is False
    enabled_opts = parser.parse_args(["--download-bundles"])
    assert enabled_opts.download_bundles is True

    with patch.object(
        rl_catalog_seed,
        "seed_rl_catalog",
        return_value=rl_catalog_seed.Seeded(present=["wordle"]),
    ) as seed_mock:
        cmd.handle(
            manifest=rl_catalog_seed.PINNED_MANIFEST_PATH,
            dry_run=False,
            only=None,
            prune_stale=False,
            download_bundles=True,
        )
    seed_mock.assert_called_once_with(
        manifest_path=rl_catalog_seed.PINNED_MANIFEST_PATH,
        dry_run=False,
        only=None,
        prune_stale=False,
        download_bundles=True,
    )


def test_read_grant_falls_back_to_s3_bucket_and_rl_catalog_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
        "sources": [],
    }
    archive = _build_tar_gz({"corpus.json": json.dumps(corpus_doc).encode("utf-8")})
    suite = SimpleNamespace(
        id="suite-1",
        name="fleurs_asr",
        organization_id=None,
        deleted=False,
        object_key="releases/suite.tar.gz",
        environment=SimpleNamespace(name="fleurs_asr", deleted=False),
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
    seen_calls: list[tuple[str, str, timedelta]] = []

    def _fake_presign(bucket: str, key: str, *, expires: timedelta) -> str:
        seen_calls.append((bucket, key, expires))
        return f"https://storage.example.com/{bucket}/{key}?sig=ok"

    monkeypatch.delenv("RL_CORPUS_BUCKET", raising=False)
    monkeypatch.delenv("RL_CORPUS_PREFIX", raising=False)
    monkeypatch.setenv("S3_BUCKET", "default-s3-bucket")

    with (
        override_settings(RL_CORPUS_BUCKET="", RL_CORPUS_PREFIX=""),
        patch("simulate.services.harness_releases._download", return_value=archive),
        patch(
            "tfc.utils.storage_client.get_presigned_object_url",
            side_effect=_fake_presign,
        ),
    ):
        bundle = rl_corpora.read_grant(playable, ttl_seconds=600)

    assert bundle is not None
    assert seen_calls == [
        (
            "default-s3-bucket",
            "rl-catalog/fleurs_asr/shards/s0.sqlite.gz",
            timedelta(seconds=600),
        )
    ]

    # When both RL_CORPUS_BUCKET and S3_BUCKET are empty -> 503 corpus_bucket_unconfigured
    monkeypatch.delenv("S3_BUCKET", raising=False)
    with (
        override_settings(RL_CORPUS_BUCKET=""),
        patch("simulate.services.harness_releases._download", return_value=archive),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        rl_corpora.read_grant(playable, ttl_seconds=600)
    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "corpus_bucket_unconfigured"


def test_unpack_catalog_bundle_accepts_upstream_license_like_sarvam_and_smoldataenvs(
    tmp_path: Path,
) -> None:
    """P1-1: sarvam_indic_ocr & smoldataenvs archives ship UPSTREAM_LICENSE at archive root."""
    sarvam_like = _build_tar_gz(
        {
            "ATTRIBUTION.md": b"Sarvam Indic OCR Bench (CC-BY-4.0)\n",
            "UPSTREAM_LICENSE": b"Creative Commons Attribution 4.0 International\n",
            "manifest.sha256": b"deadbeef  suite/corpus.json\n",
            "environment/release.json": b'{"name":"sarvam_indic_ocr"}',
            "suite/suite.json": b'{"source":"corpus"}',
            "suite/corpus.json": b'{"sources":[{"path":"sarvam_test.parquet","remote_url":null}]}',
            "shards/test_0.sqlite.gz": b"shard-bytes",
        }
    )
    smol_like = _build_tar_gz(
        {
            "ATTRIBUTION.md": b"SmolDataEnvs (Apache-2.0)\n",
            "UPSTREAM_LICENSE": b"Apache License 2.0\n",
            "manifest.sha256": b"deadbeef  suite/suite.json\n",
            "environment/release.json": b'{"name":"smoldataenvs"}',
            "suite/suite.json": b'{"source":"benchmark_bundle"}',
        }
    )
    for label, blob in (("sarvam", sarvam_like), ("smol", smol_like)):
        dest = tmp_path / label
        dest.mkdir()
        rl_catalog_seed.unpack_catalog_bundle(blob, dest)
        assert (dest / "UPSTREAM_LICENSE").is_file()
        assert (dest / "ATTRIBUTION.md").is_file()
        assert (dest / "manifest.sha256").is_file()


def test_read_grant_skips_presign_for_remote_url_sources_and_allows_egress_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-2: Hosted corpus read_grant omits https:// remote_url sources from bucket presigning
    so ALK falls back to source.remote_url, while permitting their hostname in egress_hosts."""
    corpus_doc = {
        "schema_version": rl_corpora.CORPUS_DOCUMENT_SCHEMA,
        "snapshot": "6c5e1f3ffdaf" + "0" * 52,
        "adapter": "fleurs_asr",
        "adapter_version": 1,
        "split_rule": "doc-v1",
        "groups": [{"key": "af_za.asr", "split": "train", "labels": {}, "count": 10}],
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
        "sources": [
            {
                "path": "af_za/train/0.parquet",
                "size": 2048,
                "etag": '"hf-etag-1"',
                "remote_url": "https://huggingface.co/api/datasets/google/fleurs/parquet/af_za/train/0.parquet",
            },
            {
                "path": "local/part0.parquet",
                "size": 512,
                "etag": '"local-etag"',
                "remote_url": None,
            },
            {
                "path": "non_https/part1.parquet",
                "size": 256,
                "etag": '"insecure-etag"',
                "remote_url": "http://insecure.example.com/part1.parquet",
            },
        ],
    }
    archive = _build_tar_gz({"corpus.json": json.dumps(corpus_doc).encode("utf-8")})
    suite = SimpleNamespace(
        id="suite-fleurs",
        name="fleurs_asr",
        organization_id=None,
        deleted=False,
        object_key="releases/fleurs.tar.gz",
        environment=SimpleNamespace(name="fleurs_asr", deleted=False),
        manifest={
            "source": "corpus",
            "corpus": {
                "snapshot": corpus_doc["snapshot"],
                "license": {
                    "spdx": "CC-BY-4.0",
                    "commercial_use": True,
                    "text_sha256": "a" * 64,
                },
            },
        },
    )
    playable = SimpleNamespace(suite_release=suite)
    presigned_keys: list[str] = []

    def _fake_presign(bucket: str, key: str, *, expires: timedelta) -> str:
        presigned_keys.append(key)
        return f"https://storage.example.com/{bucket}/{key}?sig=ok"

    monkeypatch.delenv("RL_CORPUS_PREFIX", raising=False)
    with (
        override_settings(RL_CORPUS_BUCKET="hosted-bucket", RL_CORPUS_PREFIX=""),
        patch("simulate.services.harness_releases._download", return_value=archive),
        patch(
            "tfc.utils.storage_client.get_presigned_object_url",
            side_effect=_fake_presign,
        ),
    ):
        bundle = rl_corpora.read_grant(playable, ttl_seconds=600)

    assert bundle is not None
    # Shards + non-remote / non-https sources are presigned; https:// remote_url is NOT presigned
    assert set(bundle["grant"]["urls"].keys()) == {
        "shards/s0.sqlite.gz",
        "local/part0.parquet",
        "non_https/part1.parquet",
    }
    assert "af_za/train/0.parquet" not in bundle["grant"]["urls"]
    assert presigned_keys == [
        "rl-catalog/fleurs_asr/shards/s0.sqlite.gz",
        "rl-catalog/fleurs_asr/local/part0.parquet",
        "rl-catalog/fleurs_asr/non_https/part1.parquet",
    ]
    assert bundle["egress_hosts"] == ["huggingface.co", "storage.example.com"]
    assert len(bundle["redact_values"]) == 3


def test_stage_bundle_corpus_source_gate_mirror_recovery_and_db_reset_reregister(
    tmp_path: Path,
) -> None:
    """P1-2 & P2-3: Corpus suites register/lock only when all non-remote sources exist in bucket
    (remote_url sources pass automatically), recover once mirrored, and re-register after DB reset."""
    canonical_hashes = json.loads(LICENSE_FIXTURE_PATH.read_text(encoding="utf-8"))

    fleurs_env_digest = "sha256:" + "1" * 64
    fleurs_suite_digest = "sha256:" + "2" * 64
    fleurs_archive = _build_tar_gz(
        {
            "environment/release.json": json.dumps(
                {"digest": fleurs_env_digest}
            ).encode(),
            "suite/suite.json": json.dumps(
                {"source": "corpus", "digest": fleurs_suite_digest}
            ).encode(),
            "suite/corpus.json": json.dumps(
                {
                    "schema_version": rl_corpora.CORPUS_DOCUMENT_SCHEMA,
                    "sources": [
                        {
                            "path": "af_za/train/0.parquet",
                            "size": 4096,
                            "etag": '"e1"',
                            "remote_url": "https://huggingface.co/api/datasets/google/fleurs/parquet/af_za/train/0.parquet",
                        }
                    ],
                    "shards": [],
                }
            ).encode(),
            "shards/train_0.sqlite.gz": b"fleurs-shard",
        }
    )

    sarvam_env_digest = "sha256:" + "3" * 64
    sarvam_suite_digest = "sha256:" + "4" * 64
    sarvam_archive = _build_tar_gz(
        {
            "environment/release.json": json.dumps(
                {"digest": sarvam_env_digest}
            ).encode(),
            "suite/suite.json": json.dumps(
                {"source": "corpus", "digest": sarvam_suite_digest}
            ).encode(),
            "suite/corpus.json": json.dumps(
                {
                    "schema_version": rl_corpora.CORPUS_DOCUMENT_SCHEMA,
                    "sources": [
                        {
                            "path": "sarvam_test.parquet",
                            "size": 8192,
                            "etag": '"e2"',
                            "remote_url": None,
                        }
                    ],
                    "shards": [],
                }
            ).encode(),
            "shards/test_0.sqlite.gz": b"sarvam-shard",
            "UPSTREAM_LICENSE": b"CC-BY-4.0\n",
        }
    )

    wordle_env_digest = "sha256:" + "5" * 64
    wordle_suite_digest = "sha256:" + "6" * 64
    wordle_archive = _build_tar_gz(
        {
            "environment/release.json": json.dumps(
                {"digest": wordle_env_digest}
            ).encode(),
            "suite/suite.json": json.dumps(
                {"source": "benchmark_bundle", "digest": wordle_suite_digest}
            ).encode(),
            "shards/tasks.json": b"{}",
        }
    )

    manifest = {
        "schema_version": "futureagi.catalog-manifest.v1",
        "download_url": "https://github.com/future-agi/agent-learning-kit/releases/download/rl-catalog-v1/",
        "bundles": [
            {
                "name": "fleurs_asr",
                "spdx": "CC-BY-4.0",
                "commercial_use": True,
                "license_text_sha256": canonical_hashes["CC-BY-4.0"],
                "backed_task_count": 100,
                "upstream_total_tasks": 100,
                "split_counts": {"train": 80, "test": 20},
                "environment_digest": fleurs_env_digest,
                "suite_digest": fleurs_suite_digest,
                "sealed_at": "2026-12-17T14:21:17Z",
                "archive": "rl-catalog-fleurs_asr.tar.gz",
                "archive_sha256": hashlib.sha256(fleurs_archive).hexdigest(),
                "archive_size": len(fleurs_archive),
            },
            {
                "name": "sarvam_indic_ocr",
                "spdx": "CC-BY-4.0",
                "commercial_use": True,
                "license_text_sha256": canonical_hashes["CC-BY-4.0"],
                "backed_task_count": 50,
                "upstream_total_tasks": 50,
                "split_counts": {"test": 50},
                "environment_digest": sarvam_env_digest,
                "suite_digest": sarvam_suite_digest,
                "sealed_at": "2026-12-17T14:21:17Z",
                "archive": "rl-catalog-sarvam_indic_ocr.tar.gz",
                "archive_sha256": hashlib.sha256(sarvam_archive).hexdigest(),
                "archive_size": len(sarvam_archive),
            },
            {
                "name": "wordle",
                "spdx": "Apache-2.0",
                "commercial_use": True,
                "license_text_sha256": canonical_hashes["Apache-2.0"],
                "backed_task_count": 50,
                "upstream_total_tasks": 50,
                "split_counts": {"train": 40, "test": 10},
                "environment_digest": wordle_env_digest,
                "suite_digest": wordle_suite_digest,
                "sealed_at": "2026-12-17T14:21:17Z",
                "archive": "rl-catalog-wordle.tar.gz",
                "archive_sha256": hashlib.sha256(wordle_archive).hexdigest(),
                "archive_size": len(wordle_archive),
            },
        ],
    }
    manifest_file = tmp_path / "catalog.json"
    manifest_file.write_text(json.dumps(manifest), encoding="utf-8")

    archives = {
        "rl-catalog-fleurs_asr.tar.gz": fleurs_archive,
        "rl-catalog-sarvam_indic_ocr.tar.gz": sarvam_archive,
        "rl-catalog-wordle.tar.gz": wordle_archive,
    }
    fetch_calls: list[str] = []

    def fake_fetch(url: str, *, sha256: str, size: int) -> bytes:
        fname = url.rsplit("/", 1)[-1]
        fetch_calls.append(fname)
        return archives[fname]

    storage = _FakeStorageClient()
    stored_rows: dict[str, dict[str, object]] = {}
    registered_suites: dict[str, SimpleNamespace] = {}
    locked_suites: list[str] = []

    def fake_resolve_suite(digest: str):
        return registered_suites.get(digest)

    def fake_register_release(env_dir: Path, suite_dir: Path, *, organization=None):
        env_doc = json.loads((env_dir / "release.json").read_text(encoding="utf-8"))
        suite_doc = json.loads((suite_dir / "suite.json").read_text(encoding="utf-8"))
        env_obj = SimpleNamespace(digest=env_doc["digest"])
        suite_obj = SimpleNamespace(
            pk=f"pk-{suite_doc['digest'][-4:]}", digest=suite_doc["digest"]
        )
        registered_suites[suite_doc["digest"]] = suite_obj
        return env_obj, suite_obj

    def fake_lock_release(suite):
        locked_suites.append(suite.digest)

    def fake_registered(entry: dict[str, object]) -> bool:
        existing = stored_rows.get(str(entry["name"]))
        if existing is None:
            return False
        expected_suite = fake_resolve_suite(str(entry.get("suite_digest") or ""))
        return existing.get("suite_id") == getattr(expected_suite, "pk", None)

    def fake_upsert(validated: dict[str, object]) -> bool:
        suite_obj = fake_resolve_suite(str(validated.get("suite_digest") or ""))
        stored_rows[str(validated["name"])] = {
            **validated,
            "suite_id": getattr(suite_obj, "pk", None),
        }
        return suite_obj is not None

    with (
        patch.object(rl_catalog_seed, "ensure_bucket"),
        patch.object(
            rl_catalog_seed, "_resolve_system_suite", side_effect=fake_resolve_suite
        ),
        patch.object(rl_catalog_seed, "registered", side_effect=fake_registered),
        patch.object(rl_catalog_seed, "_upsert_entry", side_effect=fake_upsert),
        patch.object(rl_catalog_seed.transaction, "atomic"),
        patch.object(rl_catalog_seed.logger, "warning") as warn_mock,
        patch(
            "simulate.services.harness_releases.register_release",
            side_effect=fake_register_release,
        ),
        patch(
            "simulate.services.harness_release_locks.lock_release",
            side_effect=fake_lock_release,
        ),
    ):
        # Run 1: fleurs_asr registers & locks (all remote_url); sarvam_indic_ocr skips lock (missing parquet)
        first = rl_catalog_seed.seed_rl_catalog(
            manifest_path=manifest_file,
            download_bundles=True,
            fetch=fake_fetch,
            storage_client=storage,
            bucket="test-bucket",
        )
        assert first.failed == {}
        assert first.registered == ["fleurs_asr", "sarvam_indic_ocr", "wordle"]
        assert first.locked == ["fleurs_asr"]
        assert locked_suites == [fleurs_suite_digest]
        assert (
            "test-bucket",
            "rl-catalog/sarvam_indic_ocr/shards/test_0.sqlite.gz",
        ) in storage.objects
        assert stored_rows["sarvam_indic_ocr"]["suite_id"] is None
        assert any(
            call.args and call.args[0] == "rl_catalog_corpus_sources_missing"
            for call in warn_mock.call_args_list
        )

        # Run 2 (still missing sarvam_test.parquet): ZERO downloads, ZERO puts
        fetch_calls.clear()
        puts_before = len(storage.put_calls)
        second = rl_catalog_seed.seed_rl_catalog(
            manifest_path=manifest_file,
            download_bundles=True,
            fetch=fake_fetch,
            storage_client=storage,
            bucket="test-bucket",
        )
        assert second.present == ["fleurs_asr", "sarvam_indic_ocr", "wordle"]
        assert fetch_calls == []
        assert len(storage.put_calls) == puts_before

        # Run 3 (DB reset with persisted bucket — P2-3): fleurs_asr re-registers & locks
        # with ZERO shard re-uploads, while non-corpus wordle is NOT re-downloaded
        stored_rows.clear()
        registered_suites.clear()
        locked_suites.clear()
        fetch_calls.clear()
        puts_before_reset = len(storage.put_calls)
        after_reset = rl_catalog_seed.seed_rl_catalog(
            manifest_path=manifest_file,
            download_bundles=True,
            fetch=fake_fetch,
            storage_client=storage,
            bucket="test-bucket",
        )
        assert after_reset.failed == {}
        assert after_reset.registered == ["fleurs_asr", "sarvam_indic_ocr", "wordle"]
        assert after_reset.locked == ["fleurs_asr"]
        assert locked_suites == [fleurs_suite_digest]
        assert fetch_calls == ["rl-catalog-fleurs_asr.tar.gz"]
        assert len(storage.put_calls) == puts_before_reset

        # Run 4 (mirror sarvam_test.parquet into bucket): sarvam_indic_ocr now registers & locks!
        storage.objects[
            ("test-bucket", "rl-catalog/sarvam_indic_ocr/sarvam_test.parquet")
        ] = (
            b"PAR1-body-PAR1",
            "application/octet-stream",
        )
        fetch_calls.clear()
        puts_before_mirror = list(storage.put_calls)
        after_mirror = rl_catalog_seed.seed_rl_catalog(
            manifest_path=manifest_file,
            download_bundles=True,
            fetch=fake_fetch,
            storage_client=storage,
            bucket="test-bucket",
        )
        assert after_mirror.failed == {}
        assert after_mirror.registered == ["sarvam_indic_ocr"]
        assert after_mirror.locked == ["sarvam_indic_ocr"]
        assert fetch_calls == ["rl-catalog-sarvam_indic_ocr.tar.gz"]
        new_puts = storage.put_calls[len(puts_before_mirror) :]
        # Only marker updated; shard was NOT re-uploaded
        assert new_puts == [
            (
                "test-bucket",
                f"rl-catalog/sarvam_indic_ocr/.staged.{sarvam_suite_digest}.json",
            )
        ]


def test_an_archive_with_a_release_that_is_not_whole_is_downloaded_once(
    tmp_path: Path,
) -> None:
    """The first archive of fleurs_asr holds a stub of its environment release. Each
    start of an install downloaded and stored its 95 MB again and said that the
    catalog was skipped."""
    canonical_hashes = json.loads(LICENSE_FIXTURE_PATH.read_text(encoding="utf-8"))
    env_digest, suite_digest = "sha256:" + "1" * 64, "sha256:" + "2" * 64

    def archive_with(environment: dict[str, object]) -> bytes:
        return _build_tar_gz(
            {
                "environment/release.json": json.dumps(environment).encode(),
                "suite/suite.json": json.dumps(
                    {"source": "corpus", "digest": suite_digest}
                ).encode(),
                "suite/corpus.json": json.dumps(
                    {
                        "schema_version": rl_corpora.CORPUS_DOCUMENT_SCHEMA,
                        "sources": [],
                        "shards": [],
                    }
                ).encode(),
                "shards/test_0.sqlite.gz": b"shard",
            }
        )

    stub = archive_with({"digest": env_digest, "name": "fleurs_asr"})
    whole = archive_with({"digest": env_digest, "name": "fleurs_asr", "files": []})
    storage = _FakeStorageClient()
    fetched: list[str] = []
    suites: dict[str, SimpleNamespace] = {}

    def seed(archive: bytes) -> rl_catalog_seed.Seeded:
        manifest_file = tmp_path / "catalog.json"
        manifest_file.write_text(
            json.dumps(
                {
                    "schema_version": "futureagi.catalog-manifest.v1",
                    "download_url": "https://github.com/future-agi/agent-learning-kit/releases/download/rl-catalog-v1/",
                    "bundles": [
                        {
                            "name": "fleurs_asr",
                            "spdx": "CC-BY-4.0",
                            "commercial_use": True,
                            "license_text_sha256": canonical_hashes["CC-BY-4.0"],
                            "backed_task_count": 100,
                            "upstream_total_tasks": 100,
                            "split_counts": {"test": 100},
                            "environment_digest": env_digest,
                            "suite_digest": suite_digest,
                            "sealed_at": "2026-12-17T14:21:17Z",
                            "archive": "rl-catalog-fleurs_asr.tar.gz",
                            "archive_sha256": hashlib.sha256(archive).hexdigest(),
                            "archive_size": len(archive),
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        def fetch(url: str, *, sha256: str, size: int) -> bytes:
            fetched.append(url.rsplit("/", 1)[-1])
            return archive

        return rl_catalog_seed.seed_rl_catalog(
            manifest_path=manifest_file,
            download_bundles=True,
            fetch=fetch,
            storage_client=storage,
            bucket="test-bucket",
        )

    def register(env_dir: Path, suite_dir: Path, *, organization=None):
        document = json.loads((env_dir / "release.json").read_text(encoding="utf-8"))
        if "files" not in document:
            raise HostedHarnessError(
                "release_invalid",
                "release.json: the digest does not match its contents",
                status_code=400,
            )
        suites[suite_digest] = SimpleNamespace(pk="pk", digest=suite_digest)
        return SimpleNamespace(digest=env_digest), suites[suite_digest]

    with (
        patch.object(rl_catalog_seed, "ensure_bucket"),
        patch.object(rl_catalog_seed, "_resolve_system_suite", side_effect=suites.get),
        patch.object(rl_catalog_seed, "registered", return_value=False),
        patch.object(
            rl_catalog_seed, "_upsert_entry", side_effect=lambda _: bool(suites)
        ),
        patch.object(rl_catalog_seed.transaction, "atomic"),
        patch.object(rl_catalog_seed.logger, "warning") as warning,
        patch(
            "simulate.services.harness_releases.register_release", side_effect=register
        ),
        patch("simulate.services.harness_release_locks.lock_release") as lock,
    ):
        first = seed(stub)
        assert (first.failed, first.registered, first.locked) == (
            {},
            ["fleurs_asr"],
            [],
        )
        assert [call.args[0] for call in warning.call_args_list] == [
            "rl_catalog_corpus_release_invalid"
        ]
        assert "does not match" in warning.call_args.kwargs["error"]
        assert len(fetched) == 1

        # Every later start: nothing to download, to store or to say.
        puts = len(storage.put_calls)
        warning.reset_mock()
        assert seed(stub).failed == {}
        assert (len(fetched), len(storage.put_calls)) == (1, puts)
        warning.assert_not_called()
        lock.assert_not_called()

        # A release of the product that names another archive is tried.
        repaired = seed(whole)
        assert (repaired.failed, repaired.locked) == ({}, ["fleurs_asr"])
        assert len(fetched) == 2
        # Only the marker: the shards are those of the same suite.
        assert len(storage.put_calls) == puts + 1
        lock.assert_called_once()
        assert seed(whole).failed == {}
        assert len(fetched) == 2


def test_storage_oserror_does_not_short_circuit_subsequent_downloads(
    tmp_path: Path,
) -> None:
    """P2-2: OSError from storage_client must NOT set unreachable and abort later downloads."""
    canonical_hashes = json.loads(LICENSE_FIXTURE_PATH.read_text(encoding="utf-8"))
    env1, suite1 = "sha256:" + "1" * 64, "sha256:" + "2" * 64
    env2, suite2 = "sha256:" + "3" * 64, "sha256:" + "4" * 64
    arch1 = _build_tar_gz(
        {
            "environment/release.json": json.dumps({"digest": env1}).encode(),
            "suite/suite.json": json.dumps(
                {"source": "benchmark_bundle", "digest": suite1}
            ).encode(),
            "shards/a.json": b"{}",
        }
    )
    arch2 = _build_tar_gz(
        {
            "environment/release.json": json.dumps({"digest": env2}).encode(),
            "suite/suite.json": json.dumps(
                {"source": "benchmark_bundle", "digest": suite2}
            ).encode(),
            "shards/b.json": b"{}",
        }
    )
    manifest = {
        "schema_version": "futureagi.catalog-manifest.v1",
        "download_url": "https://github.com/future-agi/agent-learning-kit/releases/download/rl-catalog-v1/",
        "bundles": [
            {
                "name": "wordle",
                "spdx": "Apache-2.0",
                "commercial_use": True,
                "license_text_sha256": canonical_hashes["Apache-2.0"],
                "backed_task_count": 10,
                "upstream_total_tasks": 10,
                "split_counts": {"train": 10},
                "environment_digest": env1,
                "suite_digest": suite1,
                "sealed_at": "2026-12-17T14:21:17Z",
                "archive": "rl-catalog-wordle.tar.gz",
                "archive_sha256": hashlib.sha256(arch1).hexdigest(),
                "archive_size": len(arch1),
            },
            {
                "name": "watercolour",
                "spdx": "Apache-2.0",
                "commercial_use": True,
                "license_text_sha256": canonical_hashes["Apache-2.0"],
                "backed_task_count": 10,
                "upstream_total_tasks": 10,
                "split_counts": {"train": 10},
                "environment_digest": env2,
                "suite_digest": suite2,
                "sealed_at": "2026-12-17T14:21:17Z",
                "archive": "rl-catalog-watercolour.tar.gz",
                "archive_sha256": hashlib.sha256(arch2).hexdigest(),
                "archive_size": len(arch2),
            },
        ],
    }
    manifest_file = tmp_path / "catalog.json"
    manifest_file.write_text(json.dumps(manifest), encoding="utf-8")

    class _FlakyStorage(_FakeStorageClient):
        def put_object(
            self,
            bucket,
            key,
            stream,
            length,
            *,
            content_type="application/octet-stream",
        ):
            if key.startswith("rl-catalog/wordle/"):
                raise OSError("MinIO connection reset")
            super().put_object(bucket, key, stream, length, content_type=content_type)

    fetch_calls: list[str] = []
    archives = {
        "rl-catalog-wordle.tar.gz": arch1,
        "rl-catalog-watercolour.tar.gz": arch2,
    }

    def fake_fetch(url: str, *, sha256: str, size: int) -> bytes:
        fname = url.rsplit("/", 1)[-1]
        fetch_calls.append(fname)
        return archives[fname]

    stored_rows: dict[str, dict[str, object]] = {}

    with (
        patch.object(rl_catalog_seed, "ensure_bucket"),
        patch.object(rl_catalog_seed, "_resolve_system_suite", return_value=None),
        patch.object(rl_catalog_seed, "registered", return_value=False),
        patch.object(
            rl_catalog_seed,
            "_upsert_entry",
            side_effect=lambda v: (stored_rows.__setitem__(v["name"], dict(v)), False)[
                1
            ],
        ),
    ):
        result = rl_catalog_seed.seed_rl_catalog(
            manifest_path=manifest_file,
            download_bundles=True,
            fetch=fake_fetch,
            storage_client=_FlakyStorage(),
            bucket="test-bucket",
        )

    # Both bundles were fetched — storage OSError on wordle did NOT short-circuit watercolour!
    assert fetch_calls == ["rl-catalog-wordle.tar.gz", "rl-catalog-watercolour.tar.gz"]
    assert result.failed == {"wordle": "MinIO connection reset"}
    assert "unreachable" not in result.failed["wordle"]
    assert result.registered == ["watercolour"]
    assert "watercolour" in stored_rows
