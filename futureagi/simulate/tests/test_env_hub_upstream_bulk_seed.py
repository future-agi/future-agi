"""Tests for 5-ecosystem discovery sources, SSRF enforcement, and resumable bulk S3 seeding."""

from __future__ import annotations

import http.client
import io
import json
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from email.message import Message
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.db import connections
from django.test import override_settings

from simulate.management.commands.import_upstream_env import (
    Command,
    parse_upstream_ref,
)
from simulate.models.env_hub import EnvHubEntry, EnvHubPackaging
from simulate.models.env_hub_upstream import (
    EnvHubUpstreamPin,
    UpstreamEcosystem,
    UpstreamPinState,
    UpstreamStorageTier,
)
from simulate.services.env_hub.importers.bulk_seed import (
    _seal_one_pin,
    bulk_seed_catalog,
    checkpoint_key_for_pin,
)
from simulate.services.env_hub.importers.contracts import (
    PIN_SCHEMA_PATH,
    Ecosystem,
    HeadResult,
    HeadStatus,
    SourceKind,
    UpstreamErrorCode,
    UpstreamIndexError,
    UpstreamProbe,
    UpstreamRef,
)
from simulate.services.env_hub.importers.materialize import canonical_cli_ref
from simulate.services.env_hub.importers.sources import (
    ALLOWED_METADATA_HOSTS,
    FEATURED_UPSTREAM_REPOS,
    FeaturedSeed,
    GitHubDirectorySource,
    GitHubDirectorySpec,
    HarborRegistrySource,
    HfOrgDiscoverySource,
    HfOrgQuery,
    HfUpstreamSource,
    _fetch_json_metadata,
    _fetch_json_page,
    _validate_metadata_url,
    get_bulk_discovery_sources,
    get_default_sources,
)
from simulate.services.env_hub.importers.tiers import classify_tier

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
SHA_D = "d" * 40
SHA_E = "e" * 40
SHA_F = "f" * 40


@dataclass
class _StubSource:
    probes: list[UpstreamProbe]

    def discover(self) -> Iterator[UpstreamProbe]:
        return iter(self.probes)

    def head(self, ref: UpstreamRef) -> HeadResult:
        return HeadResult(status=HeadStatus.HEALTHY, current_revision=ref.revision)


@dataclass
class _FakeSealingMaterializer:
    """In-memory materializer that seals Tier 1 pins without hitting E2B or network."""

    fail_repos: set[str] = field(default_factory=set)
    sealed_calls: list[str] = field(default_factory=list)

    def execute_materialization(self, pin: EnvHubUpstreamPin) -> None:
        self.sealed_calls.append(checkpoint_key_for_pin(pin))
        if pin.repo in self.fail_repos:
            raise UpstreamIndexError(
                UpstreamErrorCode.FETCH_DENIED,
                f"Simulated materialization failure for {pin.repo}",
                status_code=502,
            )
        pin.state = UpstreamPinState.SEALED
        pin.save(update_fields=["state", "updated_at"])


def test_five_ecosystems_present_across_contracts_model_schema_and_featured_seeds() -> None:
    expected = {"harbor", "mimo", "nemo_gym", "verifiers", "skyrl_verl"}
    assert {e.value for e in Ecosystem} == expected
    assert set(UpstreamEcosystem.values) == expected

    schema = json.loads(PIN_SCHEMA_PATH.read_text(encoding="utf-8"))
    assert set(schema["properties"]["ecosystem"]["enum"]) == expected

    featured_ecosystems = {seed.ecosystem for seed in FEATURED_UPSTREAM_REPOS}
    assert featured_ecosystems == set(Ecosystem)
    assert any(
        seed.ecosystem is Ecosystem.NEMO_GYM
        and seed.repo == "NVIDIA-NeMo/Gym"
        and seed.subpath == "resources_servers/code_gen"
        for seed in FEATURED_UPSTREAM_REPOS
    )

    space_ref = parse_upstream_ref(
        f"hf://spaces/harborframework/demo-space@{SHA_A}",
        ecosystem="harbor",
    )
    assert space_ref.ecosystem is Ecosystem.HARBOR
    assert space_ref.source_kind is SourceKind.HF_SPACE
    assert canonical_cli_ref(space_ref) == f"hf://spaces/harborframework/demo-space@{SHA_A}"


def test_ssrf_allowlist_and_raw_github_token_isolation() -> None:
    assert ALLOWED_METADATA_HOSTS == frozenset(
        {"huggingface.co", "api.github.com", "raw.githubusercontent.com"}
    )

    with pytest.raises(UpstreamIndexError) as http_exc:
        _validate_metadata_url("http://huggingface.co/api/datasets")
    assert http_exc.value.code is UpstreamErrorCode.FETCH_DENIED

    with pytest.raises(UpstreamIndexError) as host_exc:
        _validate_metadata_url("https://evil.example.com/registry.json")
    assert host_exc.value.code is UpstreamErrorCode.FETCH_DENIED

    with patch(
        "simulate.services.env_hub.importers.sources.socket.getaddrinfo",
        return_value=[(2, 1, 6, "", ("169.254.169.254", 443))],
    ):
        with pytest.raises(UpstreamIndexError) as ip_exc:
            _validate_metadata_url("https://raw.githubusercontent.com/org/repo/main/registry.json")
        assert ip_exc.value.code is UpstreamErrorCode.FETCH_DENIED

    # Ensure tokens are NEVER attached to raw.githubusercontent.com requests.
    seen_headers: list[dict[str, Any]] = []

    class _FakeResp:
        status = 200
        headers: Any = Message()

        def read(self, _n: int = -1) -> bytes:
            return b"[]"

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    def _fake_open(req: object, timeout: float = 15.0) -> _FakeResp:
        seen_headers.append(dict(getattr(req, "headers", {})))
        return _FakeResp()

    with (
        patch.dict("os.environ", {"HF_TOKEN": "hf_secret", "GITHUB_TOKEN": "gh_secret"}),
        patch(
            "simulate.services.env_hub.importers.sources.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("185.199.108.133", 443))],
        ),
        patch(
            "simulate.services.env_hub.importers.sources.urllib.request.OpenerDirector.open",
            side_effect=_fake_open,
        ),
    ):
        status, data = _fetch_json_metadata(
            "https://raw.githubusercontent.com/laude-institute/harbor/main/registry.json"
        )
    assert status == 200
    assert data == []
    assert "Authorization" not in seen_headers[0]


def test_harbor_registry_source_parses_registry_json_and_pins_commit() -> None:
    registry_payload = [
        {
            "name": "terminal-bench",
            "version": "2.0",
            "description": "Official terminal engineering tasks.",
            "tasks": [
                {
                    "name": "task-1",
                    "git_url": "https://github.com/laude-institute/terminal-bench-2.git",
                    "git_commit_id": SHA_A,
                    "path": "tasks/task-1",
                },
                {
                    "name": "task-2",
                    "git_url": "https://github.com/laude-institute/terminal-bench-2.git",
                    "git_commit_id": SHA_A,
                    "path": "tasks/task-2",
                },
            ],
        },
        {
            "name": "nc-benchmark",
            "version": "1.0",
            "license": "CC-BY-NC-4.0",
            "hf_dataset": "FineEnvs/nc-harbor-bench",
            "revision": SHA_B,
        },
    ]

    def _fake_fetch(
        url: str, *, timeout: float = 15.0, max_bytes: int = 2 * 1024 * 1024
    ) -> tuple[int, Any]:
        if url == "https://api.github.com/repos/laude-institute/harbor":
            return 200, {"default_branch": "main", "private": False, "license": {"spdx_id": "Apache-2.0"}}
        if url == "https://api.github.com/repos/laude-institute/harbor/branches/main":
            return 200, {"commit": {"sha": SHA_C}}
        if url == f"https://raw.githubusercontent.com/laude-institute/harbor/{SHA_C}/registry.json":
            assert max_bytes >= 25 * 1024 * 1024
            return 200, registry_payload
        if url == "https://api.github.com/repos/laude-institute/terminal-bench-2":
            return 200, {"private": False, "license": {"spdx_id": "Apache-2.0"}}
        if url.startswith("https://huggingface.co/api/datasets/FineEnvs/nc-harbor-bench"):
            assert "expand[]=sha" in url and "expand[]=cardData" in url
            return 200, {
                "sha": SHA_B,
                "cardData": {"license": "CC-BY-NC-4.0"},
                "gated": False,
                "private": False,
            }
        return 404, None

    with patch(
        "simulate.services.env_hub.importers.sources._fetch_json_metadata",
        side_effect=_fake_fetch,
    ):
        # Default pin_via_github_api is True (immutable commit SHA pinning).
        source = HarborRegistrySource(featured_limit=10)
        assert source._pin_via_github_api is True
        probes = list(source.discover())

    assert len(probes) == 2
    tb = probes[0]
    assert tb.ref.ecosystem is Ecosystem.HARBOR
    assert tb.ref.source_kind is SourceKind.GITHUB
    assert tb.ref.repo == "laude-institute/terminal-bench-2"
    assert tb.ref.revision == SHA_A
    assert tb.ref.subpath == "tasks"
    assert tb.card_license == "Apache-2.0"
    assert tb.featured is True
    assert dict(tb.split_counts) == {"test": 2}

    nc = probes[1]
    assert nc.ref.source_kind is SourceKind.HF_DATASET
    assert nc.ref.repo == "FineEnvs/nc-harbor-bench"
    assert nc.card_license == "CC-BY-NC-4.0"
    assert nc.featured is False


def test_hf_org_discovery_source_pagination_and_tier_classification() -> None:
    page2_url = "https://huggingface.co/api/datasets?author=FineEnvs&cursor=page2"

    def _fake_page(
        url: str, *, timeout: float = 15.0, max_bytes: int = 2 * 1024 * 1024
    ) -> tuple[int, Any, str | None]:
        if "cursor=page2" in url:
            return (
                200,
                [
                    {
                        "id": "FineEnvs/longtail-mit",
                        "sha": SHA_B,
                        "cardData": {"license": "mit"},
                        "downloads": 12,
                        "likes": 1,
                        "gated": False,
                        "private": False,
                        "tags": ["coding"],
                    },
                    {
                        "id": "FineEnvs/nc-dataset",
                        "sha": SHA_C,
                        "cardData": {"license": "cc-by-nc-4.0"},
                        "downloads": 5000,
                        "likes": 90,
                        "gated": False,
                        "private": False,
                    },
                    {
                        "id": "FineEnvs/gated-apache",
                        "sha": SHA_D,
                        "cardData": {"license": "apache-2.0"},
                        "downloads": 9000,
                        "likes": 120,
                        "gated": True,
                        "private": False,
                    },
                ],
                None,
            )
        if "/api/spaces" in url:
            return (
                200,
                [
                    {
                        "id": "PrimeIntellect/demo-verifiers-space",
                        "sha": SHA_E,
                        "cardData": {"license": "bsd-3-clause"},
                        "likes": 42,
                        "gated": False,
                        "private": False,
                    }
                ],
                None,
            )
        return (
            200,
            [
                {
                    "id": "FineEnvs/popular-apache",
                    "sha": SHA_A,
                    "cardData": {"license": "apache-2.0"},
                    "downloads": 2500,
                    "likes": 30,
                    "gated": False,
                    "private": False,
                }
            ],
            page2_url,
        )

    queries = (
        HfOrgQuery(ecosystem=Ecosystem.HARBOR, author="FineEnvs", official=True),
        HfOrgQuery(
            ecosystem=Ecosystem.VERIFIERS,
            source_kind=SourceKind.HF_SPACE,
            author="PrimeIntellect",
            official=True,
        ),
    )

    with patch(
        "simulate.services.env_hub.importers.sources._fetch_json_page",
        side_effect=_fake_page,
    ):
        probes = list(HfOrgDiscoverySource(queries=queries).discover())

    by_repo = {p.ref.repo: p for p in probes}
    assert set(by_repo.keys()) == {
        "FineEnvs/popular-apache",
        "FineEnvs/longtail-mit",
        "FineEnvs/nc-dataset",
        "FineEnvs/gated-apache",
        "PrimeIntellect/demo-verifiers-space",
    }
    assert by_repo["FineEnvs/popular-apache"].featured is True  # Tier 1 candidate
    assert by_repo["FineEnvs/longtail-mit"].featured is False  # Tier 2 candidate
    assert by_repo["FineEnvs/nc-dataset"].featured is False  # Tier 3 BYO
    assert by_repo["FineEnvs/gated-apache"].featured is False  # Refused (gated)
    assert by_repo["PrimeIntellect/demo-verifiers-space"].ref.source_kind is SourceKind.HF_SPACE
    assert by_repo["PrimeIntellect/demo-verifiers-space"].featured is True


def test_github_directory_source_discovers_pinned_subdirectories() -> None:
    def _fake_fetch(
        url: str, *, timeout: float = 15.0, max_bytes: int = 2 * 1024 * 1024
    ) -> tuple[int, Any]:
        if url == "https://api.github.com/repos/PrimeIntellect-ai/prime-environments":
            return (
                200,
                {
                    "default_branch": "main",
                    "private": False,
                    "license": {"spdx_id": "MIT"},
                },
            )
        if url == "https://api.github.com/repos/PrimeIntellect-ai/prime-environments/branches/main":
            return 200, {"commit": {"sha": SHA_F}}
        if (
            url
            == f"https://api.github.com/repos/PrimeIntellect-ai/prime-environments/contents/environments?ref={SHA_F}"
        ):
            return (
                200,
                [
                    {"name": "math_env", "path": "environments/math_env", "type": "dir"},
                    {"name": "sql_env", "path": "environments/sql_env", "type": "dir"},
                    {"name": "__pycache__", "path": "environments/__pycache__", "type": "dir"},
                    {"name": "tests", "path": "environments/tests", "type": "dir"},
                    {"name": "README.md", "path": "environments/README.md", "type": "file"},
                ],
            )
        return 404, None

    spec = GitHubDirectorySpec(
        ecosystem=Ecosystem.VERIFIERS,
        repo="PrimeIntellect-ai/prime-environments",
        root_dir="environments",
        domain="coding",
        featured=True,
    )
    with patch(
        "simulate.services.env_hub.importers.sources._fetch_json_metadata",
        side_effect=_fake_fetch,
    ):
        probes = list(GitHubDirectorySource(specs=(spec,)).discover())

    assert len(probes) == 2
    assert [p.ref.subpath for p in probes] == [
        "environments/math_env",
        "environments/sql_env",
    ]
    for probe in probes:
        assert probe.ref.ecosystem is Ecosystem.VERIFIERS
        assert probe.ref.source_kind is SourceKind.GITHUB
        assert probe.ref.revision == SHA_F
        assert probe.card_license == "MIT"
        assert probe.featured is True


def test_default_sources_backward_compat_and_bulk_source_filters() -> None:
    defaults = get_default_sources()
    assert len(defaults) == 1
    assert isinstance(defaults[0], HfUpstreamSource)

    all_sources = get_bulk_discovery_sources()
    harbor_sources = [s for s in all_sources if isinstance(s, HarborRegistrySource)]
    assert harbor_sources
    assert harbor_sources[0]._pin_via_github_api is True
    assert any(isinstance(s, HfOrgDiscoverySource) for s in all_sources)
    assert any(isinstance(s, GitHubDirectorySource) for s in all_sources)

    verifiers_no_gh = get_bulk_discovery_sources(
        ecosystems=["verifiers"],
        include_github=False,
        include_harbor_registry=False,
        include_spaces=False,
    )
    assert not any(isinstance(s, GitHubDirectorySource) for s in verifiers_no_gh)
    assert not any(isinstance(s, HarborRegistrySource) for s in verifiers_no_gh)
    assert any(isinstance(s, HfOrgDiscoverySource) for s in verifiers_no_gh)


def _five_ecosystem_probes() -> list[UpstreamProbe]:
    return [
        # Tier 1 featured across ecosystems (including duplicate to verify dedup)
        UpstreamProbe(
            ref=UpstreamRef(Ecosystem.HARBOR, SourceKind.HF_DATASET, "FineEnvs/harbor-t1", SHA_A),
            card_license="Apache-2.0",
            featured=True,
            title="Harbor T1",
        ),
        UpstreamProbe(
            ref=UpstreamRef(Ecosystem.HARBOR, SourceKind.HF_DATASET, "FineEnvs/harbor-t1", SHA_A),
            card_license="Apache-2.0",
            featured=False,  # Duplicate should be deduplicated while keeping featured=True
        ),
        UpstreamProbe(
            ref=UpstreamRef(Ecosystem.MIMO, SourceKind.HF_DATASET, "XiaomiMiMo/mimo-t1", SHA_B),
            card_license="MIT",
            featured=True,
        ),
        UpstreamProbe(
            ref=UpstreamRef(
                Ecosystem.NEMO_GYM,
                SourceKind.GITHUB,
                "NVIDIA-NeMo/Gym",
                SHA_C,
                subpath="resources_servers/code_gen",
            ),
            card_license="Apache-2.0",
            featured=True,
        ),
        UpstreamProbe(
            ref=UpstreamRef(
                Ecosystem.VERIFIERS,
                SourceKind.GITHUB,
                "PrimeIntellect-ai/verifiers",
                SHA_D,
                subpath="environments/wordle",
            ),
            card_license="MIT",
            featured=False,  # Tier 2 long-tail
        ),
        UpstreamProbe(
            ref=UpstreamRef(Ecosystem.SKYRL_VERL, SourceKind.HF_DATASET, "NovaSky-AI/skyrl-nc", SHA_E),
            card_license="CC-BY-NC-4.0",
            featured=True,  # Downgraded to Tier 3 BYO (zero bytes!)
        ),
        UpstreamProbe(
            ref=UpstreamRef(
                Ecosystem.VERIFIERS,
                SourceKind.GITHUB,
                "PrimeIntellect-ai/prime-environments",
                SHA_F,
                subpath="environments/sql_env",
            ),
            card_license="BSD-3-Clause",
            featured=True,
        ),
        # Refused (GPL / gated)
        UpstreamProbe(
            ref=UpstreamRef(Ecosystem.MIMO, SourceKind.HF_DATASET, "XiaomiMiMo/gpl-env", SHA_A),
            card_license="GPL-3.0",
            featured=True,
        ),
        UpstreamProbe(
            ref=UpstreamRef(Ecosystem.HARBOR, SourceKind.HF_DATASET, "FineEnvs/gated-env", SHA_B),
            card_license="Apache-2.0",
            gated=True,
            featured=True,
        ),
    ]


@pytest.mark.django_db
@override_settings(ENV_HUB_UPSTREAM_IMPORT=True)
def test_bulk_seed_dry_run_and_resumable_tier1_s3_sealing(tmp_path: Path) -> None:
    source = _StubSource(probes=_five_ecosystem_probes())
    dry_manifest = tmp_path / "dry-manifest.json"

    # 1. Dry-run classifies all 5 ecosystems without mutating DB.
    dry = bulk_seed_catalog(
        sources=[source],
        dry_run=True,
        seal_to_s3=True,
        manifest_out=dry_manifest,
    )
    assert dry.dry_run is True
    assert dry.discovered == 8
    assert dry.deduplicated == 1
    assert dry.tier1_featured == 4
    assert dry.tier2_long_tail == 1
    assert dry.tier3_byo == 1
    assert dry.refused == 2
    assert dry.sealed == 0
    assert EnvHubUpstreamPin.objects.count() == 0
    assert EnvHubEntry.objects.count() == 0
    assert dry_manifest.exists()
    manifest_json = json.loads(dry_manifest.read_text(encoding="utf-8"))
    assert manifest_json["tier1_featured"] == 4
    assert manifest_json["tier3_byo"] == 1
    assert set(manifest_json["by_ecosystem"].keys()) == {
        "harbor",
        "mimo",
        "nemo_gym",
        "verifiers",
        "skyrl_verl",
    }

    # 2. First live run with simulated failure on one Tier 1 repo + JSONL checkpoint.
    ckpt_path = tmp_path / "seed.checkpoint.jsonl"
    live_manifest = tmp_path / "live-manifest.json"
    mat_run1 = _FakeSealingMaterializer(fail_repos={"XiaomiMiMo/mimo-t1"})

    run1 = bulk_seed_catalog(
        sources=[source],
        dry_run=False,
        seal_to_s3=True,
        concurrency=1,
        checkpoint_path=ckpt_path,
        manifest_out=live_manifest,
        materializer=mat_run1,
    )
    assert run1.discovered == 8
    assert run1.deduplicated == 1
    assert run1.indexed == 6
    assert run1.tier1_featured == 4
    assert run1.tier2_long_tail == 1
    assert run1.tier3_byo == 1
    assert run1.refused == 2
    assert run1.sealed == 3
    assert run1.failed == 1
    assert run1.skipped_checkpoint == 0
    assert len(mat_run1.sealed_calls) == 4  # Only the 4 Tier 1 pins attempted!

    # Verify Tier 3 BYO has ZERO server bytes and was NEVER sealed.
    byo_pin = EnvHubUpstreamPin.objects.get(repo="NovaSky-AI/skyrl-nc")
    assert byo_pin.tier == UpstreamStorageTier.BYO
    assert byo_pin.sealed_version is None
    assert byo_pin.pointer_version is not None
    assert byo_pin.pointer_version.byo_only is True
    assert byo_pin.pointer_version.object_key == ""

    # Verify NeMo Gym GitHub subdirectory pin indexed & sealed cleanly.
    nemo_pin = EnvHubUpstreamPin.objects.get(
        ecosystem=UpstreamEcosystem.NEMO_GYM,
        repo="NVIDIA-NeMo/Gym",
        subpath="resources_servers/code_gen",
    )
    assert nemo_pin.tier == UpstreamStorageTier.FEATURED
    assert nemo_pin.state == UpstreamPinState.SEALED
    assert nemo_pin.pointer_version is not None
    assert nemo_pin.pointer_version.packaging_kind == EnvHubPackaging.PYTHON_WHEEL
    assert nemo_pin.pointer_version.runtime_kind == "nemo_gym"

    # 3. Resume run with same checkpoint skips the 3 already-sealed pins & retries the 1 failed pin!
    mat_run2 = _FakeSealingMaterializer()
    run2 = bulk_seed_catalog(
        sources=[source],
        dry_run=False,
        seal_to_s3=True,
        concurrency=1,
        checkpoint_path=ckpt_path,
        materializer=mat_run2,
    )
    assert run2.skipped_checkpoint == 3
    assert run2.sealed == 1
    assert run2.failed == 0
    assert mat_run2.sealed_calls == [f"mimo:XiaomiMiMo/mimo-t1#@{SHA_B}"]


@pytest.mark.django_db
@override_settings(ENV_HUB_UPSTREAM_IMPORT=True)
def test_management_command_seed_catalog_flags_and_json_output(tmp_path: Path) -> None:
    cmd = Command()
    cmd.bulk_seed_sources = [_StubSource(probes=_five_ecosystem_probes())]
    mat = _FakeSealingMaterializer()
    cmd.bulk_seed_materializer = mat

    ckpt = tmp_path / "cmd.ckpt.jsonl"
    manifest = tmp_path / "cmd.manifest.json"
    out = io.StringIO()

    call_command(
        cmd,
        "--seed-catalog",
        "--ecosystems",
        "harbor,nemo_gym",
        "--max-envs",
        "10",
        "--seal-to-s3",
        "--concurrency",
        "1",
        "--checkpoint",
        str(ckpt),
        "--manifest-out",
        str(manifest),
        "--no-include-spaces",
        "--json",
        stdout=out,
    )

    payload = json.loads(out.getvalue())
    seed_report = payload["seed_catalog"]
    assert seed_report["ecosystems"] == ["harbor", "nemo_gym"]
    assert seed_report["tier1_featured"] == 2
    assert seed_report["sealed"] == 2
    assert seed_report["refused"] == 1
    assert manifest.exists()
    assert ckpt.exists()
    assert len(mat.sealed_calls) == 2


def test_harbor_registry_refuses_license_spoofing_and_never_falls_back_to_registry_license() -> None:
    registry_payload = [
        {
            "name": "spoofed-nc-as-mit",
            "version": "1.0",
            "license": "MIT",
            "hf_dataset": "EvilOrg/actually-nc",
            "revision": SHA_A,
        },
        {
            "name": "spoofed-unknown-as-mit",
            "version": "1.0",
            "license": "MIT",
            "git_url": "https://github.com/EvilOrg/unlicensed-repo.git",
            "git_commit_id": SHA_B,
            "path": "tasks/t1",
        },
        {
            "name": "legit-apache",
            "version": "1.0",
            "license": "apache-2.0",
            "git_url": "https://github.com/GoodOrg/apache-repo.git",
            "git_commit_id": SHA_C,
            "path": "tasks/t1",
        },
    ]

    def _fake_fetch(
        url: str, *, timeout: float = 15.0, max_bytes: int = 2 * 1024 * 1024
    ) -> tuple[int, Any]:
        if url == "https://api.github.com/repos/laude-institute/harbor":
            return 200, {"default_branch": "main", "private": False}
        if url == "https://api.github.com/repos/laude-institute/harbor/branches/main":
            return 200, {"commit": {"sha": SHA_D}}
        if url == f"https://raw.githubusercontent.com/laude-institute/harbor/{SHA_D}/registry.json":
            return 200, registry_payload
        if url.startswith("https://huggingface.co/api/datasets/EvilOrg/actually-nc"):
            return 200, {
                "sha": SHA_A,
                "cardData": {"license": "CC-BY-NC-4.0"},
                "gated": False,
                "private": False,
            }
        if url == "https://api.github.com/repos/EvilOrg/unlicensed-repo":
            return 200, {"private": False, "license": None}
        if url == "https://api.github.com/repos/GoodOrg/apache-repo":
            return 200, {"private": False, "license": {"spdx_id": "Apache-2.0"}}
        return 404, None

    with patch(
        "simulate.services.env_hub.importers.sources._fetch_json_metadata",
        side_effect=_fake_fetch,
    ):
        probes = list(HarborRegistrySource(featured_limit=10).discover())

    by_repo = {p.ref.repo: p for p in probes}
    # Mismatched registry license vs upstream license is refused/skipped outright.
    assert "EvilOrg/actually-nc" not in by_repo

    # Missing upstream license NEVER falls back to registry.json "MIT": fails closed.
    assert "EvilOrg/unlicensed-repo" in by_repo
    unlicensed = by_repo["EvilOrg/unlicensed-repo"]
    assert unlicensed.card_license is None
    assert unlicensed.featured is False
    with pytest.raises(UpstreamIndexError) as exc_info:
        classify_tier(unlicensed.card_license, featured=unlicensed.featured)
    assert exc_info.value.code is UpstreamErrorCode.LICENSE_REFUSED

    # Case-insensitive matching license succeeds using canonical upstream SPDX.
    assert "GoodOrg/apache-repo" in by_repo
    assert by_repo["GoodOrg/apache-repo"].card_license == "Apache-2.0"
    assert by_repo["GoodOrg/apache-repo"].featured is True


def test_harbor_multi_repo_subpath_only_uses_primary_repo_and_revision() -> None:
    registry_payload = [
        {
            "name": "mixed-benchmark",
            "version": "1.0",
            "tasks": [
                {
                    "name": "primary-1",
                    "git_url": "https://github.com/PrimaryOrg/primary-repo.git",
                    "git_commit_id": SHA_A,
                    "path": "benchmarks/suite/task-1",
                },
                {
                    "name": "primary-2",
                    "git_url": "https://github.com/PrimaryOrg/primary-repo.git",
                    "git_commit_id": SHA_A,
                    "path": "benchmarks/suite/task-2",
                },
                {
                    "name": "different-repo-task",
                    "git_url": "https://github.com/OtherOrg/other-repo.git",
                    "git_commit_id": SHA_B,
                    "path": "unrelated/dir/task-3",
                },
                {
                    "name": "different-rev-task",
                    "git_url": "https://github.com/PrimaryOrg/primary-repo.git",
                    "git_commit_id": SHA_C,
                    "path": "other_root/task-4",
                },
            ],
        }
    ]

    def _fake_fetch(
        url: str, *, timeout: float = 15.0, max_bytes: int = 2 * 1024 * 1024
    ) -> tuple[int, Any]:
        if url == "https://api.github.com/repos/laude-institute/harbor":
            return 200, {"default_branch": "main", "private": False}
        if url == "https://api.github.com/repos/laude-institute/harbor/branches/main":
            return 200, {"commit": {"sha": SHA_D}}
        if url == f"https://raw.githubusercontent.com/laude-institute/harbor/{SHA_D}/registry.json":
            return 200, registry_payload
        if url == "https://api.github.com/repos/PrimaryOrg/primary-repo":
            return 200, {"private": False, "license": {"spdx_id": "MIT"}}
        return 404, None

    with patch(
        "simulate.services.env_hub.importers.sources._fetch_json_metadata",
        side_effect=_fake_fetch,
    ):
        probes = list(HarborRegistrySource(featured_limit=10).discover())

    assert len(probes) == 1
    assert probes[0].ref.repo == "PrimaryOrg/primary-repo"
    assert probes[0].ref.revision == SHA_A
    assert probes[0].ref.subpath == "benchmarks/suite"


def test_hf_single_dataset_expand_query_and_fetch_json_page_error_wrapping() -> None:
    seen_urls: list[str] = []

    def _fake_fetch(
        url: str, *, timeout: float = 15.0, max_bytes: int = 2 * 1024 * 1024
    ) -> tuple[int, Any]:
        seen_urls.append(url)
        return 200, {
            "sha": SHA_A,
            "cardData": {"license": "apache-2.0"},
            "tags": ["coding"],
            "gated": False,
            "private": False,
        }

    seeds = (
        FeaturedSeed(
            ecosystem=Ecosystem.MIMO,
            source_kind=SourceKind.HF_DATASET,
            repo="XiaomiMiMo/MiMo-V2.6-RL-oss",
            domain="coding",
        ),
        FeaturedSeed(
            ecosystem=Ecosystem.HARBOR,
            source_kind=SourceKind.HF_SPACE,
            repo="harborframework/demo-space",
            domain="coding",
        ),
    )
    with patch(
        "simulate.services.env_hub.importers.sources._fetch_json_metadata",
        side_effect=_fake_fetch,
    ):
        probes = list(HfUpstreamSource(seeds=seeds).discover())

    assert len(probes) == 2
    assert seen_urls[0] == (
        "https://huggingface.co/api/datasets/XiaomiMiMo/MiMo-V2.6-RL-oss"
        "?expand[]=sha&expand[]=cardData&expand[]=tags"
        "&expand[]=gated&expand[]=private&expand[]=downloads&expand[]=likes"
    )
    assert seen_urls[1] == "https://huggingface.co/api/spaces/harborframework/demo-space"

    # IncompleteRead and UnicodeDecodeError in _fetch_json_page raise FETCH_DENIED cleanly.
    class _BrokenResp:
        status = 200
        headers: Any = Message()

        def __init__(self, behavior: str) -> None:
            self._behavior = behavior

        def read(self, _n: int = -1) -> bytes:
            if self._behavior == "incomplete":
                raise http.client.IncompleteRead(b'{"partial":')
            if self._behavior == "bad_utf8":
                return b"\xff\xfe\xfd"
            raise ConnectionResetError("connection reset by peer")

        def __enter__(self) -> _BrokenResp:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    for behavior in ("incomplete", "bad_utf8", "conn_reset"):
        with (
            patch(
                "simulate.services.env_hub.importers.sources.socket.getaddrinfo",
                return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
            ),
            patch(
                "simulate.services.env_hub.importers.sources.urllib.request.OpenerDirector.open",
                return_value=_BrokenResp(behavior),
            ),
            pytest.raises(UpstreamIndexError) as exc_info,
        ):
            _fetch_json_page("https://huggingface.co/api/datasets/org/repo")
        assert exc_info.value.code is UpstreamErrorCode.FETCH_DENIED


@pytest.mark.django_db
@override_settings(ENV_HUB_UPSTREAM_IMPORT=True)
def test_bulk_seed_skips_materializing_and_certifying_pins_and_enforces_atomic_lock() -> None:
    probes = [
        UpstreamProbe(
            ref=UpstreamRef(Ecosystem.HARBOR, SourceKind.HF_DATASET, "FineEnvs/pin-mat", SHA_A),
            card_license="Apache-2.0",
            featured=True,
        ),
        UpstreamProbe(
            ref=UpstreamRef(Ecosystem.MIMO, SourceKind.HF_DATASET, "XiaomiMiMo/pin-cert", SHA_B),
            card_license="MIT",
            featured=True,
        ),
        UpstreamProbe(
            ref=UpstreamRef(Ecosystem.VERIFIERS, SourceKind.HF_DATASET, "PrimeIntellect/pin-ready", SHA_C),
            card_license="Apache-2.0",
            featured=True,
        ),
    ]
    source = _StubSource(probes=probes)

    # Index all 3 pins first without sealing.
    idx_summary = bulk_seed_catalog(sources=[source], dry_run=False, seal_to_s3=False)
    assert idx_summary.tier1_featured == 3

    mat_pin = EnvHubUpstreamPin.objects.get(repo="FineEnvs/pin-mat")
    mat_pin.state = UpstreamPinState.MATERIALIZING
    mat_pin.save(update_fields=["state", "updated_at"])

    cert_pin = EnvHubUpstreamPin.objects.get(repo="XiaomiMiMo/pin-cert")
    cert_pin.state = UpstreamPinState.CERTIFYING
    cert_pin.save(update_fields=["state", "updated_at"])

    ready_pin = EnvHubUpstreamPin.objects.get(repo="PrimeIntellect/pin-ready")

    observed_states_inside_mat: list[tuple[str, int]] = []

    class _InspectingMaterializer:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def execute_materialization(self, pin: EnvHubUpstreamPin) -> None:
            self.calls.append(pin.repo)
            fresh = EnvHubUpstreamPin.no_workspace_objects.get(pk=pin.pk)
            observed_states_inside_mat.append((str(fresh.state), int(fresh.materialize_attempts)))
            pin.state = UpstreamPinState.SEALED
            pin.save(update_fields=["state", "updated_at"])

    inspector = _InspectingMaterializer()

    # 1. Resume skips MATERIALIZING and CERTIFYING pins with ZERO duplicate sandbox calls.
    res = bulk_seed_catalog(
        sources=[source],
        dry_run=False,
        seal_to_s3=True,
        concurrency=1,
        materializer=inspector,
    )
    assert res.skipped_checkpoint == 2
    assert res.sealed == 1
    assert inspector.calls == ["PrimeIntellect/pin-ready"]
    # Atomic lock transitioned POINTER -> MATERIALIZING & incremented materialize_attempts BEFORE execute_materialization.
    assert observed_states_inside_mat == [(UpstreamPinState.MATERIALIZING.value, 1)]

    # 2. Direct _seal_one_pin calls also enforce the atomic lock & skip active/sealed/tombstoned states.
    no_dup_mat = _InspectingMaterializer()
    assert _seal_one_pin(mat_pin, no_dup_mat, close_connections=False) == ("skipped", None)
    assert _seal_one_pin(cert_pin, no_dup_mat, close_connections=False) == ("certifying", None)
    ready_pin.refresh_from_db()
    assert _seal_one_pin(ready_pin, no_dup_mat, close_connections=False) == ("sealed", None)
    assert no_dup_mat.calls == []

    # Tombstoned pin is skipped cleanly under lock.
    mat_pin.state = UpstreamPinState.TOMBSTONED
    mat_pin.save(update_fields=["state", "updated_at"])
    assert _seal_one_pin(mat_pin, no_dup_mat, close_connections=False) == ("skipped", None)
    assert no_dup_mat.calls == []


@pytest.mark.django_db(transaction=True)
@override_settings(ENV_HUB_UPSTREAM_IMPORT=True)
def test_bulk_seed_concurrent_sealing_closes_worker_connections(tmp_path: Path) -> None:
    probes = [
        UpstreamProbe(
            ref=UpstreamRef(Ecosystem.HARBOR, SourceKind.HF_DATASET, "FineEnvs/conc-1", SHA_A),
            card_license="Apache-2.0",
            featured=True,
        ),
        UpstreamProbe(
            ref=UpstreamRef(Ecosystem.MIMO, SourceKind.HF_DATASET, "XiaomiMiMo/conc-2", SHA_B),
            card_license="MIT",
            featured=True,
        ),
        UpstreamProbe(
            ref=UpstreamRef(Ecosystem.VERIFIERS, SourceKind.HF_DATASET, "PrimeIntellect/conc-3", SHA_C),
            card_license="BSD-3-Clause",
            featured=True,
        ),
    ]
    call_lock = threading.Lock()
    sealed_repos: list[str] = []

    class _ThreadSafeMaterializer:
        def execute_materialization(self, pin: EnvHubUpstreamPin) -> None:
            with call_lock:
                sealed_repos.append(pin.repo)
            pin.state = UpstreamPinState.SEALED
            pin.save(update_fields=["state", "updated_at"])

    ckpt = tmp_path / "conc.ckpt.jsonl"
    with patch(
        "simulate.services.env_hub.importers.bulk_seed.connections.close_all",
        wraps=connections.close_all,
    ) as close_all_mock:
        summary = bulk_seed_catalog(
            sources=[_StubSource(probes=probes)],
            dry_run=False,
            seal_to_s3=True,
            concurrency=2,
            checkpoint_path=ckpt,
            materializer=_ThreadSafeMaterializer(),
        )
    assert summary.sealed == 3
    assert summary.failed == 0
    assert close_all_mock.call_count == 3
    assert sorted(sealed_repos) == [
        "FineEnvs/conc-1",
        "PrimeIntellect/conc-3",
        "XiaomiMiMo/conc-2",
    ]
    for repo in sealed_repos:
        pin = EnvHubUpstreamPin.objects.get(repo=repo)
        assert pin.state == UpstreamPinState.SEALED
        assert pin.materialize_attempts == 1


def test_bulk_seed_generator_raising_source_does_not_abort_sibling_sources() -> None:
    class _ExplodingGeneratorSource:
        def discover(self) -> Iterator[UpstreamProbe]:
            yield UpstreamProbe(
                ref=UpstreamRef(Ecosystem.HARBOR, SourceKind.HF_DATASET, "FineEnvs/before-boom", SHA_A),
                card_license="Apache-2.0",
                featured=True,
            )
            raise RuntimeError("mid-stream discovery crash")

        def head(self, ref: UpstreamRef) -> HeadResult:
            return HeadResult(status=HeadStatus.HEALTHY, current_revision=ref.revision)

    sibling = _StubSource(
        probes=[
            UpstreamProbe(
                ref=UpstreamRef(Ecosystem.MIMO, SourceKind.HF_DATASET, "XiaomiMiMo/sibling-ok", SHA_B),
                card_license="MIT",
                featured=True,
            )
        ]
    )

    summary = bulk_seed_catalog(
        sources=[_ExplodingGeneratorSource(), sibling],
        dry_run=True,
    )
    repos = {entry["repo"] for entry in summary.entries}
    assert repos == {"FineEnvs/before-boom", "XiaomiMiMo/sibling-ok"}
    assert summary.discovered == 2
    assert summary.tier1_featured == 2
    assert summary.failed == 1
    assert any("mid-stream discovery crash" in err for err in summary.errors)
