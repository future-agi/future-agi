"""Regression tests ensuring held-back stamps do not overwrite non-mapping metadata."""

from __future__ import annotations

import uuid

import pytest
from django.utils import timezone

from simulate.models import HostedHarnessJob
from simulate.models.harness_versioning import HarnessSuiteVersion
from simulate.selectors.held_back import HELD_BACK_METADATA_KEY
from simulate.services import harness_verify
from simulate.services.hosted_harness import HostedHarnessError


def _make_environment(organization, workspace, *, payload):
    env = HostedHarnessJob.no_workspace_objects.create(
        run_id=uuid.uuid4(),
        idempotency_key=f"hb-meta-{uuid.uuid4().hex[:12]}",
        request_digest="a" * 64,
        schema_version="futureagi.harness-job.v1",
        seed=1,
        scenario_count=3,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now(),
        organization=organization,
        workspace=workspace,
        payload=payload,
    )
    suite_v = HarnessSuiteVersion.objects.create(
        job=env,
        organization=organization,
        workspace=workspace,
        version_number=1,
        archive_size=0,
        documents={},
    )
    HostedHarnessJob.no_workspace_objects.filter(id=env.id).update(
        suite_version=suite_v
    )
    env.refresh_from_db()
    return env


@pytest.mark.django_db
@pytest.mark.parametrize(
    "bad_payload",
    [
        {"metadata": "non-mapping-metadata"},
        {"metadata": ["list-metadata"]},
        {"metadata": 42},
        ["non-mapping-payload"],
        "scalar-payload",
    ],
)
def test_held_back_stamp_refuses_non_mapping_metadata_and_leaves_row_untouched(
    organization, workspace, monkeypatch, bad_payload
):
    env = _make_environment(organization, workspace, payload=bad_payload)
    monkeypatch.setattr(harness_verify, "_suite_keys", lambda _sid: ["s1", "s2", "s3"])

    with pytest.raises(HostedHarnessError) as exc_info:
        harness_verify.read_held_back(env)

    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "invalid_environment_metadata"

    reloaded = HostedHarnessJob.no_workspace_objects.get(id=env.id)
    assert reloaded.payload == bad_payload


@pytest.mark.django_db
@pytest.mark.parametrize("empty_payload", [{}, {"metadata": None}])
def test_held_back_stamp_still_initializes_empty_or_null_metadata(
    organization, workspace, monkeypatch, empty_payload
):
    env = _make_environment(organization, workspace, payload=empty_payload)
    monkeypatch.setattr(harness_verify, "_suite_keys", lambda _sid: ["s1", "s2", "s3"])

    chosen = harness_verify.ensure_held_back(env)

    assert chosen is not None
    reloaded = HostedHarnessJob.no_workspace_objects.get(id=env.id)
    assert isinstance(reloaded.payload, dict)
    assert isinstance(reloaded.payload.get("metadata"), dict)
    assert HELD_BACK_METADATA_KEY in reloaded.payload["metadata"]
