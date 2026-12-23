from __future__ import annotations

import io
import json
import tarfile
from types import SimpleNamespace

import pytest

from simulate.models import HostedHarnessReceipt
from simulate.services.hosted_harness import HostedHarnessError, canonical_digest
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.services.hosted_harness_ingestion import ingest_result_receipt
from simulate.tests.test_hosted_harness_input_validation import (
    receipt_channel as receipt_channel,
)


def _archive(files: dict[str, bytes]) -> tarfile.TarFile:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as writer:
        for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            writer.addfile(member, io.BytesIO(data))
    buffer.seek(0)
    return tarfile.open(fileobj=buffer, mode="r:")


def _receipt_file(key: str, **extra) -> tuple[str, bytes]:
    body = {"scenario_key": key, **extra}
    return f"outbound-spool/receipts/{key}.json", json.dumps(body).encode()


@pytest.mark.parametrize(
    "bad",
    [{"reason": "private\x00text"}, {"reason": "half an emoji \ud83d"}],
    ids=["nul", "lone-surrogate"],
)
def test_offline_replay_skips_only_the_receipt_it_cannot_store(monkeypatch, bad):
    names_and_bodies = [
        _receipt_file("a"),
        _receipt_file("b", **bad),
        _receipt_file("c"),
    ]
    archive = _archive(
        dict(names_and_bodies) | {"outbound-spool/manifest.json": b'{"digest":"m"}'}
    )
    ingested, sealed = [], []
    ingestion = "simulate.services.hosted_harness_ingestion"
    monkeypatch.setattr(
        f"{ingestion}.ingest_result_receipt",
        lambda _attempt, receipt, **_kwargs: ingested.append(receipt["scenario_key"]),
    )
    monkeypatch.setattr(
        f"{ingestion}.ingest_manifest",
        lambda *_args, **_kwargs: sealed.append(True),
    )
    gateway = object.__new__(HostedHarnessGateway)

    attempt = SimpleNamespace(id="attempt-1", sandbox_runtime={})

    recovered = gateway._replay_offline_spool(attempt, archive, 1024 * 1024)

    # The bad body is left out, and the replay still reaches the receipt after it
    # and the manifest.
    assert ingested == ["a", "c"]
    assert sealed == [True]
    assert recovered is True


def test_a_later_pass_starts_after_the_receipt_it_skipped(monkeypatch):
    # A chunked replay stops between passes; the skipped receipt is not read again.
    files = dict(
        [
            _receipt_file("a"),
            _receipt_file("b", reason="private\x00text"),
            _receipt_file("c"),
        ]
    ) | {"outbound-spool/manifest.json": b'{"digest":"m"}'}
    ingested, sealed = [], []
    ingestion = "simulate.services.hosted_harness_ingestion"
    monkeypatch.setattr(
        f"{ingestion}.ingest_result_receipt",
        lambda _attempt, receipt, **_kwargs: ingested.append(receipt["scenario_key"]),
    )
    monkeypatch.setattr(
        f"{ingestion}.ingest_manifest",
        lambda *_args, **_kwargs: sealed.append(True),
    )
    gateway = object.__new__(HostedHarnessGateway)
    attempt = SimpleNamespace(id="attempt-1", sandbox_runtime={})

    first = gateway._replay_offline_spool(
        attempt, _archive(files), 1024 * 1024, max_entries=2
    )

    assert first is False
    assert ingested == ["a"]
    assert attempt.sandbox_runtime["offline_spool_cursor"]["last_receipt"] == (
        "outbound-spool/receipts/b.json"
    )

    assert gateway._replay_offline_spool(attempt, _archive(files), 1024 * 1024) is True
    assert ingested == ["a", "c"]
    assert sealed == [True]


@pytest.mark.django_db
def test_a_receipt_whose_signature_does_not_verify_is_not_stored(
    receipt_channel,  # noqa: F811
):
    # Negative control: a stored receipt only proves verification ran if a body
    # changed after signing is refused.
    job, capability, body = receipt_channel
    body["digest"] = canonical_digest(body)
    body["reason"] = "changed after signing"

    with pytest.raises(HostedHarnessError) as error:
        ingest_result_receipt(capability.attempt, body, replay_usage=False)

    assert error.value.code == "digest_mismatch"
    assert not HostedHarnessReceipt.no_workspace_objects.filter(job=job).exists()
