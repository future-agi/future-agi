"""Unit tests for RL catalog manifest, idempotent seeding, legal gate, 0189 linearity, and P2-Q coming_soon."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from simulate.models.harness_benchmark import BenchmarkAccessStatus
from simulate.serializers.harness_benchmark import (
    HarnessBenchmarkCatalogEntrySerializer,
)
from simulate.services import public_benchmarks, rl_catalog_seed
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


def test_coming_soon_access_status_not_coerced_to_available_and_preserves_note() -> None:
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


def test_pinned_manifest_has_15_hosted_4_byo_canonical_hashes_and_no_12m_claim() -> None:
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
            assert validated["license_text_sha256"] == canonical_hashes[validated["spdx"]]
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
    with pytest.raises(rl_catalog_seed.CatalogSeedError, match="HOSTABLE_CORPUS_LICENSES"):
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
            {**base, "environment_digest": "", "suite_digest": "", "sealed_at": "2026-12-16T20:00:00Z"},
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
    with pytest.raises(rl_catalog_seed.CatalogSeedError, match="offline synthetic fixtures"):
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


# --- Migration 0189 linear single-leaf check ------------------------------------------------


def test_migration_0198_is_create_model_only_and_single_simulate_leaf() -> None:
    """Verify simulate/migrations has a single leaf at 0198_rlcatalogentry."""
    migration_files = sorted(
        p for p in MIGRATIONS_DIR.glob("*.py") if p.name != "__init__.py"
    )
    all_names = {p.stem for p in migration_files}
    depended_on: set[str] = set()
    deps_of_0198: list[tuple[str, str]] = []
    ops_of_0198: list[str] = []

    for path in migration_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == "Migration":
                for stmt in node.body:
                    if isinstance(stmt, ast.Assign):
                        for target in stmt.targets:
                            if isinstance(target, ast.Name) and target.id == "dependencies":
                                if isinstance(stmt.value, (ast.List, ast.Tuple)):
                                    for elt in stmt.value.elts:
                                        if (
                                            isinstance(elt, ast.Tuple)
                                            and len(elt.elts) == 2
                                            and all(isinstance(c, ast.Constant) for c in elt.elts)
                                        ):
                                            app_label = str(elt.elts[0].value)
                                            mig_name = str(elt.elts[1].value)
                                            if app_label == "simulate":
                                                depended_on.add(mig_name)
                                            if path.stem == "0198_rlcatalogentry":
                                                deps_of_0198.append((app_label, mig_name))
                            if (
                                path.stem == "0198_rlcatalogentry"
                                and isinstance(target, ast.Name)
                                and target.id == "operations"
                                and isinstance(stmt.value, (ast.List, ast.Tuple))
                            ):
                                for op in stmt.value.elts:
                                    if isinstance(op, ast.Call) and isinstance(
                                        op.func, ast.Attribute
                                    ):
                                        ops_of_0198.append(op.func.attr)

    leaves = all_names - depended_on
    assert leaves == {"0198_rlcatalogentry"}, f"Expected single leaf 0198, got {leaves}"
    assert deps_of_0198 == [("simulate", "0197_harnesscorpussource")]
    assert ops_of_0198 == ["CreateModel"]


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
        patch.object(
            rl_catalog_seed, "_resolve_system_suite", return_value=fake_suite
        ),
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
