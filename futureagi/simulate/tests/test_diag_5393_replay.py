"""Scratch diagnostic for #5393 (not for merge): record what the unpinned Run replay compares.

Each test fails on purpose with a JSON record, so hosted CI prints, for every
create_selected_harness_run call: whether create_hosted_job was reached, the digest it was
given or computed, the stored digest of the existing row, and how the call returned.
"""

import json

import pytest

from simulate.services import hosted_harness
from simulate.services.canonical_json import canonical_digest
from simulate.services.hosted_harness import create_selected_harness_run
from simulate.tests.test_harness_amend_archive import (  # noqa: F401 - fixture import
    NAMES,
    _archive,
    _key,
    _run_environment,
    _suite,
    storage,
)


def _instrument(monkeypatch, record):
    original_find = hosted_harness.find_replayed_job
    original_create = hosted_harness.create_hosted_job

    def find(organization, payload, **kwargs):
        digest = kwargs.get("request_digest") or canonical_digest(payload)
        existing = hosted_harness.HostedHarnessJob.no_workspace_objects.filter(
            organization=organization, idempotency_key=kwargs.get("idempotency_key")
        ).first()
        record.append(
            {
                "at": "find_replayed_job",
                "digest": digest,
                "stored": getattr(existing, "request_digest", None),
                "metadata_keys": sorted((payload.get("metadata") or {}).keys()),
                "authoring_object_key": (payload.get("metadata") or {}).get(
                    "authoring_object_key"
                ),
            }
        )
        return original_find(organization, payload, **kwargs)

    def create(organization, payload, **kwargs):
        record.append({"at": "create_hosted_job"})
        return original_create(organization, payload, **kwargs)

    monkeypatch.setattr(hosted_harness, "find_replayed_job", find)
    monkeypatch.setattr(hosted_harness, "create_hosted_job", create)


def _call(record, environment, label):
    try:
        job, created = create_selected_harness_run(
            environment, scenario_keys=[_key(NAMES[0])], trials=1, idempotency_key="K"
        )
        record.append({"call": label, "returned": str(job.id), "created": created})
    except Exception as exc:  # noqa: BLE001 - recorded for the diagnostic
        record.append({"call": label, "raised": type(exc).__name__, "msg": str(exc)[:160]})


@pytest.mark.django_db
def test_diag_no_archive_identical_calls(user, workspace, storage, settings, monkeypatch):
    settings.HARNESS_VERSIONING_ENABLED = False
    environment = _run_environment(user, workspace, "diag-no-archive")
    record = [{"storage_keys": sorted(storage.objects)}]
    _instrument(monkeypatch, record)
    _call(record, environment, "first")
    _call(record, environment, "second")
    pytest.fail("DIAG5393 " + json.dumps(record, default=str))


@pytest.mark.django_db
def test_diag_rewrite_between_calls(user, workspace, storage, settings, monkeypatch):
    from simulate.services.hosted_harness_gateway import rewrite_authoring_scenarios

    settings.HARNESS_VERSIONING_ENABLED = False
    environment = _run_environment(user, workspace, "diag-rewrite")
    old_key = environment.payload["metadata"]["authoring_object_key"]
    storage.objects[old_key] = _archive()
    record = [{"storage_keys": sorted(storage.objects)}]
    _instrument(monkeypatch, record)
    _call(record, environment, "first")
    _call(record, environment, "second")
    rewrite_authoring_scenarios(
        environment, _suite(explain_pin={"background_noise": "street"})
    )
    environment.refresh_from_db()
    record.append(
        {"after_rewrite_key": environment.payload["metadata"].get("authoring_object_key")}
    )
    _call(record, environment, "third")
    pytest.fail("DIAG5393 " + json.dumps(record, default=str))
