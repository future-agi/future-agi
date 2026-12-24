"""Stateful harness state-machine invariants, total (kind × state × action) matrix,
and golden ALK → Platform payload replays.

Guards against regressions of the stateful-harness defects fixed in #14614:
1. Single-source ``still_stopping_error`` helper + AST guard forbidding raw literals.
2. Total ``(job_kind × state × action)`` DRF + Postgres matrix across the 5 HTTP
   API actions (105 cells: 95 reachable + 10 documented unreachable) with DB-immutability,
   no-stranded-queued-message, and retryable-409 invariants.
3. Dedicated ``reopen_question`` lifecycle test on active leases vs released
   terminal-job leases.
4. Golden ALK payload replays (``propose_design`` card >16 KiB / >1k prompt on
   design/customization + negative control on build, ``BundleAuthorError``
   attribution, and deterministic frozen-clock 60m ± 1s crash-loop cap).
"""

from __future__ import annotations

import ast
import importlib.util
import json
import uuid
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from itertools import product
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, cast

import pytest
from django.utils import timezone

from simulate.models import (
    HarnessEnvironmentRelease,
    HarnessSuiteRelease,
    HostedHarnessAttempt,
    HostedHarnessConversation,
    HostedHarnessConversationLease,
    HostedHarnessConversationMessage,
    HostedHarnessJob,
)
from simulate.services import (
    harness_build_questions,
    harness_failure_attribution,
    harness_releases,
)
from simulate.services.harness_failure_attribution import (
    Attribution,
    GuestFailureRecord,
    public_failure_for_dict,
)
from simulate.services.hosted_harness import (
    HostedHarnessError,
    canonical_digest,
    create_hosted_job,
    register_attempt,
    still_stopping_error,
)
from simulate.services.hosted_harness_conversation import (
    RUNTIME_GIVE_UP_CAP_SECONDS,
    ensure_conversation,
    ingest_conversation_events,
    issue_conversation_capability,
    recover_stalled_conversations,
    serialize_conversation,
)
from simulate.services.hosted_harness_gateway import _apply_failure_attribution

SIMULATE_DIR = Path(__file__).resolve().parents[1]
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"

CUSTOMIZE_URL = "/simulate/api/harness-releases/customize/"
TERMINAL_STATES = frozenset(
    {
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.CANCELED,
    }
)
PARKED_OR_TERMINAL = TERMINAL_STATES | frozenset({HostedHarnessJob.State.PARKED})

KINDS = ("build", "design", "customization")
STATES = (
    "QUEUED",
    "RUNNING",
    "PARKED",
    "FAILED",
    "COMPLETED",
    "CANCELED",
    "STOPPING_WORKFLOW",
)
ACTIONS = (
    "serialize",
    "send_message",
    "continue_customization",
    "retry",
    "cancel",
)

# Outcome = (http_status, error_code | None, retryable | None)
Outcome = tuple[int, str | None, bool | None]

UNREACHABLE: dict[tuple[str, str, str], str] = {
    ("design", state, action): (
        "Design jobs never enter PARKED (only park_customization and "
        "park_build_for_input set PARKED; timed-out designs end FAILED "
        "with design_waiting / design_unfinished)."
    )
    for state in ("PARKED", "STOPPING_WORKFLOW")
    for action in ACTIONS
}

# Expected metadata.customization_can_continue per state for customization jobs
# (explicit oracle independent of continuable_customization()).
EXPECTED_CUSTOMIZATION_CAN_CONTINUE: dict[str, bool] = {
    "QUEUED": False,
    "RUNNING": False,
    "PARKED": True,
    "STOPPING_WORKFLOW": True,
    "FAILED": False,
    "COMPLETED": False,
    "CANCELED": False,
}

# Verified oracle across every reachable (kind, state, action) HTTP cell.
# retryable is strictly tri-state: True/False when the response JSON explicitly
# carries "retryable" (HostedHarnessError.as_dict), and None when the response
# envelope omits it (build_error_envelope, DRF detail 404, or 2xx responses).
EXPECTED: dict[tuple[str, str, str], Outcome] = {
    # --- build -----------------------------------------------------------------
    ("build", "QUEUED", "serialize"): (200, None, None),
    ("build", "QUEUED", "send_message"): (202, None, None),
    ("build", "QUEUED", "continue_customization"): (404, "not_found", None),
    ("build", "QUEUED", "retry"): (409, "build_retry_not_failed", False),
    ("build", "QUEUED", "cancel"): (200, None, None),
    ("build", "RUNNING", "serialize"): (200, None, None),
    ("build", "RUNNING", "send_message"): (202, None, None),
    ("build", "RUNNING", "continue_customization"): (404, "not_found", None),
    ("build", "RUNNING", "retry"): (409, "build_retry_not_failed", False),
    ("build", "RUNNING", "cancel"): (200, None, None),
    ("build", "PARKED", "serialize"): (200, None, None),
    ("build", "PARKED", "send_message"): (202, None, None),
    ("build", "PARKED", "continue_customization"): (404, "not_found", None),
    ("build", "PARKED", "retry"): (409, "build_retry_not_failed", False),
    ("build", "PARKED", "cancel"): (200, None, None),
    ("build", "FAILED", "serialize"): (200, None, None),
    # Regular environment builds in FAILED/CANCELED still permit post-build chat
    # wakes (harness_provider.py:7297-7313 schedules a conversation runtime),
    # unlike design/customization jobs which have no standalone chat runtime.
    ("build", "FAILED", "send_message"): (202, None, None),
    ("build", "FAILED", "continue_customization"): (404, "not_found", None),
    ("build", "FAILED", "retry"): (202, None, None),
    ("build", "FAILED", "cancel"): (200, None, None),
    ("build", "COMPLETED", "serialize"): (200, None, None),
    ("build", "COMPLETED", "send_message"): (
        409,
        "conversation_workspace_not_ready",
        False,
    ),
    ("build", "COMPLETED", "continue_customization"): (404, "not_found", None),
    ("build", "COMPLETED", "retry"): (409, "build_retry_not_failed", False),
    ("build", "COMPLETED", "cancel"): (200, None, None),
    ("build", "CANCELED", "serialize"): (200, None, None),
    # See FAILED comment above: post-build conversation runtime wake on regular builds.
    ("build", "CANCELED", "send_message"): (202, None, None),
    ("build", "CANCELED", "continue_customization"): (404, "not_found", None),
    ("build", "CANCELED", "retry"): (409, "build_retry_not_failed", False),
    ("build", "CANCELED", "cancel"): (200, None, None),
    ("build", "STOPPING_WORKFLOW", "serialize"): (200, None, None),
    ("build", "STOPPING_WORKFLOW", "send_message"): (202, None, None),
    ("build", "STOPPING_WORKFLOW", "continue_customization"): (404, "not_found", None),
    ("build", "STOPPING_WORKFLOW", "retry"): (409, "build_still_stopping", True),
    ("build", "STOPPING_WORKFLOW", "cancel"): (200, None, None),
    # --- design ----------------------------------------------------------------
    ("design", "QUEUED", "serialize"): (200, None, None),
    ("design", "QUEUED", "send_message"): (202, None, None),
    ("design", "QUEUED", "continue_customization"): (404, "not_found", None),
    ("design", "QUEUED", "retry"): (404, None, None),
    ("design", "QUEUED", "cancel"): (200, None, None),
    ("design", "RUNNING", "serialize"): (200, None, None),
    ("design", "RUNNING", "send_message"): (202, None, None),
    ("design", "RUNNING", "continue_customization"): (404, "not_found", None),
    ("design", "RUNNING", "retry"): (404, None, None),
    ("design", "RUNNING", "cancel"): (200, None, None),
    ("design", "FAILED", "serialize"): (200, None, None),
    ("design", "FAILED", "send_message"): (409, "conversation_closed", None),
    ("design", "FAILED", "continue_customization"): (404, "not_found", None),
    ("design", "FAILED", "retry"): (404, None, None),
    ("design", "FAILED", "cancel"): (200, None, None),
    ("design", "COMPLETED", "serialize"): (200, None, None),
    ("design", "COMPLETED", "send_message"): (409, "conversation_closed", None),
    ("design", "COMPLETED", "continue_customization"): (404, "not_found", None),
    ("design", "COMPLETED", "retry"): (404, None, None),
    ("design", "COMPLETED", "cancel"): (200, None, None),
    ("design", "CANCELED", "serialize"): (200, None, None),
    ("design", "CANCELED", "send_message"): (409, "conversation_closed", None),
    ("design", "CANCELED", "continue_customization"): (404, "not_found", None),
    ("design", "CANCELED", "retry"): (404, None, None),
    ("design", "CANCELED", "cancel"): (200, None, None),
    # --- customization ---------------------------------------------------------
    ("customization", "QUEUED", "serialize"): (200, None, None),
    ("customization", "QUEUED", "send_message"): (202, None, None),
    ("customization", "QUEUED", "continue_customization"): (202, None, None),
    ("customization", "QUEUED", "retry"): (409, "build_retry_not_failed", False),
    ("customization", "QUEUED", "cancel"): (200, None, None),
    ("customization", "RUNNING", "serialize"): (200, None, None),
    ("customization", "RUNNING", "send_message"): (202, None, None),
    ("customization", "RUNNING", "continue_customization"): (202, None, None),
    ("customization", "RUNNING", "retry"): (409, "build_retry_not_failed", False),
    ("customization", "RUNNING", "cancel"): (200, None, None),
    ("customization", "PARKED", "serialize"): (200, None, None),
    ("customization", "PARKED", "send_message"): (409, "conversation_closed", None),
    ("customization", "PARKED", "continue_customization"): (202, None, None),
    ("customization", "PARKED", "retry"): (409, "build_retry_not_failed", False),
    ("customization", "PARKED", "cancel"): (200, None, None),
    ("customization", "FAILED", "serialize"): (200, None, None),
    ("customization", "FAILED", "send_message"): (409, "conversation_closed", None),
    ("customization", "FAILED", "continue_customization"): (
        409,
        "customization_not_parked",
        False,
    ),
    ("customization", "FAILED", "retry"): (202, None, None),
    ("customization", "FAILED", "cancel"): (200, None, None),
    ("customization", "COMPLETED", "serialize"): (200, None, None),
    ("customization", "COMPLETED", "send_message"): (409, "conversation_closed", None),
    ("customization", "COMPLETED", "continue_customization"): (
        409,
        "customization_not_parked",
        False,
    ),
    ("customization", "COMPLETED", "retry"): (409, "build_retry_not_failed", False),
    ("customization", "COMPLETED", "cancel"): (200, None, None),
    ("customization", "CANCELED", "serialize"): (200, None, None),
    ("customization", "CANCELED", "send_message"): (409, "conversation_closed", None),
    ("customization", "CANCELED", "continue_customization"): (
        409,
        "customization_not_parked",
        False,
    ),
    ("customization", "CANCELED", "retry"): (409, "build_retry_not_failed", False),
    ("customization", "CANCELED", "cancel"): (200, None, None),
    ("customization", "STOPPING_WORKFLOW", "serialize"): (200, None, None),
    ("customization", "STOPPING_WORKFLOW", "send_message"): (
        409,
        "conversation_closed",
        None,
    ),
    ("customization", "STOPPING_WORKFLOW", "continue_customization"): (
        409,
        "customization_still_stopping",
        True,
    ),
    ("customization", "STOPPING_WORKFLOW", "retry"): (
        409,
        "build_retry_not_failed",
        False,
    ),
    ("customization", "STOPPING_WORKFLOW", "cancel"): (200, None, None),
}


# ---------------------------------------------------------------------------
# Section A: AST invariant & single-source still_stopping_error contract
# ---------------------------------------------------------------------------


def _const_str(node: ast.AST) -> str | None:
    """Fold constant strings, string ``+`` concatenations, and constant f-strings."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _const_str(node.left), _const_str(node.right)
        if left is not None and right is not None:
            return left + right
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            elif isinstance(value, ast.FormattedValue) and value.format_spec is None:
                folded = _const_str(value.value)
                if folded is None:
                    return None
                parts.append(folded)
            else:
                return None
        return "".join(parts)
    return None


def test_no_raw_still_stopping_literals_in_services_or_views():
    """Scan ``simulate/services/`` and ``simulate/views/`` for exact string
    constants, constant ``+`` concatenations, or constant f-strings evaluating to
    ``"build_still_stopping"`` or ``"customization_still_stopping"``. Callers
    must use ``still_stopping_error(kind, message)`` (which builds the code from
    a dynamic ``kind`` parameter) so ``status_code=409, retryable=True`` cannot
    drift."""
    forbidden = {"build_still_stopping", "customization_still_stopping"}
    offenders: list[str] = []
    for folder in (SIMULATE_DIR / "services", SIMULATE_DIR / "views"):
        for py_file in sorted(folder.rglob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                folded = _const_str(node)
                if folded in forbidden:
                    rel = py_file.relative_to(SIMULATE_DIR.parent)
                    lineno = getattr(node, "lineno", 0)
                    offenders.append(f"{rel}:{lineno}: {folded!r}")
    assert not offenders, (
        "Found raw *_still_stopping string literal(s) outside still_stopping_error(); "
        "use simulate.services.hosted_harness.still_stopping_error(kind, message) instead:\n"
        + "\n".join(offenders)
    )


@pytest.mark.parametrize("kind", ["build", "customization"])
def test_still_stopping_error_helper_contract(kind):
    err = still_stopping_error(kind, "Try again in a moment.")
    assert isinstance(err, HostedHarnessError)
    assert err.status_code == 409
    assert err.retryable is True
    assert err.code == f"{kind}_still_stopping"
    assert err.as_dict() == {
        "error": f"{kind}_still_stopping",
        "message": "Try again in a moment.",
        "retryable": True,
    }


def test_matrix_is_total():
    all_cells = set(product(KINDS, STATES, ACTIONS))
    expected_keys = set(EXPECTED.keys())
    unreachable_keys = set(UNREACHABLE.keys())
    assert expected_keys.isdisjoint(unreachable_keys), (
        f"Cells in both EXPECTED and UNREACHABLE: {expected_keys & unreachable_keys}"
    )
    assert expected_keys | unreachable_keys == all_cells, (
        f"Missing cells: {all_cells - (expected_keys | unreachable_keys)}; "
        f"Extra cells: {(expected_keys | unreachable_keys) - all_cells}"
    )


# ---------------------------------------------------------------------------
# Self-contained helpers for building real jobs, attempts, and signed events
# ---------------------------------------------------------------------------


@lru_cache(maxsize=1)
def _seed_module() -> ModuleType:
    seed_path = SIMULATE_DIR.parents[1] / "e2e" / "lib" / "customize_park_seed.py"
    spec = importlib.util.spec_from_file_location("customize_park_seed", seed_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _build_job_payload() -> dict[str, Any]:
    return {
        "schema_version": "futureagi.harness-job.v1",
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        },
        "agent": {"connector": "vapi", "config": {}, "secret_refs": {}},
        "scenario_count": 1,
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
        "metadata": {},
    }


def _register_job_attempt(job: HostedHarnessJob) -> HostedHarnessAttempt:
    register_attempt(
        job.id,
        endpoint_base_url="https://platform.example",
        provider_ref=f"sandbox-{job.id}",
    )
    job.refresh_from_db()
    return HostedHarnessAttempt.no_workspace_objects.get(
        job=job, attempt_number=job.current_attempt_number
    )


def _checkpoint_bytes() -> bytes:
    return bytes(_seed_module()._targz({"design.json": b'{"name": "retail_copy"}'}))


def _ingest_events(conversation: HostedHarnessConversation, *events) -> None:
    _seed_module()._ingest_events(conversation, *events)


def _sign_events(
    conversation: HostedHarnessConversation, *events
) -> list[dict[str, Any]]:
    conversation.refresh_from_db()
    signed: list[dict[str, Any]] = []
    for sequence, (kind, payload, message_id) in enumerate(
        events, conversation.event_acked_through + 1
    ):
        event: dict[str, Any] = {
            "schema_version": "futureagi.harness-conversation-event.v1",
            "event_id": f"matrix-ce-{conversation.id}-{sequence}",
            "conversation_id": str(conversation.id),
            "sequence": sequence,
            "kind": kind,
            "message_id": message_id,
            "stage": "authoring",
            "invocation_id": "turn-matrix-1",
            "function_call_id": None,
            "emitted_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "payload": payload,
        }
        event["digest"] = canonical_digest(event)
        signed.append(event)
    return signed


def _snapshot_job(job_id) -> dict[str, Any]:
    row = (
        HostedHarnessJob.no_workspace_objects.filter(id=job_id)
        .values("state", "current_stage", "payload", "cancel_requested_at", "failure")
        .first()
    )
    assert row is not None
    attempts = list(
        HostedHarnessAttempt.no_workspace_objects.filter(job_id=job_id)
        .order_by("attempt_number")
        .values(
            "id",
            "attempt_number",
            "state",
            "terminal_stage",
            "cleanup_verified_at",
        )
    )
    conversation = (
        HostedHarnessConversation.no_workspace_objects.filter(job_id=job_id)
        .values(
            "state",
            "blocking_input",
            "event_acked_through",
            "command_acked_through",
        )
        .first()
    )
    leases = list(
        HostedHarnessConversationLease.no_workspace_objects.filter(
            conversation__job_id=job_id
        )
        .order_by("id")
        .values("id", "state", "attempt_id")
    )
    return {
        "row": row,
        "attempts": attempts,
        "conversation": conversation,
        "leases": leases,
        "message_count": HostedHarnessConversationMessage.no_workspace_objects.filter(
            conversation__job_id=job_id
        ).count(),
    }


def _extract_error(body: Any) -> tuple[str | None, bool | None]:
    if not isinstance(body, dict):
        return None, None
    # build_error_envelope sets code=<machine_code> and error=<human message> (no retryable);
    # HostedHarnessError.as_dict sets error=<machine_code> and explicit retryable bool.
    if body.get("code") is not None:
        code = body.get("code")
    else:
        code = body.get("error")
    retryable = bool(body["retryable"]) if "retryable" in body else None
    return (str(code) if code is not None else None), retryable


@pytest.fixture
def retail_suite(organization):
    environment = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=organization,
        digest="sha256:" + "e" * 64,
        name="retail",
        object_key="releases/retail",
        manifest={},
        tools=[
            {
                "name": "get_order",
                "description": "Fetch an order by order_id",
                "parameters": {"type": "object", "properties": {}},
            },
            {
                "name": "issue_refund",
                "description": "Issue a refund for an order",
                "parameters": {"type": "object", "properties": {}},
            },
        ],
        policy={
            "rules": [
                {
                    "id": "verify_first",
                    "text": "Verify the owner before discussing an order.",
                    "class": "agent_policy",
                },
            ]
        },
    )
    return HarnessSuiteRelease.no_workspace_objects.create(
        organization=organization,
        digest="sha256:" + "s" * 64,
        name="retail_base",
        environment=environment,
        object_key="releases/retail_base",
        manifest={"scenarios": []},
        personas=[],
    )


@pytest.fixture
def temporal_stub(monkeypatch):
    from simulate.temporal import client

    stub = SimpleNamespace(
        started=[],
        canceled=[],
        workflow_running=lambda job_id: False,
    )
    monkeypatch.setattr(
        client,
        "start_hosted_harness_gateway_workflow",
        lambda job_id, *args, **kwargs: stub.started.append(str(job_id)),
    )
    monkeypatch.setattr(
        client,
        "hosted_harness_gateway_workflow_running",
        lambda job_id: stub.workflow_running(str(job_id)),
    )
    monkeypatch.setattr(
        client,
        "cancel_hosted_harness_gateway_workflow",
        lambda job_id, *args, **kwargs: stub.canceled.append(str(job_id)),
    )
    return stub


@pytest.fixture
def checkpoint_store(monkeypatch):
    stored: dict[str, bytes] = {}
    monkeypatch.setattr(harness_releases, "_upload", stored.__setitem__)
    monkeypatch.setattr(
        harness_releases, "_download", lambda key: stored.get(key, b"archive")
    )
    monkeypatch.setattr(harness_releases, "_remove", lambda key: stored.pop(key, None))
    return stored


def _make_job(
    kind: str,
    state: str,
    *,
    organization,
    workspace,
    auth_client,
    retail_suite,
    temporal_stub,
    checkpoint_store,
) -> HostedHarnessJob:
    if kind == "customization":
        resp = auth_client.post(
            CUSTOMIZE_URL,
            {
                "suite_id": str(retail_suite.id),
                "name": "Matrix copy",
                "change": "Refunds over $500 require supervisor approval",
                "idempotency_key": f"matrix-copy-{uuid.uuid4()}",
            },
            format="json",
        )
        assert resp.status_code == 202, resp.content
        job = HostedHarnessJob.no_workspace_objects.get(id=temporal_stub.started[-1])
        ensure_conversation(job)
    elif kind == "design":
        payload = _build_job_payload()
        payload["metadata"] = {
            "design": {
                "kind": "scratch",
                "name": "matrix_design",
                "requirements": "Support retail returns and refunds",
                "modality": "chat",
            }
        }
        job, _ = create_hosted_job(
            organization,
            payload,
            idempotency_key=f"matrix-design-{uuid.uuid4()}",
            workspace=workspace,
        )
        ensure_conversation(job)
    elif kind == "build":
        job, _ = create_hosted_job(
            organization,
            _build_job_payload(),
            idempotency_key=f"matrix-build-{uuid.uuid4()}",
            workspace=workspace,
        )
        ensure_conversation(job)
    else:
        raise ValueError(f"Unknown kind: {kind}")

    if state == "QUEUED":
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=HostedHarnessJob.State.QUEUED,
            current_stage=HostedHarnessJob.State.QUEUED,
        )
    elif state == "RUNNING":
        _register_job_attempt(job)
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=HostedHarnessJob.State.RUNNING,
            current_stage="authoring",
        )
    elif state in ("PARKED", "STOPPING_WORKFLOW"):
        attempt = _register_job_attempt(job)
        if kind == "customization":
            job = harness_releases.park_customization(job, _checkpoint_bytes())
        elif kind == "build":
            if state == "PARKED":
                job = harness_build_questions.park_build_for_input(job, attempt)
            else:
                # For a build, STOPPING_WORKFLOW is a failed build whose previous
                # attempt has not yet been verified cleaned up (cleanup_verified_at=NULL).
                HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
                    terminal_stage="failed"
                )
                HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
                    state=HostedHarnessJob.State.FAILED,
                    current_stage=HostedHarnessJob.State.FAILED,
                    failure={"code": "authoring_failed", "message": "Build failed."},
                )
        else:
            raise AssertionError(f"Unreachable state {state} for {kind}")
        if state == "PARKED":
            HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
                cleanup_verified_at=timezone.now()
            )
        # For STOPPING_WORKFLOW, leave cleanup_verified_at=NULL (sandbox still exiting).
    elif state == "FAILED":
        attempt = _register_job_attempt(job)
        HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
            cleanup_verified_at=timezone.now(),
            terminal_stage="failed",
        )
        failure = (
            {"code": "design_unfinished", "message": "Design stopped before finishing."}
            if kind == "design"
            else {"code": "authoring_failed", "message": "Build failed."}
        )
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=HostedHarnessJob.State.FAILED,
            current_stage=HostedHarnessJob.State.FAILED,
            failure=failure,
        )
    elif state == "COMPLETED":
        attempt = _register_job_attempt(job)
        HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
            cleanup_verified_at=timezone.now(),
            terminal_stage="completed",
        )
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=HostedHarnessJob.State.COMPLETED,
            current_stage=HostedHarnessJob.State.COMPLETED,
        )
    elif state == "CANCELED":
        attempt = _register_job_attempt(job)
        HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
            cleanup_verified_at=timezone.now(),
            terminal_stage="canceled",
        )
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=HostedHarnessJob.State.CANCELED,
            current_stage=HostedHarnessJob.State.CANCELED,
            cancel_requested_at=timezone.now(),
        )
    else:
        raise ValueError(f"Unknown state: {state}")

    job.refresh_from_db()
    return job


# ---------------------------------------------------------------------------
# Section B: Total (kind × state × action) HTTP Matrix & Question Reopen
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("kind,state,action", sorted(EXPECTED.keys()))
def test_state_machine_matrix(
    kind,
    state,
    action,
    organization,
    workspace,
    auth_client,
    retail_suite,
    temporal_stub,
    checkpoint_store,
    monkeypatch,
):
    from simulate.tasks import hosted_harness_conversation as conv_tasks

    scheduled_runtimes: list[str] = []
    monkeypatch.setattr(
        conv_tasks,
        "schedule_conversation_runtime",
        lambda conv_id, *args, **kwargs: scheduled_runtimes.append(str(conv_id)),
    )

    job = _make_job(
        kind,
        state,
        organization=organization,
        workspace=workspace,
        auth_client=auth_client,
        retail_suite=retail_suite,
        temporal_stub=temporal_stub,
        checkpoint_store=checkpoint_store,
    )
    expected_status, expected_code, expected_retryable = EXPECTED[(kind, state, action)]
    before = _snapshot_job(job.id)
    started_before = len(temporal_stub.started)

    if action == "serialize":
        response = auth_client.get(f"/simulate/api/harness-jobs/{job.id}/")
        actual_status = response.status_code
        body = response.json()
        actual_code, actual_retryable = _extract_error(body)
        if actual_status == 200:
            metadata = body["job"]["metadata"]
            if kind == "customization":
                assert "customization_can_continue" in metadata
                assert (
                    metadata["customization_can_continue"]
                    is EXPECTED_CUSTOMIZATION_CAN_CONTINUE[state]
                )
            else:
                assert "customization_can_continue" not in metadata
    elif action == "send_message":
        response = auth_client.post(
            f"/simulate/api/harness-jobs/{job.id}/conversation/messages/",
            {
                "content": "Update the refund threshold rule.",
                "client_request_id": f"matrix-msg-{uuid.uuid4()}",
                "kind": "user_message",
            },
            format="json",
        )
        actual_status = response.status_code
        body = response.json()
        actual_code, actual_retryable = _extract_error(body)
    elif action == "continue_customization":
        response = auth_client.post(
            f"{CUSTOMIZE_URL}{job.id}/continue/",
            {},
            format="json",
        )
        actual_status = response.status_code
        body = response.json()
        actual_code, actual_retryable = _extract_error(body)
        if kind == "customization" and state == "PARKED" and actual_status == 202:
            job.refresh_from_db()
            assert job.state == HostedHarnessJob.State.QUEUED
            assert len(temporal_stub.started) == started_before + 1
    elif action == "retry":
        response = auth_client.post(
            f"/simulate/api/harness-environments/{job.id}/build/retry/",
            {"start_over": False},
            format="json",
        )
        actual_status = response.status_code
        body = response.json()
        actual_code, actual_retryable = _extract_error(body)
    elif action == "cancel":
        response = auth_client.post(
            f"/simulate/api/harness-jobs/{job.id}/cancel/",
            {"reason": "user_canceled"},
            format="json",
        )
        actual_status = response.status_code
        body = response.json()
        actual_code, actual_retryable = _extract_error(body)
    else:
        raise ValueError(f"Unknown action: {action}")

    assert (actual_status, actual_code, actual_retryable) == (
        expected_status,
        expected_code,
        expected_retryable,
    ), (
        f"Cell ({kind}, {state}, {action}) returned "
        f"({actual_status}, {actual_code!r}, {actual_retryable!r}) "
        f"body={body!r}; expected {(expected_status, expected_code, expected_retryable)}"
    )

    # Universal Invariant 1: Any 4xx leaves the DB untouched.
    if 400 <= actual_status < 500:
        after = _snapshot_job(job.id)
        assert after == before, (
            f"4xx on ({kind}, {state}, {action}) mutated DB:\n"
            f"before={before}\nafter={after}"
        )

    # Universal Invariant 2: No USER message is left stranded QUEUED on a PARKED
    # or terminal job without a scheduled conversation runtime to consume it.
    # For customization and design jobs (which have no standalone post-build chat
    # runtime), zero QUEUED user messages may exist in PARKED or terminal states.
    job.refresh_from_db()
    if job.state in PARKED_OR_TERMINAL:
        stranded = HostedHarnessConversationMessage.no_workspace_objects.filter(
            conversation__job_id=job.id,
            role=HostedHarnessConversationMessage.Role.USER,
            state=HostedHarnessConversationMessage.State.QUEUED,
        ).count()
        if kind in ("customization", "design") or actual_status != 202:
            assert stranded == 0, (
                f"Stranded QUEUED user message on {kind}/{job.state} job after "
                f"({kind}, {state}, {action})"
            )
        elif stranded > 0:
            conv = HostedHarnessConversation.no_workspace_objects.get(job=job)
            assert str(conv.id) in scheduled_runtimes, (
                f"QUEUED user message on {kind}/{job.state} job had no conversation "
                f"runtime scheduled after ({kind}, {state}, {action})"
            )

    # Universal Invariant 3: On 409, retryable is True iff code ends with
    # ``_still_stopping`` (scheduler_unavailable is 503, not 409).
    if actual_status == 409:
        if actual_code and actual_code.endswith("_still_stopping"):
            assert actual_retryable is True, (
                f"409 *_still_stopping must set retryable=True on "
                f"({kind}, {state}, {action}): code={actual_code!r} "
                f"retryable={actual_retryable!r}"
            )
        else:
            assert actual_retryable is not True, (
                f"Non-still-stopping 409 must not set retryable=True on "
                f"({kind}, {state}, {action}): code={actual_code!r} "
                f"retryable={actual_retryable!r}"
            )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("kind", "state"),
    [
        (kind, state)
        for kind in KINDS
        for state in ("QUEUED", "RUNNING", "FAILED", "COMPLETED", "CANCELED")
    ],
)
def test_reopen_question_clears_closed_reason_on_active_lease_and_respects_terminal_state(
    kind,
    state,
    organization,
    workspace,
    auth_client,
    retail_suite,
    temporal_stub,
    checkpoint_store,
    monkeypatch,
):
    """Verify question re-emission honestly by lease lifecycle:
    - On active (QUEUED/RUNNING) jobs holding an active lease, re-emitting
      ``question_requested`` with the same ``message_id`` clears ``closed_reason``,
      re-opens ``blocking_input``, and accepts a ``user_response`` reply (202).
    - On terminal (FAILED/COMPLETED/CANCELED) jobs whose prior attempt lease is
      RELEASED (no forged active lease), ``ingest_conversation_events`` refuses
      with 409 ``conversation_lease_inactive`` and leaves ``closed_reason`` intact.
    """
    from simulate.tasks import hosted_harness_conversation as conv_tasks

    monkeypatch.setattr(
        conv_tasks, "schedule_conversation_runtime", lambda *args, **kwargs: None
    )

    job = _make_job(
        kind,
        "RUNNING" if state in ("FAILED", "COMPLETED", "CANCELED") else state,
        organization=organization,
        workspace=workspace,
        auth_client=auth_client,
        retail_suite=retail_suite,
        temporal_stub=temporal_stub,
        checkpoint_store=checkpoint_store,
    )
    conversation = ensure_conversation(job)
    question_id = str(uuid.uuid4())

    # While active, ask and close the question via turn_completed (sets closed_reason).
    _ingest_events(
        conversation,
        ("question_requested", {"prompt": "Which channel?"}, question_id),
        ("turn_completed", {"outcome": "success"}, None),
    )
    closed_msg = HostedHarnessConversationMessage.no_workspace_objects.get(
        id=question_id
    )
    assert closed_msg.payload.get("closed_reason")

    if state in ("QUEUED", "RUNNING"):
        _ingest_events(
            conversation,
            ("question_requested", {"prompt": "Which channel?"}, question_id),
        )
        reopened_msg = HostedHarnessConversationMessage.no_workspace_objects.get(
            id=question_id
        )
        conversation.refresh_from_db()
        assert "closed_reason" not in (reopened_msg.payload or {})
        assert conversation.state == HostedHarnessConversation.State.WAITING_FOR_USER
        assert (conversation.blocking_input or {}).get("message_id") == question_id

        reply = auth_client.post(
            f"/simulate/api/harness-jobs/{job.id}/conversation/messages/",
            {
                "content": "Chat",
                "reply_to": question_id,
                "client_request_id": f"reopen-reply-{uuid.uuid4()}",
                "kind": "user_response",
            },
            format="json",
        )
        assert reply.status_code == 202, reply.content
    else:
        # Transition the job to its terminal state and release the exited worker's
        # lease (never forge an ACTIVE lease on a dead job).
        terminal_map = {
            "FAILED": HostedHarnessJob.State.FAILED,
            "COMPLETED": HostedHarnessJob.State.COMPLETED,
            "CANCELED": HostedHarnessJob.State.CANCELED,
        }
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            state=terminal_map[state],
            current_stage=terminal_map[state],
        )
        HostedHarnessConversationLease.no_workspace_objects.filter(
            conversation=conversation
        ).update(state=HostedHarnessConversationLease.State.RELEASED)

        signed = _sign_events(
            conversation,
            ("question_requested", {"prompt": "Which channel?"}, question_id),
        )
        with pytest.raises(HostedHarnessError) as refused:
            ingest_conversation_events(
                conversation,
                acknowledged_through=conversation.command_acked_through,
                events=signed,
            )
        assert refused.value.status_code == 409
        assert refused.value.code == "conversation_lease_inactive"

        still_closed = HostedHarnessConversationMessage.no_workspace_objects.get(
            id=question_id
        )
        conversation.refresh_from_db()
        assert still_closed.payload.get("closed_reason")
        assert conversation.blocking_input is None


@pytest.mark.django_db
def test_build_parked_free_text_gate_rejects_with_zero_stranded_messages(
    organization,
    workspace,
    auth_client,
    retail_suite,
    temporal_stub,
    checkpoint_store,
    settings,
):
    """With HARNESS_BUILD_FREE_TEXT_BLOCKED enabled, sending free-text user_message to
    a parked build returns 409 build_in_progress and leaves zero queued messages."""
    settings.HARNESS_BUILD_FREE_TEXT_BLOCKED = True
    job = _make_job(
        "build",
        "PARKED",
        organization=organization,
        workspace=workspace,
        auth_client=auth_client,
        retail_suite=retail_suite,
        temporal_stub=temporal_stub,
        checkpoint_store=checkpoint_store,
    )
    before = _snapshot_job(job.id)
    resp = auth_client.post(
        f"/simulate/api/harness-jobs/{job.id}/conversation/messages/",
        {
            "content": "Free text while parked on typed question.",
            "client_request_id": f"parked-gate-{uuid.uuid4()}",
            "kind": "user_message",
        },
        format="json",
    )
    assert resp.status_code == 409, resp.content
    assert resp.json()["error"] == "build_in_progress"
    assert _snapshot_job(job.id) == before
    assert (
        HostedHarnessConversationMessage.no_workspace_objects.filter(
            conversation__job_id=job.id,
            role=HostedHarnessConversationMessage.Role.USER,
            state=HostedHarnessConversationMessage.State.QUEUED,
        ).count()
        == 0
    )


# ---------------------------------------------------------------------------
# Section C: Golden ALK → Platform Replays
# ---------------------------------------------------------------------------


def _load_fixture(name: str) -> dict[str, Any]:
    return cast(
        dict[str, Any],
        json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8")),
    )


def test_golden_alk_propose_design_fixture_exceeds_legacy_caps():
    """Guard the golden fixture itself: it must exceed the pre-#14614 1,000-char prompt
    and 16 KiB payload caps so a regression in hosted_harness_conversation would fail."""
    fixture = _load_fixture("alk_propose_design_event.v1.json")
    payload = fixture["payload"]
    prompt = payload["prompt"]
    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")

    assert len(prompt) > 1000, f"Prompt must exceed 1000 chars, got {len(prompt)}"
    assert len(encoded) > 16384, f"Payload must exceed 16 KiB, got {len(encoded)}"

    proposal = payload["design_proposal"]
    for section in ("tools", "rules", "records", "people", "use_cases"):
        items = proposal[section]
        assert isinstance(items, list) and items, f"Expected non-empty {section}"
        assert all(isinstance(item, str) for item in items)


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["design", "customization"])
def test_golden_alk_propose_design_event_ingests_without_truncation(
    kind,
    organization,
    workspace,
    auth_client,
    retail_suite,
    temporal_stub,
    checkpoint_store,
    monkeypatch,
):
    """Replay the golden >16 KiB / >1k-char ALK propose_design event through real
    ingest_conversation_events on both design and customization jobs."""
    from simulate.services import hosted_harness_conversation as conv_svc

    rejections: list[str] = []
    real_reject = conv_svc._reject_question_payload

    def spy_reject(conversation, reason, *, kind="question_requested"):
        rejections.append(reason)
        return real_reject(conversation, reason, kind=kind)

    monkeypatch.setattr(conv_svc, "_reject_question_payload", spy_reject)

    fixture = _load_fixture("alk_propose_design_event.v1.json")
    job = _make_job(
        kind,
        "RUNNING",
        organization=organization,
        workspace=workspace,
        auth_client=auth_client,
        retail_suite=retail_suite,
        temporal_stub=temporal_stub,
        checkpoint_store=checkpoint_store,
    )
    conversation = ensure_conversation(job)
    message_id = str(uuid.uuid4())
    _ingest_events(
        conversation,
        (fixture["kind"], fixture["payload"], message_id),
    )

    conversation.refresh_from_db()
    msg = HostedHarnessConversationMessage.no_workspace_objects.get(id=message_id)
    assert rejections == []
    assert conversation.state == HostedHarnessConversation.State.WAITING_FOR_USER
    assert (conversation.blocking_input or {}).get("design_proposal") == fixture[
        "payload"
    ]["design_proposal"]
    assert msg.payload["design_proposal"] == fixture["payload"]["design_proposal"]
    assert msg.payload["prompt"] == fixture["payload"]["prompt"]

    # While a propose_design question is open on a running design/customization,
    # sending a user_message is accepted (202).
    from simulate.tasks import hosted_harness_conversation as conv_tasks

    monkeypatch.setattr(
        conv_tasks, "schedule_conversation_runtime", lambda *args, **kwargs: None
    )
    open_send = auth_client.post(
        f"/simulate/api/harness-jobs/{job.id}/conversation/messages/",
        {
            "content": "Keep the 60-day Platinum return window.",
            "client_request_id": f"open-proposal-msg-{uuid.uuid4()}",
            "kind": "user_message",
        },
        format="json",
    )
    assert open_send.status_code == 202, open_send.content


@pytest.mark.django_db
def test_golden_alk_propose_design_event_rejected_on_build_job(
    organization,
    workspace,
    auth_client,
    retail_suite,
    temporal_stub,
    checkpoint_store,
    monkeypatch,
):
    """Negative control: the 128 KiB / 32k-char design_proposal cap applies ONLY
    to design and customization jobs; a regular build job must still reject the
    17 KiB / 8.5k-char golden card under the 16 KiB standard question cap."""
    from simulate.services import hosted_harness_conversation as conv_svc

    rejections: list[str] = []
    real_reject = conv_svc._reject_question_payload

    def spy_reject(conversation, reason, *, kind="question_requested"):
        rejections.append(reason)
        return real_reject(conversation, reason, kind=kind)

    monkeypatch.setattr(conv_svc, "_reject_question_payload", spy_reject)

    fixture = _load_fixture("alk_propose_design_event.v1.json")
    job = _make_job(
        "build",
        "RUNNING",
        organization=organization,
        workspace=workspace,
        auth_client=auth_client,
        retail_suite=retail_suite,
        temporal_stub=temporal_stub,
        checkpoint_store=checkpoint_store,
    )
    conversation = ensure_conversation(job)
    message_id = str(uuid.uuid4())
    _ingest_events(
        conversation,
        (fixture["kind"], fixture["payload"], message_id),
    )

    conversation.refresh_from_db()
    assert rejections == ["payload_too_large"]
    assert conversation.blocking_input is None
    assert conversation.state != HostedHarnessConversation.State.WAITING_FOR_USER
    assert not HostedHarnessConversationMessage.no_workspace_objects.filter(
        id=message_id
    ).exists()


def test_golden_alk_bundle_author_error_attributes_platform_internal(settings):
    """Replay the golden ALK BundleAuthorError payload through both
    harness_failure_attribution.attribute and hosted_harness_gateway._apply_failure_attribution."""
    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    fixture = _load_fixture("alk_bundle_author_error_failure.v1.json")
    failure = fixture["failure"]
    guest = GuestFailureRecord(
        cause=fixture["guest"]["cause"],
        reason_code=fixture["guest"]["reason_code"],
    )

    direct = harness_failure_attribution.attribute(
        exit_code=fixture["exit_code"],
        platform_cause=None,
        guest=guest,
        preflight_reason=None,
        message=failure["message"],
        code=failure["code"],
        failure=failure,
    )
    assert direct.attribution == Attribution.PLATFORM_INTERNAL
    assert direct.code == "internal_error"
    assert direct.code != "agent_crashed_on_start"

    attempt = SimpleNamespace(
        id=uuid.uuid4(),
        job_id=uuid.uuid4(),
        failure_attribution=None,
        failure_signature=None,
        incident_ref=None,
        terminal_failure=dict(failure),
    )
    verdict, _ = _apply_failure_attribution(
        cast(HostedHarnessAttempt, attempt),
        exit_code=fixture["exit_code"],
        platform_cause=None,
        guest=guest,
    )
    assert verdict is not None
    assert verdict.attribution == Attribution.PLATFORM_INTERNAL
    assert verdict.code == "internal_error"

    pub = public_failure_for_dict(failure, can_retry=True)
    assert pub is not None
    assert pub["attribution"] == Attribution.PLATFORM_INTERNAL
    assert pub["code"] == "internal_error"
    assert pub["charge_waived"] is False


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("delta_seconds", "expect_lost"),
    [
        (-1, False),
        (0, True),
        (1, True),
    ],
)
def test_crash_loop_recovery_activity_cap_boundary(
    delta_seconds, expect_lost, organization, settings, monkeypatch
):
    """Pin the exact inclusive 60-minute boundary (RUNTIME_GIVE_UP_CAP_SECONDS
    -1s / 0s / +1s) for recover_stalled_conversations with a fresh
    lease.heartbeat_at and a frozen clock so the boundary cannot flake."""
    from simulate.services import hosted_harness_conversation as conv_svc

    frozen_now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: frozen_now)
    monkeypatch.setattr(conv_svc.timezone, "now", lambda: frozen_now)

    settings.ALK_HOSTED_BUILDER_SESSION = True
    job, _ = create_hosted_job(
        organization,
        _build_job_payload(),
        idempotency_key=f"crash-loop-boundary-{delta_seconds}-{uuid.uuid4()}",
    )
    attempt = register_attempt(
        job.id,
        endpoint_base_url="https://platform.example",
        provider_ref=f"sb-boundary-{delta_seconds}",
    ).attempt
    conversation = ensure_conversation(job)
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref=f"sb-boundary-{delta_seconds}",
        attempt=attempt,
        ttl_seconds=3600,
    )
    assert capability is not None
    stuck_at = frozen_now - timedelta(
        seconds=RUNTIME_GIVE_UP_CAP_SECONDS + delta_seconds
    )
    stuck_msg = HostedHarnessConversationMessage.no_workspace_objects.create(
        conversation=conversation,
        sequence=1,
        role=HostedHarnessConversationMessage.Role.USER,
        state=HostedHarnessConversationMessage.State.QUEUED,
        content="Design a customer support environment.",
        client_request_id=f"boundary-msg-{delta_seconds}",
    )
    HostedHarnessConversationMessage.no_workspace_objects.filter(
        id=stuck_msg.id
    ).update(created_at=stuck_at)
    HostedHarnessConversationLease.no_workspace_objects.filter(
        id=capability.lease.id
    ).update(
        state=HostedHarnessConversationLease.State.ACTIVE,
        heartbeat_at=frozen_now - timedelta(minutes=2),
        expires_at=frozen_now + timedelta(minutes=50),
    )
    HostedHarnessConversation.no_workspace_objects.filter(id=conversation.id).update(
        last_activity_at=frozen_now - timedelta(minutes=2),
        updated_at=frozen_now - timedelta(minutes=2),
    )
    scheduled: list[str] = []
    counts = recover_stalled_conversations(scheduled.append)
    attempt.refresh_from_db()

    if expect_lost:
        assert counts["lost"] == 1
        assert scheduled == []
        assert attempt.terminal_stage == "failed"
        assert attempt.terminal_failure is not None
        assert attempt.terminal_failure["code"] == "platform_unreachable"
    else:
        assert counts["lost"] == 0
        assert attempt.terminal_stage is None


@pytest.mark.django_db
def test_e2e_customize_park_seed_operations_execute_cleanly(
    organization, workspace, monkeypatch, checkpoint_store
):
    """Exercise all five operations of e2e/lib/customize_park_seed.py against real
    Postgres so seed drift is caught before E2E CI runs."""
    mod = _seed_module()
    suffix = f"t-{uuid.uuid4().hex[:8]}"

    # 1. Customization park -> reemit_question -> cleanup_verified
    monkeypatch.setenv("SEED_ORG_ID", str(organization.id))
    monkeypatch.setenv("SEED_WORKSPACE_ID", str(workspace.id))
    monkeypatch.setenv("SEED_SUFFIX", suffix)
    parked = mod.op_park()
    job = HostedHarnessJob.no_workspace_objects.get(id=parked["jobId"])
    assert job.state == HostedHarnessJob.State.PARKED
    assert harness_releases.continuable_customization(job) is True
    attempt = HostedHarnessAttempt.no_workspace_objects.get(id=parked["attemptId"])
    assert attempt.cleanup_verified_at is None
    closed_msg = HostedHarnessConversationMessage.no_workspace_objects.get(
        id=parked["questionId"]
    )
    assert closed_msg.payload.get("closed_reason")

    monkeypatch.setenv("SEED_JOB_ID", parked["jobId"])
    monkeypatch.setenv("SEED_QUESTION_ID", parked["questionId"])
    monkeypatch.setenv("SEED_PROMPT", parked["prompt"])
    mod.op_reemit_question()
    reopened = HostedHarnessConversationMessage.no_workspace_objects.get(
        id=parked["questionId"]
    )
    assert "closed_reason" not in (reopened.payload or {})
    assert reopened.payload.get("options") == mod.PARK_QUESTION_OPTIONS

    # Guard: _ingest_events refuses to overwrite a live worker's STARTING lease.
    HostedHarnessConversationLease.no_workspace_objects.filter(
        conversation__job_id=parked["jobId"]
    ).update(state=HostedHarnessConversationLease.State.STARTING)
    with pytest.raises(RuntimeError, match="Refusing to clobber STARTING lease"):
        mod.op_reemit_question()

    monkeypatch.setenv("SEED_ATTEMPT_ID", parked["attemptId"])
    cleaned = mod.op_cleanup_verified()
    assert cleaned["cleanupVerified"] is True
    refreshed_attempt = HostedHarnessAttempt.no_workspace_objects.get(
        id=parked["attemptId"]
    )
    assert refreshed_attempt.cleanup_verified_at is not None

    # 2. Design proposal -> fail_design
    monkeypatch.setenv("SEED_SUFFIX", f"d-{uuid.uuid4().hex[:8]}")
    designed = mod.op_design()
    assert designed["promptLength"] > 1000
    assert designed["payloadBytes"] > 16384
    assert designed["firstTool"] == "lookup_customer"
    assert designed["lastTool"] == "send_customer_notification"
    conv = HostedHarnessConversation.no_workspace_objects.get(job_id=designed["jobId"])
    assert (conv.blocking_input or {}).get("design_proposal") is not None
    assert serialize_conversation(conv)["runtime"]["available"] is True

    monkeypatch.setenv("SEED_ATTEMPT_ID", designed["attemptId"])
    failed = mod.op_fail_design()
    assert failed["state"] == HostedHarnessJob.State.FAILED
    assert (failed["failure"] or {}).get("code") == "design_unfinished"
    # After fail_design, blocking_input stays present (rendering DesignReview)
    # while conversation.runtime.available becomes False (locking approval & composer).
    conv.refresh_from_db()
    assert (conv.blocking_input or {}).get("design_proposal") is not None
    assert serialize_conversation(conv)["runtime"]["available"] is False
