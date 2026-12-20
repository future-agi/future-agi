"""A chat sandbox's processes get the authoring duration derived for the provider's
lifetime limit, as the guest does, whether or not the operator set the variable."""

from __future__ import annotations

import contextlib
import json
import uuid
from types import SimpleNamespace

import pytest

from simulate.models import HostedHarnessAttempt
from simulate.services.hosted_harness import create_hosted_job, register_attempt
from simulate.services.hosted_harness_gateway import (
    HostedHarnessGateway,
    _authoring_duration_export,
)
from simulate.tests.hosted_job_payloads import hosted_job_payload as _payload
from simulate.tests.test_hosted_harness_gateway import (
    _Daytona,
    _Filesystem,
    _unbound_job,
)

_GATEWAY = "simulate.services.hosted_harness_gateway"
_NAME = "ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS"
# Below the runtime's own 55-minute default, as a derived value for a short provider limit.
_DERIVED = 1710


def test_the_export_is_the_derived_setting(settings):
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = _DERIVED
    assert _authoring_duration_export() == str(_DERIVED)


@pytest.mark.django_db
def test_chat_beside_a_run_carries_the_derived_duration(
    organization, settings, monkeypatch
):
    from simulate.services.hosted_harness_conversation import ensure_conversation

    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = _DERIVED
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="chat-duration"
    )
    attempt = register_attempt(
        job.id, endpoint_base_url="https://platform.example"
    ).attempt
    attempt.provider_ref = "sandbox-1"
    attempt.state = HostedHarnessAttempt.State.RUNNING
    attempt.save()
    job.refresh_from_db()
    conversation = ensure_conversation(job)
    client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    # The operator never set the variable, and a raw copy must not win over the derived one.
    monkeypatch.setattr(
        f"{_GATEWAY}._platform_simulator_material",
        lambda: {"ALK_HARNESS_MODEL": "gemini-3.7-flash", _NAME: "3600"},
    )

    gateway.ensure_conversation_runtime(
        job,
        conversation=conversation,
        endpoint_base_url="https://platform.example",
    )

    env = client.sandbox.process.session_request.env
    assert env[_NAME] == str(_DERIVED)


@pytest.mark.parametrize("operator_copy", [{}, {_NAME: "3600"}])
def test_a_chat_sandbox_of_its_own_carries_the_derived_duration(
    settings, monkeypatch, operator_copy
):
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = _DERIVED
    job = _unbound_job()
    client = _Daytona()
    client.sandbox.fs = _Filesystem()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    monkeypatch.setattr(
        "simulate.services.harness_reviewed_builds.has_chat_sources", lambda _job: False
    )
    monkeypatch.setattr(f"{_GATEWAY}.load_workspace_archive", lambda _c: None)
    monkeypatch.setattr(f"{_GATEWAY}.chat_workspace_for", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        f"{_GATEWAY}.HostedSourceAcquirer.acquire", lambda *_: (b"source", None)
    )
    monkeypatch.setattr(
        f"{_GATEWAY}.issue_conversation_capability",
        lambda *_a, **_k: SimpleNamespace(
            document={"conversation": "x"}, lease="lease"
        ),
    )
    monkeypatch.setattr(
        f"{_GATEWAY}._platform_simulator_material",
        lambda: {"ALK_HARNESS_MODEL": "gemini-3.7-flash", **operator_copy},
    )
    monkeypatch.setattr(f"{_GATEWAY}._alk_source_overlay", lambda: None)
    monkeypatch.setattr(
        f"{_GATEWAY}.get_waiting_slot_enqueued_at", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        f"{_GATEWAY}.acquire_platform_slot",
        lambda *_a, **_k: SimpleNamespace(id=uuid.uuid4()),
    )
    monkeypatch.setattr(
        f"{_GATEWAY}.slot_lease_heartbeat",
        lambda *_a, **_k: contextlib.nullcontext(),
    )
    monkeypatch.setattr(f"{_GATEWAY}.activate_slot", lambda *_a, **_k: None)
    monkeypatch.setattr(f"{_GATEWAY}.release_slot", lambda *_a, **_k: None)
    monkeypatch.setattr(
        f"{_GATEWAY}._mint_ephemeral_sandbox_key", lambda env, **_k: (env, None)
    )
    monkeypatch.setattr(f"{_GATEWAY}.record_runtime_started", lambda _c: None)
    monkeypatch.setattr(
        f"{_GATEWAY}.HostedHarnessGateway._start_still_holds_lease",
        staticmethod(lambda *_a, **_k: True),
    )
    monkeypatch.setattr(
        "simulate.services.evidence_drafts.sandbox_evidence", lambda _c: None
    )

    lease = gateway._start_chat_sandbox(
        job,
        conversation=SimpleNamespace(id=uuid.uuid4(), job_id=job.id),
        endpoint_base_url="https://platform.example.com",
    )

    assert lease == "lease"
    assert json.loads(client.sandbox.fs.uploads["/work/job.json"])
    env = client.sandbox.process.session_request.env
    assert env["ALK_HARNESS_MODEL"] == "gemini-3.7-flash"
    assert env[_NAME] == str(_DERIVED)
