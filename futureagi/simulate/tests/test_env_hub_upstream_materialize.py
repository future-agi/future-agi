"""Tests for isolated upstream materialization, OSS/EE boundary, egress allowlist, and lock verification."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from collections.abc import Mapping
from typing import Any
from unittest.mock import patch

import pytest
from django.test import override_settings

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from omega_hub.models import Publisher
from simulate.models.env_hub import (
    EnvHubCertification,
    EnvHubEntry,
    EnvHubVersion,
    EnvHubVisibility,
)
from simulate.models.env_hub_upstream import (
    EnvHubUpstreamPin,
    UpstreamEcosystem,
    UpstreamPinState,
    UpstreamSourceKind,
    UpstreamStorageTier,
)
from simulate.services.env_hub.importers import (
    get_materializer,
    register_materializer,
)
from simulate.services.env_hub.importers.contracts import (
    PIN_SCHEMA_ID,
    UPSTREAM_LOCK_FILENAME,
    Ecosystem,
    SourceKind,
    StorageTier,
    UpstreamErrorCode,
    UpstreamIndexError,
)
from simulate.services.env_hub.importers.materialize import (
    _GITHUB_EGRESS_DOMAINS,
    _HF_EGRESS_DOMAINS,
    _OCI_REGISTRY_EGRESS_DOMAINS,
    SandboxMaterializer,
    build_sandbox_import_command,
    canonical_cli_ref,
    deterministic_workflow_id,
    get_default_materializer,
    materialization_available,
    materialization_egress_domains,
    pin_to_upstream_ref,
    verify_upstream_lock,
)
from simulate.services.env_hub.importers.state import request_materialization
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

VALID_SHA = "a" * 40
OTHER_SHA = "b" * 40
VALID_OCI_DIGEST = "sha256:" + ("1" * 64)
OTHER_OCI_DIGEST = "sha256:" + ("2" * 64)


def _tar_bytes(files: Mapping[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for path, data in sorted(files.items()):
            info = tarfile.TarInfo(name=path)
            info.size = len(data)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _build_valid_harbor_archive(
    *,
    repo: str = "FineEnvs/sample",
    revision: str = VALID_SHA,
    subpath: str = "",
    oci_digests: Mapping[str, str] | None = None,
    tier: int = int(StorageTier.FEATURED),
    handle: str = "upstream",
    env_name: str = "harbor-mat-test",
    version: str = "1.0.0",
    include_lock: bool = True,
) -> bytes:
    manifest_toml = (
        'schema = "futureagi.env-package.v1"\n'
        'api = "1"\n'
        f'name = "@{handle}/{env_name}"\n'
        f'version = "{version}"\n'
        'kind = "harbor"\n'
        'title = "Materialized Harbor Env"\n'
        'summary = "Isolated upstream import test package."\n'
        'domain = "coding"\n'
        'modalities = ["text"]\n'
        'withheld = []\n'
        'answer_exposure = "public_upstream"\n'
        "\n"
        "[harbor]\n"
        'root = "tasks"\n'
        "\n"
        "[splits]\n"
        "train = 1\n"
        "test = 1\n"
        "\n"
        "[license]\n"
        'package = "Apache-2.0"\n'
        'holder = "Upstream Authors"\n'
        'notice = "NOTICE"\n'
        "\n"
        "[[license.data]]\n"
        'spdx = "Apache-2.0"\n'
        'holder = "Upstream"\n'
        f'source_url = "https://huggingface.co/datasets/{repo}/tree/{revision}"\n'
        'attribution = "Upstream authors"\n'
    ).encode("utf-8")

    files: dict[str, bytes] = {
        "alk-env.toml": manifest_toml,
        "NOTICE": b"Copyright Upstream Authors\nApache-2.0\n",
        "tasks/t1/task.toml": b'[metadata]\nsplit = "train"\n',
        "tasks/t1/instruction.md": b"Fix task 1.\n",
        "tasks/t1/environment/Dockerfile": b"FROM python:3.12-slim\n",
        "tasks/t1/tests/test.sh": b"#!/bin/sh\nexit 0\n",
        "tasks/t2/task.toml": b'[metadata]\nsplit = "test"\n',
        "tasks/t2/instruction.md": b"Fix task 2.\n",
        "tasks/t2/environment/Dockerfile": b"FROM python:3.12-slim\n",
        "tasks/t2/tests/test.sh": b"#!/bin/sh\nexit 0\n",
    }

    if include_lock:
        sidecar = json.dumps(
            {
                "schema": PIN_SCHEMA_ID,
                "ecosystem": Ecosystem.HARBOR.value,
                "source_kind": SourceKind.HF_DATASET.value,
                "repo": repo,
                "revision": revision,
                "subpath": subpath,
                "oci_digests": dict(oci_digests or {}),
                "upstream_url": f"https://huggingface.co/datasets/{repo}/tree/{revision}",
                "license": {
                    "spdx": "Apache-2.0",
                    "source_url": f"https://huggingface.co/datasets/{repo}/tree/{revision}",
                },
                "tier": tier,
                "imported_at": "2026-12-28T08:00:00Z",
                "alk_version": "0.1.0",
            }
        ).encode("utf-8")
        files[UPSTREAM_LOCK_FILENAME] = sidecar

    return _tar_bytes(files)


def _make_pin(
    *,
    ecosystem: UpstreamEcosystem = UpstreamEcosystem.HARBOR,
    repo: str = "FineEnvs/sample",
    revision: str = VALID_SHA,
    subpath: str = "",
    tier: UpstreamStorageTier = UpstreamStorageTier.LONG_TAIL,
    state: UpstreamPinState = UpstreamPinState.POINTER,
    source_kind: UpstreamSourceKind = UpstreamSourceKind.HF_DATASET,
    oci_digests: dict[str, str] | None = None,
) -> EnvHubUpstreamPin:
    return EnvHubUpstreamPin.objects.create(
        ecosystem=ecosystem,
        source_kind=source_kind,
        repo=repo,
        subpath=subpath,
        revision=revision,
        oci_digests=oci_digests or {},
        tier=tier,
        state=state,
        upstream_license_spdx="Apache-2.0",
    )


def test_materialization_available_single_oss_ee_boundary() -> None:
    with override_settings(ENV_HUB_UPSTREAM_IMPORT=True):
        with patch("simulate.services.env_hub.importers.materialize.ee_gating.is_oss", return_value=True):
            assert materialization_available() is False
        with patch("simulate.services.env_hub.importers.materialize.ee_gating.is_oss", return_value=False):
            assert materialization_available() is True

    with override_settings(ENV_HUB_UPSTREAM_IMPORT=False):
        with patch("simulate.services.env_hub.importers.materialize.ee_gating.is_oss", return_value=False):
            assert materialization_available() is False

    with override_settings(
        ENV_HUB_UPSTREAM_IMPORT=True,
        ENV_HUB_UPSTREAM_ALLOW_OSS_MATERIALIZE=True,
    ):
        with patch("simulate.services.env_hub.importers.materialize.ee_gating.is_oss", return_value=True):
            assert materialization_available() is True


@pytest.mark.django_db
def test_deterministic_workflow_id_matches_sha256_contract() -> None:
    pin = _make_pin(repo="FineEnvs/dedupe-env", subpath="tasks/v1", revision=VALID_SHA)
    expected = (
        "env-hub-import:"
        + hashlib.sha256(
            f"harbor|FineEnvs/dedupe-env|tasks/v1|{VALID_SHA}".encode("utf-8")
        ).hexdigest()
    )
    assert deterministic_workflow_id(pin) == expected
    assert deterministic_workflow_id(pin) == deterministic_workflow_id(pin)


@pytest.mark.django_db
def test_egress_allowlist_hf_github_and_mirror() -> None:
    hf_pin = _make_pin(source_kind=UpstreamSourceKind.HF_DATASET, repo="FineEnvs/hf-egress")
    gh_pin = _make_pin(source_kind=UpstreamSourceKind.GITHUB, repo="org/gh-egress")

    with override_settings(ENV_HUB_REGISTRY_MIRROR="https://mirror.internal.futureagi.com/v2"):
        hf_domains = materialization_egress_domains(hf_pin)
        gh_domains = materialization_egress_domains(gh_pin)

    assert "huggingface.co" in hf_domains
    assert "github.com" not in hf_domains
    assert "mirror.internal.futureagi.com" in hf_domains
    assert "github.com" in gh_domains
    assert "huggingface.co" not in gh_domains
    assert "mirror.internal.futureagi.com" in gh_domains
    for oci_host in _OCI_REGISTRY_EGRESS_DOMAINS:
        assert oci_host in hf_domains
        assert oci_host in gh_domains
    assert "*" not in hf_domains
    assert "*" not in gh_domains


@pytest.mark.django_db
def test_egress_allowlist_ecosystem_rules_for_oci_and_hf_datasets() -> None:
    gh_verifiers = _make_pin(
        ecosystem=UpstreamEcosystem.VERIFIERS,
        source_kind=UpstreamSourceKind.GITHUB,
        repo="PrimeIntellect-ai/verifiers",
    )
    gh_nemo = _make_pin(
        ecosystem=UpstreamEcosystem.NEMO_GYM,
        source_kind=UpstreamSourceKind.GITHUB,
        repo="NVIDIA-NeMo/Gym",
    )
    hf_nemo = _make_pin(
        ecosystem=UpstreamEcosystem.NEMO_GYM,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo="nvidia/nemo-gym-sample",
    )
    gh_mimo = _make_pin(
        ecosystem=UpstreamEcosystem.MIMO,
        source_kind=UpstreamSourceKind.GITHUB,
        repo="XiaomiMiMo/mimo-env",
    )
    hf_skyrl = _make_pin(
        ecosystem=UpstreamEcosystem.SKYRL_VERL,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo="NovaSky-AI/skyrl-sample",
    )

    with override_settings(ENV_HUB_REGISTRY_MIRROR=""):
        verifiers_domains = materialization_egress_domains(gh_verifiers)
        gh_nemo_domains = materialization_egress_domains(gh_nemo)
        hf_nemo_domains = materialization_egress_domains(hf_nemo)
        gh_mimo_domains = materialization_egress_domains(gh_mimo)
        hf_skyrl_domains = materialization_egress_domains(hf_skyrl)

    # Deduplicated, order-preserving: GitHub Verifiers gets GitHub + HF + OCI.
    assert verifiers_domains == (
        _GITHUB_EGRESS_DOMAINS + _HF_EGRESS_DOMAINS + _OCI_REGISTRY_EGRESS_DOMAINS
    )
    assert len(verifiers_domains) == len(set(verifiers_domains))

    # GitHub NeMo Gym gets GitHub + HF, but NOT OCI registry hosts.
    assert gh_nemo_domains == (_GITHUB_EGRESS_DOMAINS + _HF_EGRESS_DOMAINS)
    for oci_host in _OCI_REGISTRY_EGRESS_DOMAINS:
        assert oci_host not in gh_nemo_domains

    # Non-Harbor / non-Verifiers pins do NOT get OCI registry hosts,
    # and non-Verifiers/non-NeMo-Gym GitHub pins do NOT get HF hosts.
    assert hf_nemo_domains == _HF_EGRESS_DOMAINS
    assert gh_mimo_domains == _GITHUB_EGRESS_DOMAINS
    assert hf_skyrl_domains == _HF_EGRESS_DOMAINS
    for domains in (hf_nemo_domains, gh_mimo_domains, hf_skyrl_domains):
        for oci_host in _OCI_REGISTRY_EGRESS_DOMAINS:
            assert oci_host not in domains
    assert "huggingface.co" not in gh_mimo_domains


@pytest.mark.django_db
def test_request_rejects_tier3_byo_with_409() -> None:
    pin = _make_pin(repo="FineEnvs/byo-refused", tier=UpstreamStorageTier.BYO)
    materializer = SandboxMaterializer()

    with override_settings(ENV_HUB_UPSTREAM_IMPORT=True):
        with patch("simulate.services.env_hub.importers.materialize.ee_gating.is_oss", return_value=False):
            with pytest.raises(UpstreamIndexError) as exc_info:
                materializer.request(pin)

    assert exc_info.value.code is UpstreamErrorCode.LICENSE_REFUSED
    assert exc_info.value.status_code == 409


@pytest.mark.django_db
def test_request_returns_501_on_oss() -> None:
    pin = _make_pin(repo="FineEnvs/oss-check", tier=UpstreamStorageTier.LONG_TAIL)
    materializer = SandboxMaterializer()

    with override_settings(ENV_HUB_UPSTREAM_IMPORT=True):
        with patch("simulate.services.env_hub.importers.materialize.ee_gating.is_oss", return_value=True):
            with pytest.raises(UpstreamIndexError) as exc_info:
                materializer.request(pin)

    assert exc_info.value.code is UpstreamErrorCode.MATERIALIZATION_UNAVAILABLE
    assert exc_info.value.status_code == 501


@pytest.mark.django_db
def test_request_dedupes_concurrent_callers_and_increments_attempts_once() -> None:
    pin = _make_pin(repo="FineEnvs/dedupe-callers", tier=UpstreamStorageTier.LONG_TAIL)
    started: list[tuple[str, str]] = []

    def fake_starter(target_pin: EnvHubUpstreamPin, wf_id: str) -> str:
        started.append((str(target_pin.id), wf_id))
        return wf_id

    materializer = SandboxMaterializer(workflow_starter=fake_starter)

    with override_settings(ENV_HUB_UPSTREAM_IMPORT=True):
        with patch("simulate.services.env_hub.importers.materialize.ee_gating.is_oss", return_value=False):
            wf_1 = materializer.request(pin)
            wf_2 = materializer.request(pin)

    assert wf_1 == wf_2 == deterministic_workflow_id(pin)
    assert len(started) == 1
    pin.refresh_from_db()
    assert pin.state == UpstreamPinState.MATERIALIZING
    assert pin.materialize_attempts == 1


@pytest.mark.django_db
def test_request_enqueues_once_via_state_request_materialization() -> None:
    pin = _make_pin(
        repo="FineEnvs/w6-pretransition",
        tier=UpstreamStorageTier.FEATURED,
        state=UpstreamPinState.POINTER,
    )
    started: list[str] = []
    materializer = SandboxMaterializer(
        workflow_starter=lambda _p, wf: (started.append(wf) or wf)
    )

    with override_settings(ENV_HUB_UPSTREAM_IMPORT=True):
        with patch(
            "simulate.services.env_hub.importers.materialize.ee_gating.is_oss",
            return_value=False,
        ):
            updated_1, wf_1 = request_materialization(pin, materializer=materializer)
            updated_2, wf_2 = request_materialization(
                updated_1, materializer=materializer
            )

    assert wf_1 == wf_2 == deterministic_workflow_id(pin)
    assert updated_2.state == UpstreamPinState.MATERIALIZING
    assert len(started) == 1


@pytest.mark.django_db
def test_sandbox_import_command_exact_cli_string() -> None:
    pin = _make_pin(
        repo="FineEnvs/cli-cmd-check",
        subpath="tasks/v1",
        revision=VALID_SHA,
    )
    cli_ref = canonical_cli_ref(pin_to_upstream_ref(pin))
    cmd = build_sandbox_import_command(pin)
    expected_segment = (
        f"alk env import '{cli_ref}' --ecosystem harbor --dest /tmp/alk-import --json"
    )
    # shlex.quote omits quotes when safe (no shell metacharacters) or quotes when '#' is present.
    assert expected_segment in cmd or (
        f"alk env import {cli_ref} --ecosystem harbor --dest /tmp/alk-import --json"
        in cmd
    )
    assert "python -m fi.alk.envkit.cli" not in cmd


@pytest.mark.django_db
def test_dispatch_live_workflow_invokes_temporal_with_use_existing() -> None:
    from temporalio.common import WorkflowIDConflictPolicy

    pin = _make_pin(repo="FineEnvs/live-temporal", tier=UpstreamStorageTier.LONG_TAIL)
    materializer = SandboxMaterializer()

    with override_settings(ENV_HUB_UPSTREAM_IMPORT=True):
        with (
            patch(
                "simulate.services.env_hub.importers.materialize.ee_gating.is_oss",
                return_value=False,
            ),
            patch(
                "simulate.tasks.env_hub_upstream.materialize_upstream_pin.apply_async"
            ) as mock_apply,
        ):
            wf_id = materializer.request(pin)

    assert wf_id == deterministic_workflow_id(pin)
    mock_apply.assert_called_once_with(
        args=(str(pin.id),),
        queue="tasks_s",
        task_id=wf_id,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )


@pytest.mark.django_db
def test_verify_upstream_lock_detects_revision_and_oci_mismatch() -> None:
    pin = _make_pin(
        repo="FineEnvs/lock-check",
        revision=VALID_SHA,
        oci_digests={"ghcr.io/fineenvs/base": VALID_OCI_DIGEST},
    )

    good_archive = _build_valid_harbor_archive(
        repo="FineEnvs/lock-check",
        revision=VALID_SHA,
        oci_digests={"ghcr.io/fineenvs/base": VALID_OCI_DIGEST},
    )
    lock_doc = verify_upstream_lock(good_archive, pin)
    assert lock_doc["revision"] == VALID_SHA

    bad_rev_archive = _build_valid_harbor_archive(
        repo="FineEnvs/lock-check",
        revision=OTHER_SHA,
        oci_digests={"ghcr.io/fineenvs/base": VALID_OCI_DIGEST},
    )
    with pytest.raises(UpstreamIndexError) as rev_exc:
        verify_upstream_lock(bad_rev_archive, pin)
    assert rev_exc.value.code is UpstreamErrorCode.PIN_CONFLICT

    bad_oci_archive = _build_valid_harbor_archive(
        repo="FineEnvs/lock-check",
        revision=VALID_SHA,
        oci_digests={"ghcr.io/fineenvs/base": OTHER_OCI_DIGEST},
    )
    with pytest.raises(UpstreamIndexError) as oci_exc:
        verify_upstream_lock(bad_oci_archive, pin)
    assert oci_exc.value.code is UpstreamErrorCode.PIN_CONFLICT

    missing_lock_archive = _build_valid_harbor_archive(
        repo="FineEnvs/lock-check",
        include_lock=False,
    )
    with pytest.raises(UpstreamIndexError) as missing_exc:
        verify_upstream_lock(missing_lock_archive, pin)
    assert missing_exc.value.code is UpstreamErrorCode.FORMAT_UNRECOGNIZED

    # Subset + normalized un-mirrored OCI repo key succeeds when ENV_HUB_REGISTRY_MIRROR is set.
    mirrored_archive = _build_valid_harbor_archive(
        repo="FineEnvs/lock-check",
        revision=VALID_SHA,
        oci_digests={
            "mirror.internal.futureagi.com/v2/ghcr.io/fineenvs/base": VALID_OCI_DIGEST,
            "mirror.internal.futureagi.com/v2/ghcr.io/fineenvs/extra": OTHER_OCI_DIGEST,
        },
    )
    with override_settings(
        ENV_HUB_REGISTRY_MIRROR="https://mirror.internal.futureagi.com/v2"
    ):
        mirrored_doc = verify_upstream_lock(mirrored_archive, pin)
    assert mirrored_doc["revision"] == VALID_SHA

    # Tier 3 lock is hard-rejected with LICENSE_REFUSED.
    tier3_archive = _build_valid_harbor_archive(
        repo="FineEnvs/lock-check",
        revision=VALID_SHA,
        oci_digests={"ghcr.io/fineenvs/base": VALID_OCI_DIGEST},
        tier=int(StorageTier.BYO),
    )
    with pytest.raises(UpstreamIndexError) as tier3_exc:
        verify_upstream_lock(tier3_archive, pin)
    assert tier3_exc.value.code is UpstreamErrorCode.LICENSE_REFUSED


@pytest.mark.django_db
def test_execute_materialization_submits_public_via_submit_package() -> None:
    org = Organization.objects.create(name="Upstream Test Org")
    user = User.objects.create(email="mat-admin@example.com", is_active=True)
    OrganizationMembership.objects.create(
        user=user,
        organization=org,
        role=OrganizationRoles.ADMIN,
        level=Level.ADMIN,
        is_active=True,
    )
    publisher = Publisher.objects.create(
        handle="upstream",
        kind=Publisher.Kind.ORGANIZATION,
        owner_org=org,
        display_name="Upstream Mirrors",
        tier=Publisher.Tier.VERIFIED,
    )
    pin = _make_pin(repo="FineEnvs/submit-ok", tier=UpstreamStorageTier.FEATURED)
    archive_bytes = _build_valid_harbor_archive(
        repo="FineEnvs/submit-ok",
        handle="upstream",
        env_name="harbor-submit-ok",
    )

    uploaded_objects: dict[str, bytes] = {}
    dispatched_versions: list[Any] = []

    def fake_upload(object_key: str, data: bytes) -> None:
        uploaded_objects[object_key] = data

    def fake_dispatch(version_id: Any = None, **_kwargs: Any) -> None:
        dispatched_versions.append(version_id)

    materializer = SandboxMaterializer(publisher=publisher, actor_user=user)

    with override_settings(ENV_HUB_UPSTREAM_IMPORT=True):
        with (
            patch(
                "simulate.services.env_hub.importers.materialize.ee_gating.is_oss",
                return_value=False,
            ),
            patch(
                "simulate.services.env_hub.packages.harness_releases.upload_release_archive",
                side_effect=fake_upload,
            ),
            patch(
                "simulate.services.env_hub.certification.dispatch_certification_on_commit",
                side_effect=fake_dispatch,
            ),
        ):
            version = materializer.execute_materialization(
                pin,
                archive_bytes_provider=lambda _p: archive_bytes,
            )

    assert isinstance(version, EnvHubVersion)
    assert version.entry.visibility == EnvHubVisibility.PUBLIC
    assert version.entry.publisher_id == publisher.id
    assert version.certification_status == EnvHubCertification.PENDING
    assert version.object_key in uploaded_objects
    assert dispatched_versions == [version.id]

    pin.refresh_from_db()
    assert pin.state == UpstreamPinState.CERTIFYING
    # Never set sealed_version while still CERTIFYING!
    assert pin.sealed_version_id is None


@pytest.mark.django_db
def test_execute_materialization_promotes_certified_and_resets_state_on_error() -> None:
    pin = _make_pin(
        repo="FineEnvs/promote-certified",
        tier=UpstreamStorageTier.FEATURED,
        state=UpstreamPinState.MATERIALIZING,
    )
    archive_bytes = _build_valid_harbor_archive(
        repo="FineEnvs/promote-certified",
        handle="upstream",
        env_name="harbor-promote-certified",
    )

    # 1. Error transitions MATERIALIZING -> FAILED with sanitized error details.
    failing_mat = SandboxMaterializer(
        sandbox_runner=lambda _p, _domains: (_ for _ in ()).throw(
            RuntimeError("sandbox crash")
        )
    )
    with override_settings(ENV_HUB_UPSTREAM_IMPORT=True):
        with patch(
            "simulate.services.env_hub.importers.materialize.ee_gating.is_oss",
            return_value=False,
        ):
            with pytest.raises(RuntimeError, match="sandbox crash"):
                failing_mat.execute_materialization(pin)

    pin.refresh_from_db()
    assert pin.state == UpstreamPinState.FAILED
    assert pin.last_error_code == "MATERIALIZATION_FAILED"
    assert "sandbox crash" in pin.last_error_message

    # 2. Certified version promotes to SEALED via promote_sealed_version().
    from simulate.models.env_hub import EnvHubAnswerExposure, EnvHubPackaging
    from simulate.services.env_hub.importers.catalog_sync import (
        ensure_upstream_publisher,
    )

    pub = ensure_upstream_publisher()
    entry = EnvHubEntry.objects.create(
        publisher=pub,
        name="harbor-promote-certified",
        visibility=EnvHubVisibility.PUBLIC,
        title="Certified",
    )
    from django.utils import timezone as _tz

    certified_ver = EnvHubVersion.objects.create(
        entry=entry,
        version="1.0.0",
        semver_key="000001.000000.000000",
        packaging_kind=EnvHubPackaging.HARBOR,
        runtime_kind="harbor",
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        domain="coding",
        modalities=["text"],
        answer_exposure=EnvHubAnswerExposure.PUBLIC_UPSTREAM,
        certification_status=EnvHubCertification.CERTIFIED,
        certified_at=_tz.now(),
        environment_digest="sha256:" + ("e" * 64),
        suite_digest="sha256:" + ("s" * 64),
    )
    ok_mat = SandboxMaterializer(submit_fn=lambda **_kw: (certified_ver, None))
    with override_settings(ENV_HUB_UPSTREAM_IMPORT=True):
        with patch(
            "simulate.services.env_hub.importers.materialize.ee_gating.is_oss",
            return_value=False,
        ):
            returned = ok_mat.execute_materialization(
                pin,
                archive_bytes_provider=lambda _p: archive_bytes,
            )

    assert returned.pk == certified_ver.pk
    pin.refresh_from_db()
    assert pin.state == UpstreamPinState.SEALED
    assert pin.sealed_version_id == certified_ver.id


@pytest.mark.django_db
def test_execute_materialization_persists_resolved_oci_digests_when_pin_empty() -> None:
    from django.utils import timezone as _tz

    from simulate.models.env_hub import EnvHubAnswerExposure, EnvHubPackaging
    from simulate.services.env_hub.importers.catalog_sync import (
        ensure_upstream_publisher,
    )

    pub = ensure_upstream_publisher()
    resolved = {"ghcr.io/fineenvs/base": VALID_OCI_DIGEST}

    # 1. Async certifying branch persists lock_doc["oci_digests"] when pin.oci_digests is empty.
    pin_pending = _make_pin(
        repo="FineEnvs/oci-persist-pending",
        tier=UpstreamStorageTier.FEATURED,
        state=UpstreamPinState.MATERIALIZING,
        oci_digests={},
    )
    entry_pending = EnvHubEntry.objects.create(
        publisher=pub,
        name="harbor-oci-persist-pending",
        visibility=EnvHubVisibility.PUBLIC,
        title="OCI Persist Pending",
    )
    pending_ver = EnvHubVersion.objects.create(
        entry=entry_pending,
        version="1.0.0",
        semver_key="000001.000000.000000",
        packaging_kind=EnvHubPackaging.HARBOR,
        runtime_kind="harbor",
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        domain="coding",
        modalities=["text"],
        answer_exposure=EnvHubAnswerExposure.PUBLIC_UPSTREAM,
        certification_status=EnvHubCertification.PENDING,
    )
    archive_pending = _build_valid_harbor_archive(
        repo="FineEnvs/oci-persist-pending",
        oci_digests=resolved,
        handle="upstream",
        env_name="harbor-oci-persist-pending",
    )
    mat_pending = SandboxMaterializer(submit_fn=lambda **_kw: (pending_ver, None))
    with override_settings(ENV_HUB_UPSTREAM_IMPORT=True):
        with patch(
            "simulate.services.env_hub.importers.materialize.ee_gating.is_oss",
            return_value=False,
        ):
            mat_pending.execute_materialization(
                pin_pending, archive_bytes_provider=lambda _p: archive_pending
            )

    pin_pending.refresh_from_db()
    assert pin_pending.state == UpstreamPinState.CERTIFYING
    assert pin_pending.oci_digests == resolved

    # 2. Sync certified branch also persists lock_doc["oci_digests"] when pin.oci_digests is empty.
    pin_sealed = _make_pin(
        repo="FineEnvs/oci-persist-sealed",
        tier=UpstreamStorageTier.FEATURED,
        state=UpstreamPinState.MATERIALIZING,
        oci_digests={},
    )
    entry_sealed = EnvHubEntry.objects.create(
        publisher=pub,
        name="harbor-oci-persist-sealed",
        visibility=EnvHubVisibility.PUBLIC,
        title="OCI Persist Sealed",
    )
    certified_ver = EnvHubVersion.objects.create(
        entry=entry_sealed,
        version="1.0.0",
        semver_key="000001.000000.000000",
        packaging_kind=EnvHubPackaging.HARBOR,
        runtime_kind="harbor",
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        domain="coding",
        modalities=["text"],
        answer_exposure=EnvHubAnswerExposure.PUBLIC_UPSTREAM,
        certification_status=EnvHubCertification.CERTIFIED,
        certified_at=_tz.now(),
        environment_digest="sha256:" + ("e" * 64),
        suite_digest="sha256:" + ("s" * 64),
    )
    archive_sealed = _build_valid_harbor_archive(
        repo="FineEnvs/oci-persist-sealed",
        oci_digests=resolved,
        handle="upstream",
        env_name="harbor-oci-persist-sealed",
    )
    mat_sealed = SandboxMaterializer(submit_fn=lambda **_kw: (certified_ver, None))
    with override_settings(ENV_HUB_UPSTREAM_IMPORT=True):
        with (
            patch(
                "simulate.services.env_hub.importers.materialize.ee_gating.is_oss",
                return_value=False,
            ),
            patch(
                "simulate.services.env_hub.importers.warm.warm_on_certification_success"
            ),
        ):
            mat_sealed.execute_materialization(
                pin_sealed, archive_bytes_provider=lambda _p: archive_sealed
            )

    pin_sealed.refresh_from_db()
    assert pin_sealed.state == UpstreamPinState.SEALED
    assert pin_sealed.oci_digests == resolved

    # 3. Existing non-empty pin.oci_digests is preserved (not overwritten).
    existing = {"ghcr.io/fineenvs/base": VALID_OCI_DIGEST}
    pin_existing = _make_pin(
        repo="FineEnvs/oci-preserve-existing",
        tier=UpstreamStorageTier.FEATURED,
        state=UpstreamPinState.MATERIALIZING,
        oci_digests=existing,
    )
    entry_existing = EnvHubEntry.objects.create(
        publisher=pub,
        name="harbor-oci-preserve-existing",
        visibility=EnvHubVisibility.PUBLIC,
        title="OCI Preserve Existing",
    )
    pending_existing = EnvHubVersion.objects.create(
        entry=entry_existing,
        version="1.0.0",
        semver_key="000001.000000.000000",
        packaging_kind=EnvHubPackaging.HARBOR,
        runtime_kind="harbor",
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        domain="coding",
        modalities=["text"],
        answer_exposure=EnvHubAnswerExposure.PUBLIC_UPSTREAM,
        certification_status=EnvHubCertification.PENDING,
    )
    archive_extra = _build_valid_harbor_archive(
        repo="FineEnvs/oci-preserve-existing",
        oci_digests={
            "ghcr.io/fineenvs/base": VALID_OCI_DIGEST,
            "ghcr.io/fineenvs/extra": OTHER_OCI_DIGEST,
        },
        handle="upstream",
        env_name="harbor-oci-preserve-existing",
    )
    mat_existing = SandboxMaterializer(submit_fn=lambda **_kw: (pending_existing, None))
    with override_settings(ENV_HUB_UPSTREAM_IMPORT=True):
        with patch(
            "simulate.services.env_hub.importers.materialize.ee_gating.is_oss",
            return_value=False,
        ):
            mat_existing.execute_materialization(
                pin_existing, archive_bytes_provider=lambda _p: archive_extra
            )

    pin_existing.refresh_from_db()
    assert pin_existing.oci_digests == existing


def test_lazy_default_materializer_registration() -> None:
    register_materializer(None)
    try:
        port = get_materializer()
        assert isinstance(port, SandboxMaterializer)
        assert isinstance(get_default_materializer(), SandboxMaterializer)
    finally:
        register_materializer(None)


@pytest.mark.django_db
def test_async_certification_completion_advances_pin_to_sealed_and_handles_rejection() -> None:
    """N-P0-1: real PENDING -> CERTIFIED -> SEALED (+ warm) and PENDING -> REJECTED -> POINTER + stale sweep."""
    from datetime import timedelta
    from django.utils import timezone as _tz

    from simulate.models.env_hub import EnvHubAnswerExposure, EnvHubPackaging
    from simulate.services.env_hub.importers.catalog_sync import (
        ensure_upstream_publisher,
    )
    from simulate.services.env_hub.importers.materialize import (
        reconcile_certified_version,
    )
    from simulate.services.env_hub.importers.refresh import (
        sweep_stale_materializing_pins,
    )

    pub = ensure_upstream_publisher()

    # 1. PENDING -> CERTIFIED -> SEALED (+ warm_on_certification_success called)
    pin_ok = _make_pin(
        repo="FineEnvs/async-cert-ok",
        tier=UpstreamStorageTier.FEATURED,
        state=UpstreamPinState.MATERIALIZING,
    )
    entry_ok = EnvHubEntry.objects.create(
        publisher=pub,
        name="harbor-async-cert-ok",
        visibility=EnvHubVisibility.PUBLIC,
        title="Async Cert OK",
    )
    pending_ver = EnvHubVersion.objects.create(
        entry=entry_ok,
        version="1.0.0",
        semver_key="000001.000000.000000",
        packaging_kind=EnvHubPackaging.HARBOR,
        runtime_kind="harbor",
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        domain="coding",
        modalities=["text"],
        answer_exposure=EnvHubAnswerExposure.PUBLIC_UPSTREAM,
        certification_status=EnvHubCertification.PENDING,
    )
    archive_ok = _build_valid_harbor_archive(
        repo="FineEnvs/async-cert-ok",
        handle="upstream",
        env_name="harbor-async-cert-ok",
    )
    mat_ok = SandboxMaterializer(submit_fn=lambda **_kw: (pending_ver, None))
    with override_settings(ENV_HUB_UPSTREAM_IMPORT=True):
        with patch(
            "simulate.services.env_hub.importers.materialize.ee_gating.is_oss",
            return_value=False,
        ):
            mat_ok.execute_materialization(
                pin_ok, archive_bytes_provider=lambda _p: archive_ok
            )

    pin_ok.refresh_from_db()
    assert pin_ok.state == UpstreamPinState.CERTIFYING
    assert pin_ok.certifying_version_id == pending_ver.id
    assert pin_ok.sealed_version_id is None

    # Simulate async certifier marking version CERTIFIED
    pending_ver.certification_status = EnvHubCertification.CERTIFIED
    pending_ver.certified_at = _tz.now()
    pending_ver.environment_digest = "sha256:" + ("e" * 64)
    pending_ver.suite_digest = "sha256:" + ("s" * 64)
    pending_ver.save(
        update_fields=[
            "certification_status",
            "certified_at",
            "environment_digest",
            "suite_digest",
            "updated_at",
        ]
    )
    with patch(
        "simulate.services.env_hub.importers.warm.warm_on_certification_success"
    ) as mock_warm:
        promoted = reconcile_certified_version(pending_ver)

    assert promoted is not None
    pin_ok.refresh_from_db()
    assert pin_ok.state == UpstreamPinState.SEALED
    assert pin_ok.sealed_version_id == pending_ver.id
    assert pin_ok.certifying_version_id is None
    mock_warm.assert_called_once_with(pending_ver)

    # 2. PENDING -> REJECTED -> REFUSED (no infinite re-materialization / VERSION_EXISTS loop)
    pin_rej = _make_pin(
        repo="FineEnvs/async-cert-rej",
        tier=UpstreamStorageTier.LONG_TAIL,
        state=UpstreamPinState.CERTIFYING,
    )
    entry_rej = EnvHubEntry.objects.create(
        publisher=pub,
        name="harbor-async-cert-rej",
        visibility=EnvHubVisibility.PUBLIC,
        title="Async Cert Rejected",
    )
    ptr_rej = EnvHubVersion.objects.create(
        entry=entry_rej,
        version="0.0.1",
        semver_key="000000.000000.000001",
        packaging_kind=EnvHubPackaging.HARBOR,
        runtime_kind="harbor",
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        domain="coding",
        modalities=["text"],
        answer_exposure=EnvHubAnswerExposure.PUBLIC_UPSTREAM,
        certification_status=EnvHubCertification.NONE,
        published_at=_tz.now(),
    )
    rej_ver = EnvHubVersion.objects.create(
        entry=entry_rej,
        version="1.0.0",
        semver_key="000001.000000.000000",
        packaging_kind=EnvHubPackaging.HARBOR,
        runtime_kind="harbor",
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        domain="coding",
        modalities=["text"],
        answer_exposure=EnvHubAnswerExposure.PUBLIC_UPSTREAM,
        certification_status=EnvHubCertification.REJECTED,
    )
    pin_rej.pointer_version = ptr_rej
    pin_rej.certifying_version = rej_ver
    pin_rej.save(update_fields=["pointer_version", "certifying_version", "updated_at"])

    reconcile_certified_version(rej_ver)
    pin_rej.refresh_from_db()
    assert pin_rej.state == UpstreamPinState.REFUSED
    assert pin_rej.certifying_version_id is None
    assert pin_rej.tombstone_reason == "certification_rejected"

    # Subsequent prepare fails fast with 422 NOT_CERTIFIABLE and never dispatches a sandbox.
    from simulate.services.env_hub.importers.materialize import prepare_upstream_entry

    dispatched: list[str] = []

    class _NoDispatchMat:
        def request(self, p: EnvHubUpstreamPin) -> str:
            dispatched.append(str(p.id))
            return "should-not-run"

    prep_rej = prepare_upstream_entry(
        "upstream", "harbor-async-cert-rej", materializer=_NoDispatchMat()
    )
    assert prep_rej.http_status == 422
    assert prep_rej.error_code == UpstreamErrorCode.NOT_CERTIFIABLE.value
    assert dispatched == []

    # 3. Aged CERTIFYING pin whose version is still PENDING or CERTIFYING is NOT reset by sweep!
    pin_queued = _make_pin(
        repo="FineEnvs/async-cert-still-pending",
        tier=UpstreamStorageTier.LONG_TAIL,
        state=UpstreamPinState.CERTIFYING,
    )
    entry_q = EnvHubEntry.objects.create(
        publisher=pub,
        name="harbor-async-cert-still-pending",
        visibility=EnvHubVisibility.PUBLIC,
        title="Async Cert Queued",
    )
    queued_ver = EnvHubVersion.objects.create(
        entry=entry_q,
        version="1.0.0",
        semver_key="000001.000000.000000",
        packaging_kind=EnvHubPackaging.HARBOR,
        runtime_kind="harbor",
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        domain="coding",
        modalities=["text"],
        answer_exposure=EnvHubAnswerExposure.PUBLIC_UPSTREAM,
        certification_status=EnvHubCertification.PENDING,
    )
    pin_queued.certifying_version = queued_ver
    pin_queued.save(update_fields=["certifying_version", "updated_at"])
    EnvHubUpstreamPin.no_workspace_objects.filter(pk=pin_queued.pk).update(
        updated_at=_tz.now() - timedelta(hours=3)
    )

    # 4. Stale CERTIFYING pin with null certifying_version IS swept to FAILED
    pin_stale = _make_pin(
        repo="FineEnvs/async-cert-stale",
        tier=UpstreamStorageTier.LONG_TAIL,
        state=UpstreamPinState.CERTIFYING,
    )
    EnvHubUpstreamPin.no_workspace_objects.filter(pk=pin_stale.pk).update(
        updated_at=_tz.now() - timedelta(hours=3)
    )
    reset = sweep_stale_materializing_pins(stale_after_minutes=60)
    assert reset >= 1
    pin_stale.refresh_from_db()
    assert pin_stale.state == UpstreamPinState.FAILED
    assert pin_stale.last_error_code == "PREPARE_STALE"
    assert pin_stale.certifying_version_id is None
    pin_queued.refresh_from_db()
    assert pin_queued.state == UpstreamPinState.CERTIFYING
    assert pin_queued.certifying_version_id == queued_ver.id


@pytest.mark.django_db
def test_certification_on_commit_hook_isolated_and_prepare_inline_reconcile(
    django_capture_on_commit_callbacks,
) -> None:
    """P1-B + P2: certification on_commit hook runs & isolates sibling hooks; prepare reconciles inline."""
    from django.db import transaction
    from django.utils import timezone as _tz

    from simulate.models.env_hub import EnvHubAnswerExposure, EnvHubPackaging
    from simulate.services.env_hub.certification import (
        _schedule_upstream_pin_reconcile_on_commit,
    )
    from simulate.services.env_hub.importers.catalog_sync import (
        ensure_upstream_publisher,
    )
    from simulate.services.env_hub.importers.materialize import prepare_upstream_entry

    pub = ensure_upstream_publisher()
    pin = _make_pin(
        repo="FineEnvs/on-commit-hook-ok",
        tier=UpstreamStorageTier.LONG_TAIL,
        state=UpstreamPinState.CERTIFYING,
    )
    entry = EnvHubEntry.objects.create(
        publisher=pub,
        name="harbor-on-commit-hook-ok",
        visibility=EnvHubVisibility.PUBLIC,
        title="On Commit Hook OK",
    )
    ptr = EnvHubVersion.objects.create(
        entry=entry,
        version="0.0.1",
        semver_key="000000.000000.000001",
        packaging_kind=EnvHubPackaging.HARBOR,
        runtime_kind="harbor",
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        domain="coding",
        modalities=["text"],
        answer_exposure=EnvHubAnswerExposure.PUBLIC_UPSTREAM,
        certification_status=EnvHubCertification.NONE,
        published_at=_tz.now(),
    )
    ver = EnvHubVersion.objects.create(
        entry=entry,
        version="1.0.0",
        semver_key="000001.000000.000000",
        packaging_kind=EnvHubPackaging.HARBOR,
        runtime_kind="harbor",
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        domain="coding",
        modalities=["text"],
        answer_exposure=EnvHubAnswerExposure.PUBLIC_UPSTREAM,
        certification_status=EnvHubCertification.CERTIFIED,
        certified_at=_tz.now(),
        published_at=_tz.now(),
        environment_digest="sha256:" + ("e" * 64),
        suite_digest="sha256:" + ("s" * 64),
    )
    pin.pointer_version = ptr
    pin.certifying_version = ver
    pin.save(update_fields=["pointer_version", "certifying_version", "updated_at"])

    # 1. Sibling on_commit hook still runs even if reconcile raises
    sibling_ran: list[bool] = []
    with patch(
        "simulate.services.env_hub.importers.materialize.reconcile_certified_version_by_id",
        side_effect=RuntimeError("boom"),
    ):
        with django_capture_on_commit_callbacks(execute=True):
            with transaction.atomic():
                _schedule_upstream_pin_reconcile_on_commit(ver.id)
                transaction.on_commit(lambda: sibling_ran.append(True))
    assert sibling_ran == [True]
    pin.refresh_from_db()
    assert pin.state == UpstreamPinState.CERTIFYING

    # 2. Inline reconcile in prepare_upstream_entry survives reconcile error without 500
    with patch(
        "simulate.services.env_hub.importers.materialize.reconcile_certified_version_by_id",
        side_effect=RuntimeError("transient-db"),
    ):
        res_err = prepare_upstream_entry("upstream", "harbor-on-commit-hook-ok")
    assert res_err.http_status == 202
    assert res_err.payload["status"] == "certifying"

    # 3. Inline reconcile promotes CERTIFIED version to SEALED and returns 200
    with patch(
        "simulate.services.env_hub.importers.warm.warm_on_certification_success"
    ):
        res_ok = prepare_upstream_entry("upstream", "harbor-on-commit-hook-ok")
    assert res_ok.http_status == 200
    assert res_ok.payload["status"] == "sealed"
    pin.refresh_from_db()
    assert pin.state == UpstreamPinState.SEALED
    assert pin.sealed_version_id == ver.id
    assert pin.certifying_version_id is None


@pytest.mark.django_db
def test_upstream_publisher_exempt_from_public_abuse_limits() -> None:
    from simulate.models.env_hub import EnvHubAnswerExposure, EnvHubPackaging
    from simulate.services.env_hub.importers.catalog_sync import (
        ensure_upstream_publisher,
    )
    from simulate.services.env_hub.packages import (
        PUBLIC_SUBMISSIONS_PER_DAY_LIMIT,
        PackageErrorCode,
        PackageValidationError,
        _check_public_abuse_limits,
    )

    upstream_pub = ensure_upstream_publisher()
    upstream_entry = EnvHubEntry.objects.create(
        publisher=upstream_pub,
        name="harbor-abuse-limit-exempt",
        visibility=EnvHubVisibility.PUBLIC,
        title="Upstream Exempt Entry",
    )
    for idx in range(PUBLIC_SUBMISSIONS_PER_DAY_LIMIT):
        EnvHubVersion.objects.create(
            entry=upstream_entry,
            version=f"1.0.{idx}",
            semver_key=f"000001.000000.{idx:06d}",
            packaging_kind=EnvHubPackaging.HARBOR,
            runtime_kind="harbor",
            license_spdx="Apache-2.0",
            commercial_safe=True,
            byo_only=False,
            domain="coding",
            modalities=["text"],
            answer_exposure=EnvHubAnswerExposure.PUBLIC_UPSTREAM,
            certification_status=EnvHubCertification.PENDING,
        )

    # @upstream is exempt from both daily and open public submission limits.
    _check_public_abuse_limits(upstream_pub)

    # Regular community publishers remain strictly rate-limited (429).
    community_org = Organization.objects.create(name="Community Abuse Test Org")
    community_pub = Publisher.objects.create(
        handle="community-author",
        kind=Publisher.Kind.ORGANIZATION,
        owner_org=community_org,
        display_name="Community Author",
        tier=Publisher.Tier.COMMUNITY,
    )
    community_entry = EnvHubEntry.objects.create(
        publisher=community_pub,
        name="community-abuse-limit-entry",
        visibility=EnvHubVisibility.PUBLIC,
        title="Community Rate-Limited Entry",
    )
    for idx in range(PUBLIC_SUBMISSIONS_PER_DAY_LIMIT):
        EnvHubVersion.objects.create(
            entry=community_entry,
            version=f"1.0.{idx}",
            semver_key=f"000001.000000.{idx:06d}",
            packaging_kind=EnvHubPackaging.HARBOR,
            runtime_kind="harbor",
            license_spdx="Apache-2.0",
            commercial_safe=True,
            byo_only=False,
            domain="coding",
            modalities=["text"],
            answer_exposure=EnvHubAnswerExposure.PUBLIC_UPSTREAM,
            certification_status=EnvHubCertification.PENDING,
        )

    with pytest.raises(PackageValidationError) as exc_info:
        _check_public_abuse_limits(community_pub)
    assert exc_info.value.code is PackageErrorCode.DAILY_SUBMISSION_LIMIT
    assert exc_info.value.status_code == 429


@pytest.mark.django_db
def test_upstream_retry_archives_rejected_version_under_strict_semver() -> None:
    from django.utils import timezone as _tz

    from simulate.models.env_hub import EnvHubAnswerExposure, EnvHubPackaging
    from simulate.services.env_hub.importers.catalog_sync import (
        ensure_upstream_publisher,
        ensure_upstream_service_actor,
    )
    from simulate.services.env_hub.packages import (
        PackageErrorCode,
        PackageValidationError,
        submit_package,
    )

    upstream_pub = ensure_upstream_publisher()
    actor_user = ensure_upstream_service_actor(upstream_pub)
    env_name = "harbor-retry-archive-test"
    entry = EnvHubEntry.objects.create(
        publisher=upstream_pub,
        name=env_name,
        visibility=EnvHubVisibility.PUBLIC,
        title="Upstream Retry Test",
    )
    failed_ver = EnvHubVersion.objects.create(
        entry=entry,
        version="1.0.0",
        semver_key="000001.000000.000000",
        packaging_kind=EnvHubPackaging.HARBOR,
        runtime_kind="harbor",
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        domain="coding",
        modalities=["text"],
        answer_exposure=EnvHubAnswerExposure.PUBLIC_UPSTREAM,
        certification_status=EnvHubCertification.REJECTED,
        published_at=None,
    )
    archive = _build_valid_harbor_archive(env_name=env_name, version="1.0.0")

    with (
        override_settings(
            ENV_HUB_PRIVATE_PUBLISH=True,
            ENV_HUB_PUBLIC_PUBLISH=True,
        ),
        patch(
            "simulate.services.env_hub.packages.harness_releases.upload_release_archive",
        ),
        patch(
            "simulate.services.env_hub.certification.dispatch_certification_on_commit",
        ),
    ):
        resubmitted, _ = submit_package(
            archive_bytes=archive,
            organization=upstream_pub.owner_org,
            workspace=None,
            user=actor_user,
            hub_token_publisher_id=upstream_pub.id,
            visibility=EnvHubVisibility.PUBLIC,
        )

    assert resubmitted.version == "1.0.0"
    assert resubmitted.id != failed_ver.id
    failed_ver.refresh_from_db()
    assert failed_ver.deleted is True
    assert failed_ver.version == "0.0.1"
    assert failed_ver.semver_key == "000000.000000.000001"

    # Once published, retrying the same version MUST still fail with 409 VERSION_EXISTS.
    resubmitted.certification_status = EnvHubCertification.CERTIFIED
    resubmitted.environment_digest = "sha256:" + ("e" * 64)
    resubmitted.suite_digest = "sha256:" + ("s" * 64)
    resubmitted.certified_at = _tz.now()
    resubmitted.published_at = _tz.now()
    resubmitted.save(
        update_fields=[
            "certification_status",
            "environment_digest",
            "suite_digest",
            "certified_at",
            "published_at",
        ]
    )
    with (
        override_settings(
            ENV_HUB_PRIVATE_PUBLISH=True,
            ENV_HUB_PUBLIC_PUBLISH=True,
        ),
        patch(
            "simulate.services.env_hub.packages.harness_releases.upload_release_archive",
        ),
        patch(
            "simulate.services.env_hub.certification.dispatch_certification_on_commit",
        ),
        pytest.raises(PackageValidationError) as exc_info,
    ):
        submit_package(
            archive_bytes=archive,
            organization=upstream_pub.owner_org,
            workspace=None,
            user=actor_user,
            hub_token_publisher_id=upstream_pub.id,
            visibility=EnvHubVisibility.PUBLIC,
        )
    assert exc_info.value.code is PackageErrorCode.VERSION_EXISTS
    assert exc_info.value.status_code == 409
