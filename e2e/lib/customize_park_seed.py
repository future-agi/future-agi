"""Seed stateful harness customization-park and design-proposal E2E flows.

``e2e/lib/customize-park-seed.ts`` packs this script (together with the golden
``alk_propose_design_event.v1.json`` fixture) into an executable Python zip,
copies it into the stack's backend container, and runs it there. The operation
is selected by ``SEED_OPERATION``:

``park``
    Creates an org-owned ready environment & suite release, starts a
    customization copy through ``customization_payload`` + ``create_hosted_job``,
    registers an attempt, ingests a ``question_requested`` + ``turn_completed``
    pair (setting ``closed_reason``), and calls ``park_customization`` while
    leaving ``attempt.cleanup_verified_at = NULL``.
``cleanup_verified``
    Marks the parked attempt's ``cleanup_verified_at = now()``, matching what
    sandbox cleanup records once the exited sandbox is verified gone.
``reemit_question``
    Ingests ``question_requested`` with the same ``message_id`` through
    ``ingest_conversation_events``, standing in for ALK re-asking after Continue.
    Refuses to overwrite a live worker's ``STARTING`` lease.
``design``
    Creates a scratch design job via ``create_hosted_job`` + ``register_attempt``
    + ``ensure_conversation`` and ingests the golden >16 KiB / >1k-char
    ``alk_propose_design_event.v1.json`` payload.
``fail_design``
    Ends the seeded design job as ``FAILED`` with ``failure.code = 'design_unfinished'``
    through ``fail_lost_attempt`` + ``record_cleanup`` (never raw SQL).

Prints one JSON line.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import tarfile
import uuid
import zipfile
from datetime import UTC, datetime
from pathlib import Path

PARK_QUESTION_OPTIONS = [
    "Yes, require supervisor approval",
    "No, allow self-service refunds",
]


def _bootstrap_django() -> None:
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
    import django

    django.setup()


def _targz(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for name, content in sorted(files.items()):
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def _ingest_events(conversation, *events) -> None:
    from simulate.models import HostedHarnessAttempt, HostedHarnessConversationLease
    from simulate.services.hosted_harness import canonical_digest
    from simulate.services.hosted_harness_conversation import (
        ingest_conversation_events,
        issue_conversation_capability,
    )

    conversation.refresh_from_db()
    existing_lease = (
        HostedHarnessConversationLease.no_workspace_objects.filter(
            conversation=conversation,
            state__in=[
                HostedHarnessConversationLease.State.ACTIVE,
                HostedHarnessConversationLease.State.STARTING,
            ],
        )
        .order_by("-created_at")
        .first()
    )
    if existing_lease is None:
        attempt = (
            HostedHarnessAttempt.no_workspace_objects.filter(job_id=conversation.job_id)
            .order_by("-attempt_number")
            .first()
        )
        issue_conversation_capability(
            conversation,
            endpoint_base_url="https://e2e.local",
            provider_ref=(
                attempt.provider_ref
                if attempt and attempt.provider_ref
                else f"e2e-sb-{conversation.id}"
            ),
            attempt=attempt,
            ttl_seconds=3600,
        )
    elif existing_lease.state == HostedHarnessConversationLease.State.STARTING:
        raise RuntimeError(
            f"Refusing to clobber STARTING lease {existing_lease.id} on "
            f"conversation {conversation.id}"
        )

    signed = []
    for sequence, (kind, payload, message_id) in enumerate(
        events, conversation.event_acked_through + 1
    ):
        event = {
            "schema_version": "futureagi.harness-conversation-event.v1",
            "event_id": f"e2e-ce-{conversation.id}-{sequence}",
            "conversation_id": str(conversation.id),
            "sequence": sequence,
            "kind": kind,
            "message_id": message_id,
            "stage": "authoring",
            "invocation_id": "e2e-turn-1",
            "function_call_id": None,
            "emitted_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "payload": payload,
        }
        event["digest"] = canonical_digest(event)
        signed.append(event)
    ingest_conversation_events(
        conversation,
        acknowledged_through=conversation.command_acked_through,
        events=signed,
    )


def _load_golden_propose_design() -> dict:
    override = os.environ.get("SEED_FIXTURE_PATH")
    if override:
        return json.loads(Path(override).read_text(encoding="utf-8"))
    here = Path(__file__).resolve()
    # When packed by customize-park-seed.ts into an executable zip, __file__ is
    # `<archive>.py/__main__.py`, so `here.parent` is the zip file itself.
    if here.parent.is_file() and zipfile.is_zipfile(here.parent):
        with zipfile.ZipFile(here.parent, "r") as zf:
            return json.loads(
                zf.read("alk_propose_design_event.v1.json").decode("utf-8")
            )
    repo_fixture = (
        here.parents[2]
        / "futureagi"
        / "simulate"
        / "tests"
        / "fixtures"
        / "alk_propose_design_event.v1.json"
    )
    return json.loads(repo_fixture.read_text(encoding="utf-8"))


def _sha256_digest(tag: str) -> str:
    return "sha256:" + hashlib.sha256(tag.encode("utf-8")).hexdigest()


def op_park() -> dict:
    from accounts.models import Organization
    from accounts.models.workspace import Workspace
    from simulate.models import (
        HarnessEnvironmentRelease,
        HarnessSuiteRelease,
    )
    from simulate.services import harness_releases
    from simulate.services.hosted_harness import create_hosted_job, register_attempt
    from simulate.services.hosted_harness_conversation import ensure_conversation

    organization = Organization.objects.get(id=os.environ["SEED_ORG_ID"])
    workspace = Workspace.objects.get(id=os.environ["SEED_WORKSPACE_ID"])
    suffix = os.environ["SEED_SUFFIX"]
    slug = re.sub(r"[^a-z0-9_]", "_", suffix.lower())
    prompt = os.environ.get(
        "SEED_PROMPT",
        f"Should refunds over $500 require supervisor sign-off ({suffix})?",
    )

    env_release = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=organization,
        digest=_sha256_digest(f"e2e-env-{suffix}"),
        name=f"retail_{slug}",
        object_key=f"releases/e2e-retail-{suffix}",
        manifest={},
        tools=[
            {
                "name": "get_order",
                "description": "Retrieve order details by order_id",
                "parameters": {"type": "object", "properties": {}},
            },
            {
                "name": "issue_refund",
                "description": "Issue a customer refund",
                "parameters": {"type": "object", "properties": {}},
            },
        ],
        policy={
            "rules": [
                {
                    "id": "verify_first",
                    "text": "Verify the customer before discussing an order.",
                    "class": "agent_policy",
                }
            ]
        },
    )
    suite_release = HarnessSuiteRelease.no_workspace_objects.create(
        organization=organization,
        digest=_sha256_digest(f"e2e-suite-{suffix}"),
        name=f"retail_base_{slug}",
        environment=env_release,
        object_key=f"releases/e2e-retail-base-{suffix}",
        manifest={"scenarios": []},
        personas=[],
    )

    idem_key = f"e2e-customize-park-{suffix}"
    payload = harness_releases.customization_payload(
        organization,
        suite=suite_release,
        name=f"Retail copy {suffix}",
        change="Refunds over $500 need a supervisor",
        idempotency_key=idem_key,
        workspace_id=workspace.id,
    )
    job, _ = create_hosted_job(
        organization,
        payload,
        idempotency_key=idem_key,
        workspace=workspace,
    )
    attempt = register_attempt(
        job.id,
        endpoint_base_url="https://e2e.local",
        provider_ref=f"e2e-customize-sb-{suffix}",
    ).attempt
    conversation = ensure_conversation(job)
    question_id = str(uuid.uuid4())
    _ingest_events(
        conversation,
        (
            "question_requested",
            {"prompt": prompt, "options": PARK_QUESTION_OPTIONS},
            question_id,
        ),
        ("turn_completed", {"outcome": "success"}, None),
    )
    harness_releases.park_customization(
        job, _targz({"design.json": b'{"name": "retail_copy"}'})
    )
    return {
        "jobId": str(job.id),
        "questionId": question_id,
        "attemptId": str(attempt.id),
        "prompt": prompt,
    }


def op_cleanup_verified() -> dict:
    from django.utils import timezone
    from simulate.models import HostedHarnessAttempt

    attempt_id = os.environ["SEED_ATTEMPT_ID"]
    updated = HostedHarnessAttempt.no_workspace_objects.filter(id=attempt_id).update(
        cleanup_verified_at=timezone.now()
    )
    if updated != 1:
        raise SystemExit(
            f"customize_park_seed cleanup_verified: attempt {attempt_id} not found"
        )
    return {"attemptId": attempt_id, "cleanupVerified": True}


def op_reemit_question() -> dict:
    from simulate.models import HostedHarnessJob
    from simulate.services.hosted_harness_conversation import ensure_conversation

    job_id = os.environ["SEED_JOB_ID"]
    question_id = os.environ["SEED_QUESTION_ID"]
    prompt = os.environ["SEED_PROMPT"]
    job = HostedHarnessJob.no_workspace_objects.get(id=job_id)
    conversation = ensure_conversation(job)
    _ingest_events(
        conversation,
        (
            "question_requested",
            {"prompt": prompt, "options": PARK_QUESTION_OPTIONS},
            question_id,
        ),
    )
    return {"jobId": job_id, "questionId": question_id}


def op_design() -> dict:
    from accounts.models import Organization
    from accounts.models.workspace import Workspace
    from simulate.models import HostedHarnessJob
    from simulate.services.hosted_harness import create_hosted_job, register_attempt
    from simulate.services.hosted_harness_conversation import ensure_conversation

    organization = Organization.objects.get(id=os.environ["SEED_ORG_ID"])
    workspace = Workspace.objects.get(id=os.environ["SEED_WORKSPACE_ID"])
    suffix = os.environ["SEED_SUFFIX"]
    slug = re.sub(r"[^a-z0-9_]", "_", suffix.lower())
    fixture = _load_golden_propose_design()
    event_payload = fixture["payload"]
    proposal = event_payload["design_proposal"]

    job_payload = {
        "schema_version": "futureagi.harness-job.v1",
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        },
        "agent": {"connector": "hosted_agent", "config": {}, "secret_refs": {}},
        "scenario_count": 3,
        "seed": 7,
        "runtime": {
            "isolation": "dedicated_vm",
            "cpu_units": 2,
            "memory_mb": 4096,
            "parallelism": 1,
            "concurrency_weight": 1,
            "max_duration_seconds": 600,
            "network_policy": "live",
        },
        "security": {
            "untrusted_source": True,
            "read_only_source": True,
            "allow_privileged": False,
            "allow_host_runtime_control": False,
            "allowed_egress_domains": ["agent.example.com"],
        },
        "retry": {
            "max_infrastructure_attempts": 2,
            "initial_backoff_seconds": 1,
            "max_backoff_seconds": 15,
            "retryable_domains": ["infrastructure", "connectivity"],
        },
        "artifacts": {
            "level": "full",
            "retention_days": 30,
            "allow_bundle_download": False,
            "max_artifact_bytes": 1024,
        },
        "metadata": {
            "name": f"Retail returns desk {suffix}",
            "design": {
                "kind": "scratch",
                "name": f"retail_returns_{slug}",
                "requirements": proposal["one_liner"],
                "modality": proposal.get("modality") or "chat",
            },
        },
    }
    job, _ = create_hosted_job(
        organization,
        job_payload,
        idempotency_key=f"e2e-design-proposal-{suffix}",
        workspace=workspace,
    )
    attempt = register_attempt(
        job.id,
        endpoint_base_url="https://e2e.local",
        provider_ref=f"e2e-design-sb-{suffix}",
    ).attempt
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        name=f"Retail returns desk {suffix}",
        state=HostedHarnessJob.State.RUNNING,
        current_stage="authoring",
    )
    job.refresh_from_db()
    conversation = ensure_conversation(job)
    message_id = str(uuid.uuid4())
    _ingest_events(
        conversation,
        (fixture["kind"], event_payload, message_id),
    )

    tools = proposal["tools"]

    def short_name(item: str) -> str:
        return str(item).split("(", 1)[0].strip()

    encoded = json.dumps(event_payload, separators=(",", ":")).encode("utf-8")
    return {
        "jobId": str(job.id),
        "attemptId": str(attempt.id),
        "messageId": message_id,
        "firstTool": short_name(tools[0]),
        "lastTool": short_name(tools[-1]),
        "promptLength": len(event_payload["prompt"]),
        "payloadBytes": len(encoded),
    }


def op_fail_design() -> dict:
    from simulate.models import HostedHarnessAttempt
    from simulate.services.hosted_harness import fail_lost_attempt, record_cleanup

    attempt_id = os.environ["SEED_ATTEMPT_ID"]
    attempt = HostedHarnessAttempt.no_workspace_objects.get(id=attempt_id)
    fail_lost_attempt(
        attempt,
        {
            "code": "design_unfinished",
            "message": "This design stopped before it was finished.",
        },
    )
    attempt.save(
        update_fields=["terminal_stage", "terminal_failure", "state", "updated_at"]
    )
    job = record_cleanup(
        attempt.id,
        provider_ref=attempt.provider_ref,
        verified_absent=True,
    )
    return {"jobId": str(job.id), "state": job.state, "failure": job.failure}


OPERATIONS = {
    "park": op_park,
    "cleanup_verified": op_cleanup_verified,
    "reemit_question": op_reemit_question,
    "design": op_design,
    "fail_design": op_fail_design,
}


def main() -> None:
    _bootstrap_django()
    operation = os.environ["SEED_OPERATION"]
    if operation not in OPERATIONS:
        raise SystemExit(f"Unknown SEED_OPERATION: {operation!r}")
    print(json.dumps(OPERATIONS[operation]()))


if __name__ == "__main__":
    main()
