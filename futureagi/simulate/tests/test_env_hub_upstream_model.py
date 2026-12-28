"""Wave 0 DB constraint and schema parity tests for EnvHubUpstreamPin."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile

import pytest
from django.db import IntegrityError, transaction

from omega_hub.models import Publisher
from simulate.models.env_hub import (
    EnvHubAnswerExposure,
    EnvHubEntry,
    EnvHubPackaging,
    EnvHubVersion,
    EnvHubVisibility,
)
from simulate.models.env_hub_upstream import (
    EnvHubUpstreamPin,
    UpstreamEcosystem,
    UpstreamSourceKind,
    UpstreamStorageTier,
)
from simulate.services.env_hub.importers.contracts import (
    PIN_SCHEMA_ID,
    PIN_SCHEMA_PATH,
    UPSTREAM_LOCK_FILENAME,
    Ecosystem,
    SourceKind,
    StorageTier,
    UpstreamErrorCode,
    UpstreamIndexError,
    UpstreamRef,
)
from simulate.services.env_hub.packages import validate_package

VALID_SHA = "a" * 40


def _make_dummy_version() -> EnvHubVersion:
    publisher, _ = Publisher.objects.get_or_create(
        handle="upstream",
        defaults={
            "display_name": "Upstream Mirrors",
            "tier": Publisher.Tier.VERIFIED,
        },
    )
    entry = EnvHubEntry.objects.create(
        publisher=publisher,
        name="harbor-sample-env",
        visibility=EnvHubVisibility.PUBLIC,
        title="Sample Env",
        summary="Sample",
    )
    return EnvHubVersion.objects.create(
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
    )


@pytest.mark.django_db
def test_upstream_pin_rejects_bad_sha() -> None:
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            EnvHubUpstreamPin.objects.create(
                ecosystem=UpstreamEcosystem.HARBOR,
                source_kind=UpstreamSourceKind.HF_DATASET,
                repo="FineEnvs/sample",
                revision="main",
                tier=UpstreamStorageTier.FEATURED,
            )


@pytest.mark.django_db
def test_upstream_pin_rejects_tier3_with_sealed_version() -> None:
    version = _make_dummy_version()
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            EnvHubUpstreamPin.objects.create(
                ecosystem=UpstreamEcosystem.HARBOR,
                source_kind=UpstreamSourceKind.HF_DATASET,
                repo="FineEnvs/nc-sample",
                revision=VALID_SHA,
                tier=UpstreamStorageTier.BYO,
                sealed_version=version,
            )


@pytest.mark.django_db
def test_upstream_pin_unique_constraint() -> None:
    EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.HARBOR,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo="FineEnvs/dup-sample",
        subpath="",
        revision=VALID_SHA,
        tier=UpstreamStorageTier.LONG_TAIL,
    )
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            EnvHubUpstreamPin.objects.create(
                ecosystem=UpstreamEcosystem.HARBOR,
                source_kind=UpstreamSourceKind.HF_DATASET,
                repo="FineEnvs/dup-sample",
                subpath="",
                revision=VALID_SHA,
                tier=UpstreamStorageTier.LONG_TAIL,
            )


@pytest.mark.django_db
def test_upstream_pin_soft_delete_sets_deleted_at_and_allows_recreate() -> None:
    pin = EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.HARBOR,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo="FineEnvs/soft-del-sample",
        subpath="",
        revision=VALID_SHA,
        tier=UpstreamStorageTier.LONG_TAIL,
    )
    pin.delete()
    pin.refresh_from_db()
    assert pin.deleted is True
    assert pin.deleted_at is not None

    recreated = EnvHubUpstreamPin.objects.create(
        ecosystem=UpstreamEcosystem.HARBOR,
        source_kind=UpstreamSourceKind.HF_DATASET,
        repo="FineEnvs/soft-del-sample",
        subpath="",
        revision=VALID_SHA,
        tier=UpstreamStorageTier.LONG_TAIL,
    )
    assert recreated.pk != pin.pk
    assert recreated.deleted is False


def test_platform_upstream_ref_fail_closed() -> None:
    with pytest.raises(UpstreamIndexError) as exc_info:
        UpstreamRef(
            ecosystem=Ecosystem.HARBOR,
            source_kind=SourceKind.HF_DATASET,
            repo="FineEnvs/sample",
            revision="main",
        )
    assert exc_info.value.code is UpstreamErrorCode.FLOATING_REF


def test_pin_schema_exists_and_validate_package_accepts_sidecar() -> None:
    schema = json.loads(PIN_SCHEMA_PATH.read_text(encoding="utf-8"))
    assert schema["properties"]["schema"]["const"] == PIN_SCHEMA_ID

    manifest_toml = (
        'schema_version = "futureagi.env-package.v1"\n'
        'api_version = "1"\n'
        'name = "@upstream/harbor-sidecar-test"\n'
        'version = "1.0.0"\n'
        'kind = "harbor"\n'
        'title = "Sidecar Test"\n'
        'summary = "Verifies upstream.lock.json passes S1-S10."\n'
        'domain = "coding"\n'
        'modalities = ["text"]\n'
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
        'notice = "NOTICE"\n'
        "\n"
        "[[license.data]]\n"
        'spdx = "Apache-2.0"\n'
        'holder = "Upstream"\n'
        f'source_url = "https://huggingface.co/datasets/FineEnvs/sample/tree/{VALID_SHA}"\n'
        'attribution = "Upstream authors"\n'
    ).encode("utf-8")

    sidecar = json.dumps(
        {
            "schema": PIN_SCHEMA_ID,
            "ecosystem": Ecosystem.HARBOR.value,
            "source_kind": SourceKind.HF_DATASET.value,
            "repo": "FineEnvs/sample",
            "revision": VALID_SHA,
            "subpath": "",
            "oci_digests": {},
            "upstream_url": f"https://huggingface.co/datasets/FineEnvs/sample/tree/{VALID_SHA}",
            "license": {
                "spdx": "Apache-2.0",
                "source_url": f"https://huggingface.co/datasets/FineEnvs/sample/tree/{VALID_SHA}",
            },
            "tier": int(StorageTier.FEATURED),
            "imported_at": "2026-12-28T08:00:00Z",
            "alk_version": "0.1.0",
        }
    ).encode("utf-8")

    files = {
        "alk-env.toml": manifest_toml,
        "NOTICE": b"Copyright Upstream Authors\nApache-2.0\n",
        UPSTREAM_LOCK_FILENAME: sidecar,
        "tasks/t1/task.toml": b'[metadata]\nsplit = "train"\n',
        "tasks/t1/instruction.md": b"Fix task 1.\n",
        "tasks/t1/environment/Dockerfile": b"FROM python:3.12-slim\n",
        "tasks/t1/tests/test.sh": b"#!/bin/sh\nexit 0\n",
        "tasks/t2/task.toml": b'[metadata]\nsplit = "test"\n',
        "tasks/t2/instruction.md": b"Fix task 2.\n",
        "tasks/t2/environment/Dockerfile": b"FROM python:3.12-slim\n",
        "tasks/t2/tests/test.sh": b"#!/bin/sh\nexit 0\n",
    }

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for path, data in sorted(files.items()):
            info = tarfile.TarInfo(name=path)
            info.size = len(data)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))

    validated = validate_package(buf.getvalue(), check_blocklist=False)
    assert validated.handle == "upstream"
    assert validated.name == "harbor-sidecar-test"
    assert hashlib.sha256(sidecar).hexdigest()
