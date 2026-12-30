"""Tests for Environment Catalogue 10k+ scale pagination, ecosystem facet, upstream tiers, and HF URLs."""

from __future__ import annotations

import hashlib
import uuid

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status

from accounts.tests.test_rbac_regressions import _member_client
from omega_hub.services.refs import semver_key
from simulate.models import (
    EnvHubEntry,
    EnvHubUpstreamPin,
    EnvHubVersion,
    HarnessCatalogueExternalEntry,
    HarnessEnvironmentRelease,
    HarnessSuiteRelease,
)
from simulate.models.env_hub import (
    EnvHubAnswerExposure,
    EnvHubCertification,
    EnvHubEntryStatus,
    EnvHubPackaging,
    EnvHubVisibility,
)
from simulate.models.env_hub_upstream import (
    UpstreamEcosystem,
    UpstreamPinState,
    UpstreamSourceKind,
    UpstreamStorageTier,
)
from simulate.serializers.harness_release import (
    HarnessCatalogueListResponseSerializer,
    HarnessCatalogueQuerySerializer,
)
from simulate.services import harness_catalogue
from simulate.services.env_hub.importers.materialize import ensure_upstream_publisher

CATALOGUE_URL = "/simulate/api/harness-releases/catalogue/"
OPEN_ENVS_URL = "/simulate/api/harness-releases/catalogue/open-environments/"


def _sha256(seed: str) -> str:
    return "sha256:" + hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _sha40(seed: str) -> str:
    return hashlib.sha1(seed.encode("utf-8")).hexdigest()


def _create_sealed_release_pair(
    name: str,
) -> tuple[HarnessEnvironmentRelease, HarnessSuiteRelease]:
    env_digest = _sha256(f"env:{name}:{uuid.uuid4()}")
    env_release = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=None,
        digest=env_digest,
        name=name,
        object_key=f"harness-releases/test/{env_digest.removeprefix('sha256:')}.tar.gz",
        manifest={
            "schema_version": "futureagi.environment-release.v1",
            "name": name,
            "digest": env_digest,
            "metadata": {},
        },
        tools=[],
        policy={"rules": []},
    )
    suite_digest = _sha256(f"suite:{name}:{uuid.uuid4()}")
    suite_release = HarnessSuiteRelease.no_workspace_objects.create(
        organization=None,
        digest=suite_digest,
        name=f"{name}_base",
        environment=env_release,
        object_key=f"harness-releases/test/{suite_digest.removeprefix('sha256:')}.tar.gz",
        manifest={
            "schema_version": "futureagi.suite-release.v1",
            "name": f"{name}_base",
            "digest": suite_digest,
            "environment": {"digest": env_digest},
            "scenarios": [{"key": "case_0", "path": "scenarios/case_0", "origin": "base"}],
        },
        personas=[],
    )
    return env_release, suite_release


def _create_upstream_entry(
    *,
    publisher,
    name: str,
    title: str,
    ecosystem: str,
    source_kind: str,
    repo: str,
    tier: int,
    state: str,
    license_spdx: str = "Apache-2.0",
    byo_only: bool = False,
    commercial_safe: bool = True,
    with_sealed_release: bool = False,
    subpath: str = "",
) -> tuple[EnvHubEntry, EnvHubVersion, EnvHubUpstreamPin]:
    now = timezone.now()
    entry = EnvHubEntry.no_workspace_objects.create(
        publisher=publisher,
        name=name,
        visibility=EnvHubVisibility.PUBLIC,
        owner_org=None,
        owner_workspace=None,
        title=title,
        summary=f"Upstream {ecosystem} environment for {title}.",
        status=EnvHubEntryStatus.LISTED,
    )

    env_release = None
    suite_release = None
    env_digest = ""
    suite_digest = ""
    pkg_digest = ""
    object_key = ""
    cert_status = EnvHubCertification.NONE
    certified_at = None

    if with_sealed_release:
        env_release, suite_release = _create_sealed_release_pair(name)
        env_digest = env_release.digest
        suite_digest = suite_release.digest
        pkg_digest = _sha256(f"pkg:{name}:{uuid.uuid4()}")
        object_key = f"env-hub/test/{name}.tar.gz"
        cert_status = EnvHubCertification.CERTIFIED
        certified_at = now

    hub_version = EnvHubVersion.no_workspace_objects.create(
        entry=entry,
        version="1.0.0",
        semver_key=semver_key("1.0.0"),
        package_digest=pkg_digest,
        packaging_kind=EnvHubPackaging.HARBOR,
        runtime_kind="harbor",
        license_spdx=license_spdx,
        commercial_safe=commercial_safe,
        byo_only=byo_only,
        domain="software",
        modalities=["coding"],
        task_count=12,
        split_counts={"train": 8, "test": 4},
        certification_status=cert_status,
        certified_at=certified_at,
        answer_exposure=EnvHubAnswerExposure.PUBLIC_UPSTREAM,
        environment_release=env_release,
        suite_release=suite_release,
        public_suite_release=suite_release,
        environment_digest=env_digest,
        suite_digest=suite_digest,
        object_key=object_key,
        published_at=now,
    )
    entry.latest_version = hub_version
    entry.save(update_fields=["latest_version"])

    pin = EnvHubUpstreamPin.no_workspace_objects.create(
        ecosystem=ecosystem,
        source_kind=source_kind,
        repo=repo,
        subpath=subpath,
        revision=_sha40(f"{ecosystem}:{repo}:{name}"),
        tier=tier,
        state=state,
        upstream_license_spdx=license_spdx,
        featured=(tier == UpstreamStorageTier.FEATURED),
        pointer_version=None if with_sealed_release else hub_version,
        sealed_version=hub_version if with_sealed_release else None,
    )
    return entry, hub_version, pin


@pytest.mark.django_db
class TestCatalogueUpstreamScaleAndTiers:
    def test_tier1_tier2_tier3_metadata_and_ecosystem_facet_and_filter(
        self, organization, workspace, settings
    ):
        settings.ENV_HUB_PRIVATE_PUBLISH = True
        settings.ENV_HUB_PUBLIC_PUBLISH = True

        publisher = ensure_upstream_publisher()
        _, _, t1_pin = _create_upstream_entry(
            publisher=publisher,
            name="harbor-sealed-bench",
            title="Harbor Sealed Bench",
            ecosystem=UpstreamEcosystem.HARBOR,
            source_kind=UpstreamSourceKind.HF_DATASET,
            repo="harbor-org/sealed-bench",
            tier=UpstreamStorageTier.FEATURED,
            state=UpstreamPinState.SEALED,
            license_spdx="Apache-2.0",
            byo_only=False,
            commercial_safe=True,
            with_sealed_release=True,
        )
        _, _, t2_pin = _create_upstream_entry(
            publisher=publisher,
            name="nemo-pull-through",
            title="NeMo Pull-Through Bench",
            ecosystem=UpstreamEcosystem.NEMO_GYM,
            source_kind=UpstreamSourceKind.GITHUB,
            repo="nvidia-nemo/gym-env",
            tier=UpstreamStorageTier.LONG_TAIL,
            state=UpstreamPinState.POINTER,
            license_spdx="Apache-2.0",
            byo_only=False,
            commercial_safe=True,
            with_sealed_release=False,
        )
        _, _, t3_pin = _create_upstream_entry(
            publisher=publisher,
            name="verifiers-byo-restricted",
            title="Verifiers BYO Restricted",
            ecosystem=UpstreamEcosystem.VERIFIERS,
            source_kind=UpstreamSourceKind.HF_DATASET,
            repo="research-org/nc-env",
            tier=UpstreamStorageTier.BYO,
            state=UpstreamPinState.POINTER,
            license_spdx="CC-BY-NC-4.0",
            byo_only=True,
            commercial_safe=False,
            with_sealed_release=False,
        )

        client = _member_client(organization, workspace)
        resp = client.get(CATALOGUE_URL)
        assert resp.status_code == status.HTTP_200_OK, resp.data
        assert HarnessCatalogueListResponseSerializer(data=resp.data).is_valid(), (
            HarnessCatalogueListResponseSerializer(data=resp.data).errors
        )

        by_hub_ref = {
            item["hub_ref"]: item for item in resp.data["results"] if item.get("hub_ref")
        }

        t1 = by_hub_ref["@upstream/harbor-sealed-bench"]
        assert t1["upstream_ecosystem"] == "harbor"
        assert t1["upstream_tier"] == 1
        assert t1["upstream_state"] == "sealed"
        assert t1["can_fork"] is True
        assert t1["can_prepare"] is False
        assert t1["byo_only"] is False
        assert t1["upstream_byo_cli_command"] is None
        assert t1["upstream_url"] == (
            f"https://huggingface.co/datasets/harbor-org/sealed-bench/tree/{t1_pin.revision}"
        )

        t2 = by_hub_ref["@upstream/nemo-pull-through"]
        assert t2["upstream_ecosystem"] == "nemo_gym"
        assert t2["upstream_tier"] == 2
        assert t2["upstream_state"] == "pointer"
        assert t2["can_fork"] is False
        assert t2["can_prepare"] is True
        assert t2["byo_only"] is False
        assert t2["upstream_byo_cli_command"] is None
        assert t2["upstream_url"] == (
            f"https://github.com/nvidia-nemo/gym-env/tree/{t2_pin.revision}"
        )

        t3 = by_hub_ref["@upstream/verifiers-byo-restricted"]
        assert t3["upstream_ecosystem"] == "verifiers"
        assert t3["upstream_tier"] == 3
        assert t3["upstream_state"] == "pointer"
        assert t3["can_fork"] is False
        assert t3["can_prepare"] is False
        assert t3["byo_only"] is True
        assert t3["upstream_byo_cli_command"] == (
            f"alk env import hf://datasets/research-org/nc-env@{t3_pin.revision} "
            "--accept-license CC-BY-NC-4.0"
        )
        assert t3["upstream_url"] == (
            f"https://huggingface.co/datasets/research-org/nc-env/tree/{t3_pin.revision}"
        )

        # Ecosystem facet lists all present ecosystems with counts
        eco_facet = {
            opt["value"]: (opt["label"], opt["count"])
            for opt in resp.data["facets"]["ecosystem"]
        }
        assert eco_facet["harbor"] == ("Harbor", 1)
        assert eco_facet["nemo_gym"] == ("NeMo Gym", 1)
        assert eco_facet["verifiers"] == ("Verifiers", 1)

        # Filtering by ecosystem returns only matching entries while keeping unfiltered facets
        filtered_resp = client.get(CATALOGUE_URL, {"ecosystem": "nemo_gym"})
        assert filtered_resp.status_code == status.HTTP_200_OK, filtered_resp.data
        assert [item["hub_ref"] for item in filtered_resp.data["results"]] == [
            "@upstream/nemo-pull-through"
        ]
        assert filtered_resp.data["filtered_total"] == 1
        assert len(filtered_resp.data["facets"]["ecosystem"]) == 3

    def test_upstream_pins_are_fetched_in_a_single_batched_query_without_n_plus_1(
        self, organization, workspace, settings
    ):
        settings.ENV_HUB_PRIVATE_PUBLISH = True
        settings.ENV_HUB_PUBLIC_PUBLISH = True

        publisher = ensure_upstream_publisher()
        _create_upstream_entry(
            publisher=publisher,
            name="batch-pin-0",
            title="Batch Pin 0",
            ecosystem=UpstreamEcosystem.MIMO,
            source_kind=UpstreamSourceKind.HF_DATASET,
            repo="mimo-org/batch-0",
            tier=UpstreamStorageTier.LONG_TAIL,
            state=UpstreamPinState.POINTER,
        )

        with CaptureQueriesContext(connection) as one_pin_ctx:
            harness_catalogue.list_catalogue(organization, workspace, None)

        for idx in range(1, 10):
            _create_upstream_entry(
                publisher=publisher,
                name=f"batch-pin-{idx}",
                title=f"Batch Pin {idx}",
                ecosystem=UpstreamEcosystem.MIMO,
                source_kind=UpstreamSourceKind.HF_DATASET,
                repo=f"mimo-org/batch-{idx}",
                tier=UpstreamStorageTier.LONG_TAIL,
                state=UpstreamPinState.POINTER,
            )

        with CaptureQueriesContext(connection) as ten_pin_ctx:
            result = harness_catalogue.list_catalogue(organization, workspace, None)

        assert result["total"] >= 10
        pin_queries_one = [
            q["sql"]
            for q in one_pin_ctx.captured_queries
            if "simulate_env_hub_upstream_pin" in q["sql"].lower()
        ]
        pin_queries_ten = [
            q["sql"]
            for q in ten_pin_ctx.captured_queries
            if "simulate_env_hub_upstream_pin" in q["sql"].lower()
        ]
        assert len(pin_queries_one) == 1
        assert len(pin_queries_ten) == 1
        assert len(ten_pin_ctx.captured_queries) == len(one_pin_ctx.captured_queries)

    def test_pagination_scales_past_200_entries_without_silent_truncation(
        self, organization, workspace, settings
    ):
        settings.ENV_HUB_PRIVATE_PUBLISH = True
        settings.ENV_HUB_PUBLIC_PUBLISH = True

        publisher = ensure_upstream_publisher()
        now = timezone.now()
        total_created = 215

        entries = [
            EnvHubEntry(
                publisher=publisher,
                name=f"scale-env-{idx:04d}",
                visibility=EnvHubVisibility.PUBLIC,
                owner_org=None,
                owner_workspace=None,
                title=f"Scale Env {idx:04d}",
                summary="Bulk upstream scale benchmark.",
                status=EnvHubEntryStatus.LISTED,
            )
            for idx in range(total_created)
        ]
        EnvHubEntry.no_workspace_objects.bulk_create(entries)

        sv_key = semver_key("1.0.0")
        versions = [
            EnvHubVersion(
                entry=entry,
                version="1.0.0",
                semver_key=sv_key,
                packaging_kind=EnvHubPackaging.HARBOR,
                runtime_kind="harbor",
                license_spdx="Apache-2.0",
                commercial_safe=True,
                byo_only=False,
                domain="software",
                modalities=["coding"],
                task_count=idx + 1,
                split_counts={"train": 5, "test": 2},
                certification_status=EnvHubCertification.NONE,
                answer_exposure=EnvHubAnswerExposure.PUBLIC_UPSTREAM,
                published_at=now,
            )
            for idx, entry in enumerate(entries)
        ]
        EnvHubVersion.no_workspace_objects.bulk_create(versions)

        for entry, version in zip(entries, versions, strict=True):
            entry.latest_version = version
        EnvHubEntry.no_workspace_objects.bulk_update(entries, ["latest_version"])

        pins = [
            EnvHubUpstreamPin(
                ecosystem=UpstreamEcosystem.SKYRL_VERL,
                source_kind=UpstreamSourceKind.HF_DATASET,
                repo=f"scale-org/env-{idx:04d}",
                subpath="",
                revision=_sha40(f"scale:{idx}"),
                tier=UpstreamStorageTier.LONG_TAIL,
                state=UpstreamPinState.POINTER,
                upstream_license_spdx="Apache-2.0",
                pointer_version=version,
            )
            for idx, version in enumerate(versions)
        ]
        EnvHubUpstreamPin.no_workspace_objects.bulk_create(pins)

        client = _member_client(organization, workspace)

        # Unpaginated legacy request is bounded at DEFAULT_UNPAGINATED_COMMUNITY_LIMIT (200)
        # so callers omitting page/page_size never receive a 10,000-row JSON dump.
        full_resp = client.get(CATALOGUE_URL, {"ecosystem": "skyrl_verl"})
        assert full_resp.status_code == status.HTTP_200_OK
        assert (
            full_resp.data["filtered_total"]
            == harness_catalogue.DEFAULT_UNPAGINATED_COMMUNITY_LIMIT
        )
        assert (
            len(full_resp.data["results"])
            == harness_catalogue.DEFAULT_UNPAGINATED_COMMUNITY_LIMIT
        )
        assert full_resp.data["page"] == 1
        assert full_resp.data["total_pages"] == 1

        # Paginated requests scale past 200 cleanly across 4 pages (60 + 60 + 60 + 35 = 215)
        # and only query EnvHubUpstreamPin rows for the current page's version IDs.
        with CaptureQueriesContext(connection) as page1_ctx:
            page1 = client.get(
                CATALOGUE_URL,
                {"ecosystem": "skyrl_verl", "sort": "name", "page": 1, "page_size": 60},
            )
        assert page1.status_code == status.HTTP_200_OK
        assert page1.data["filtered_total"] == total_created
        assert page1.data["total"] >= total_created
        assert page1.data["page"] == 1
        assert page1.data["page_size"] == 60
        assert page1.data["total_pages"] == 4
        assert len(page1.data["results"]) == 60

        page1_pin_in_queries = [
            q["sql"]
            for q in page1_ctx.captured_queries
            if "simulate_env_hub_upstream_pin" in q["sql"].lower()
            and 'sealed_version_id" in (' in q["sql"].lower()
            and "group by" not in q["sql"].lower()
        ]
        assert len(page1_pin_in_queries) == 1
        assert page1_pin_in_queries[0].lower().count("sealed_version_id") >= 1
        # Confirm IN clause holds only the 60 page IDs, not all 215.
        in_segment = page1_pin_in_queries[0].split("IN (", 1)[1].split(")", 1)[0]
        assert len(in_segment.split(",")) == 60

        page4 = client.get(
            CATALOGUE_URL,
            {"ecosystem": "skyrl_verl", "sort": "name", "page": 4, "page_size": 60},
        )
        assert page4.status_code == status.HTTP_200_OK
        assert page4.data["page"] == 4
        assert page4.data["total_pages"] == 4
        assert len(page4.data["results"]) == 35
        assert {item["entry_key"] for item in page1.data["results"]}.isdisjoint(
            {item["entry_key"] for item in page4.data["results"]}
        )

        # Filtering by a non-community source skips fetching community ORM rows completely.
        with CaptureQueriesContext(connection) as non_comm_ctx:
            non_comm = client.get(
                CATALOGUE_URL,
                {"source": "futureagi", "page": 1, "page_size": 60},
            )
        assert non_comm.status_code == status.HTTP_200_OK
        assert non_comm.data["filtered_total"] == 0
        assert non_comm.data["results"] == []
        non_comm_version_selects = [
            q["sql"]
            for q in non_comm_ctx.captured_queries
            if "simulate_env_hub_version" in q["sql"].lower()
            and "'public'" in q["sql"].lower()
            and "group by" not in q["sql"].lower()
            and "simulate_env_hub_upstream_pin" not in q["sql"].lower()
        ]
        assert non_comm_version_selects == []

        # Query serializer rejects invalid page / oversized page_size
        assert not HarnessCatalogueQuerySerializer(data={"page": 0}).is_valid()
        assert not HarnessCatalogueQuerySerializer(data={"page_size": 201}).is_valid()

    def test_upstream_byo_cli_command_shell_quotes_arguments(
        self, organization, workspace, settings
    ):
        settings.ENV_HUB_PRIVATE_PUBLISH = True
        settings.ENV_HUB_PUBLIC_PUBLISH = True

        publisher = ensure_upstream_publisher()
        _, _, pin = _create_upstream_entry(
            publisher=publisher,
            name="byo-subpath-quoted",
            title="BYO Subpath Quoted",
            ecosystem=UpstreamEcosystem.VERIFIERS,
            source_kind=UpstreamSourceKind.GITHUB,
            repo="research-org/nc-repo",
            subpath="envs/task one",
            tier=UpstreamStorageTier.BYO,
            state=UpstreamPinState.POINTER,
            license_spdx="LicenseRef-Custom; id",
            byo_only=True,
            commercial_safe=False,
        )

        result = harness_catalogue.list_catalogue(
            organization,
            workspace,
            None,
            ecosystem="verifiers",
            page=1,
            page_size=20,
        )
        assert len(result["results"]) == 1
        cli_cmd = result["results"][0]["upstream_byo_cli_command"]
        assert cli_cmd == (
            f"alk env import 'gh://research-org/nc-repo@{pin.revision}#envs/task one' "
            "--accept-license 'LicenseRef-Custom; id'"
        )

    def test_add_open_environment_link_accepts_and_validates_huggingface_urls(
        self, organization, workspace
    ):
        client = _member_client(organization, workspace)

        ds_resp = client.post(
            OPEN_ENVS_URL,
            {"url": "https://huggingface.co/datasets/Harbor-Org/Coding-Tasks"},
            format="json",
        )
        assert ds_resp.status_code == status.HTTP_201_CREATED, ds_resp.data
        assert ds_resp.data["created"] is True
        ds_entry = ds_resp.data["entry"]
        assert ds_entry["entry_key"] == "ext:huggingface/datasets/harbor-org/coding-tasks"
        assert ds_entry["name"] == "Harbor-Org/Coding-Tasks"
        assert ds_entry["source_host"] == "Hugging Face"
        assert (
            ds_entry["source_url"]
            == "https://huggingface.co/datasets/harbor-org/coding-tasks"
        )
        assert ds_entry["can_run"] is False

        # Case-insensitive duplicate deduplicates to 200 OK
        ds_dup = client.post(
            OPEN_ENVS_URL,
            {"url": "https://www.huggingface.co/datasets/harbor-org/coding-tasks/"},
            format="json",
        )
        assert ds_dup.status_code == status.HTTP_200_OK, ds_dup.data
        assert ds_dup.data["created"] is False
        assert ds_dup.data["entry"]["id"] == ds_entry["id"]

        # Spaces URL also works cleanly
        sp_resp = client.post(
            OPEN_ENVS_URL,
            {"url": "https://huggingface.co/spaces/Example-Org/Web-Arena"},
            format="json",
        )
        assert sp_resp.status_code == status.HTTP_201_CREATED, sp_resp.data
        assert sp_resp.data["entry"]["entry_key"] == (
            "ext:huggingface/spaces/example-org/web-arena"
        )
        assert sp_resp.data["entry"]["source_host"] == "Hugging Face"
        assert (
            HarnessCatalogueExternalEntry.no_workspace_objects.filter(
                organization=organization
            ).count()
            == 2
        )

    @pytest.mark.parametrize(
        "bad_hf_url",
        [
            "https://huggingface.co/",
            "https://huggingface.co/datasets",
            "https://huggingface.co/datasets/only-owner",
            "https://huggingface.co/spaces/only-owner",
            "https://huggingface.co/models/org/model-not-env",
            "https://huggingface.co/datasets/org/../secret",
            "http://huggingface.co/datasets/org/repo",
        ],
    )
    def test_rejects_invalid_huggingface_urls(self, organization, workspace, bad_hf_url):
        client = _member_client(organization, workspace)
        resp = client.post(OPEN_ENVS_URL, {"url": bad_hf_url}, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, (bad_hf_url, resp.data)
        assert HarnessCatalogueExternalEntry.no_workspace_objects.count() == 0

    def test_harness_job_create_serializer_allows_5000_scenarios_only_for_composition(
        self,
    ):
        from simulate.serializers.harness_job import HarnessJobCreateSerializer

        # Composition and adaptation of certified multi-thousand-task releases allow up to 5,000,
        # and reject 5,001 cleanly.
        for ctx in (
            {"composition": True},
            {"adaptation": True},
            {"scenario_ceiling": 5000},
        ):
            ok_ser = HarnessJobCreateSerializer(
                data={"scenario_count": 5000},
                context=ctx,
            )
            ok_ser.is_valid()
            assert "scenario_count" not in ok_ser.errors, (ctx, ok_ser.errors)

            over_ser = HarnessJobCreateSerializer(
                data={"scenario_count": 5001},
                context=ctx,
            )
            over_ser.is_valid()
            assert "scenario_count" in over_ser.errors, (ctx, over_ser.errors)

        # Regular user-generated build requests remain capped at ALK_MAX_SCENARIOS_PER_REQUEST (1000).
        regular_ser = HarnessJobCreateSerializer(
            data={"scenario_count": 1001},
        )
        regular_ser.is_valid()
        assert "scenario_count" in regular_ser.errors

    def test_upstream_hub_and_release_entries_never_infer_commercial_use_without_catalog_meta(
        self, organization, workspace, settings
    ):
        settings.ENV_HUB_PRIVATE_PUBLISH = True
        settings.ENV_HUB_PUBLIC_PUBLISH = True

        publisher = ensure_upstream_publisher()
        _create_upstream_entry(
            publisher=publisher,
            name="tier1-mit-no-catalog-meta",
            title="Tier 1 MIT Without Legal Catalog Meta",
            ecosystem=UpstreamEcosystem.VERIFIERS,
            source_kind=UpstreamSourceKind.HF_DATASET,
            repo="org/mit-env",
            tier=UpstreamStorageTier.FEATURED,
            state=UpstreamPinState.SEALED,
            license_spdx="MIT",
            byo_only=False,
            commercial_safe=True,
            with_sealed_release=True,
        )
        _create_upstream_entry(
            publisher=publisher,
            name="tier2-apache-no-catalog-meta",
            title="Tier 2 Apache Pointer Without Legal Catalog Meta",
            ecosystem=UpstreamEcosystem.NEMO_GYM,
            source_kind=UpstreamSourceKind.HF_DATASET,
            repo="org/apache-pointer",
            tier=UpstreamStorageTier.LONG_TAIL,
            state=UpstreamPinState.POINTER,
            license_spdx="Apache-2.0",
            byo_only=False,
            commercial_safe=True,
            with_sealed_release=False,
        )

        result = harness_catalogue.list_catalogue(
            organization,
            workspace,
            None,
            page=1,
            page_size=100,
        )
        by_hub_name = {
            item.get("hub_name"): item
            for item in result["results"]
            if item.get("hub_name")
        }
        assert by_hub_name["tier1-mit-no-catalog-meta"]["commercial_use"] is None
        assert by_hub_name["tier2-apache-no-catalog-meta"]["commercial_use"] is None

    def test_select_measurable_scenario_keys_uses_release_splits_on_count_shaped_manifest(
        self,
    ):
        from simulate.services.harness_releases import _select_measurable_scenario_keys

        env_release, suite_release = _create_sealed_release_pair("large-split-suite")
        del env_release
        # Env-hub manifests store split COUNTS (not per-scenario assignments), while
        # HarnessSuiteRelease.splits / HarnessReleaseLock hold per-scenario splits.
        suite_release.manifest = {
            **suite_release.manifest,
            "splits": {"train": 4, "test": 2},
            "scenarios": [
                {"key": f"train-{i}", "path": f"scenarios/train-{i}", "origin": "base"}
                for i in range(4)
            ]
            + [
                {"key": f"test-{i}", "path": f"scenarios/test-{i}", "origin": "base"}
                for i in range(2)
            ],
        }
        suite_release.splits = {
            "train-0": "train",
            "train-1": "train",
            "train-2": "train",
            "train-3": "train",
            "test-0": "test",
            "test-1": "test",
        }
        suite_release.save(update_fields=["manifest", "splits"])

        # With max_executions=3 (< 6 total scenarios), must pick ONLY held-out test split.
        picked = _select_measurable_scenario_keys(
            suite_release,
            unscorable=set(),
            trials=1,
            max_executions=3,
        )
        assert picked == ["test-0", "test-1"]

        # When trials=2 and max_executions=2, clamps cleanly to 1 held-out scenario.
        picked_clamped = _select_measurable_scenario_keys(
            suite_release,
            unscorable=set(),
            trials=2,
            max_executions=2,
        )
        assert picked_clamped == ["test-0"]


def test_benchmark_verdict_serializer_accepts_bounded_world_state():
    from simulate.serializers.harness_benchmark import (
        MAX_WORLD_STATE_BYTES,
        HarnessBenchmarkVerdictSerializer,
    )
    from simulate.services.public_benchmark_runtime.grading import (
        sanitize_benchmark_verdict_payload,
    )

    payload = {
        "schema_version": "futureagi.benchmark-verdict.v1",
        "grader_kind": "env_package_verifier",
        "benchmark_id": "verl_gsm8k",
        "upstream_revision": "1.0.0",
        "task_id": "train-0",
        "passed": True,
        "reward": 1.0,
        "timed_out": False,
        "errored": False,
        "grading_status": "graded",
        "nl_assertions_ungraded": False,
        "world_runtime": "env_package_world",
        "verification_mode": "sealed_env_package",
        "reason": "ok",
        "turns_used": 1,
        "max_turns": 10,
        "details": {"grading_status": "graded", "tool_calls": 0},
        "world_state": {
            "schema_version": "futureagi.world-observation.v1",
            "world_runtime": "env_package_world",
            "components": {"score": 1.0},
        },
    }
    ser = HarnessBenchmarkVerdictSerializer(data=payload)
    assert ser.is_valid(), ser.errors
    assert ser.validated_data["world_state"]["components"] == {"score": 1.0}

    # None is accepted; non-dict is rejected.
    null_ser = HarnessBenchmarkVerdictSerializer(data={**payload, "world_state": None})
    assert null_ser.is_valid(), null_ser.errors
    bad_type = HarnessBenchmarkVerdictSerializer(
        data={**payload, "world_state": ["not-a-dict"]}
    )
    assert not bad_type.is_valid()
    assert "world_state" in bad_type.errors

    # Exact 64 KiB boundary: 65,536 bytes passes, 65,537 bytes fails.
    overhead = len('{"a":""}'.encode("utf-8"))
    exact_ser = HarnessBenchmarkVerdictSerializer(
        data={**payload, "world_state": {"a": "x" * (MAX_WORLD_STATE_BYTES - overhead)}}
    )
    assert exact_ser.is_valid(), exact_ser.errors
    over_ser = HarnessBenchmarkVerdictSerializer(
        data={
            **payload,
            "world_state": {"a": "x" * (MAX_WORLD_STATE_BYTES - overhead + 1)},
        }
    )
    assert not over_ser.is_valid()
    assert "world_state" in over_ser.errors

    # Sanitizer recursively strips held-out ground-truth keys nested under world_state.
    leaky = {
        **payload,
        "world_state": {
            "expected_answer": "42",
            "nested": {"gold_patch": "diff", "safe": "ok"},
            "items": [{"expected_outputs": ["secret"], "kept": 1}],
        },
    }
    scrubbed = sanitize_benchmark_verdict_payload(leaky)
    assert "expected_answer" not in scrubbed["world_state"]
    assert scrubbed["world_state"]["nested"] == {"safe": "ok"}
    assert scrubbed["world_state"]["items"] == [{"kept": 1}]




