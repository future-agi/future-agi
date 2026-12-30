"""Build the ``StartRunnerJob`` payload the hosted runner hands to the SDK.

The backend never imports the Agent Learning Kit — it emits the job as a plain
dict matching the SDK's JSON schema, and the child process
(``fi.simulate.hosted.child_entrypoint``) validates it. Keeping this a service
(not activity/view code) means it is unit-testable and reusable.

Slice 1 supports the chat mode. The target agent-under-test is a configured
local ``callable`` target (``ALK_RUNNER_DEFAULT_CHAT_TARGET``) used for the
local proof and tests.

An ``http`` target is built only when :func:`_chat_target_credentials` returns a
stored chat-endpoint row, and no such source exists yet (see that function).
When one does, the target authenticates only with the customer's own key from
that same row (a ``provider_credentials`` ref), or with no key at all when none
is stored; it never takes a value from the worker's environment.

Secrets are emitted as references only; the runner activity resolves them into
the child's environment.
"""

from __future__ import annotations

import ast
import json
import math
import os
import uuid
from collections import defaultdict
from enum import StrEnum
from typing import Any

import structlog
from django.conf import settings

from model_hub.models.develop_dataset import Cell, Row
from simulate.models import AgentDefinition, CallExecution, Scenarios, TestExecution
from simulate.models.scenarios import run_test_scenario_scope
from simulate.services.call_provider import record_hosted_voice_target
from simulate.services.phone_telephony import E164_PATTERN as _E164
from simulate.temporal.constants import (
    HOSTED_RUNNER_CHAT_TIMEOUT_SECONDS,
    HOSTED_RUNNER_PARENT_SLACK_SECONDS,
)
from tfc.ee_loader import is_cloud_env

logger = structlog.get_logger(__name__)

_SPEC_SCHEMA_VERSION = "futureagi.simulation-spec.v1"
_JOB_SCHEMA_VERSION = "futureagi.runner-job.v1"

# The simulator's per-call ceiling (native ``SimulatorAgent`` default). Used as
# the voice ``max_seconds`` so hosted calls end naturally rather than being cut
# at the previous hard 120s.
_DEFAULT_MAX_CALL_MINUTES = 30

# Per-case overheads shared by the deadline computation and the leased-room
# admission estimate, so both read the same numbers.
_CONNECT_TIMEOUT_SECONDS = 60.0
_READINESS_TIMEOUT_SECONDS = 120.0
_BASE_CLEANUP_SECONDS = 30.0


def _max_seconds_for(max_call_minutes: int) -> float:
    """The per-call hard ceiling in seconds (never below 120)."""
    return float(max(120, int(max_call_minutes or _DEFAULT_MAX_CALL_MINUTES) * 60))


def _fixed_overhead_seconds() -> float:
    """Per-case connect + readiness + child slack, shared by the deadline math
    and the leased-room estimate so they cannot drift apart."""
    return _CONNECT_TIMEOUT_SECONDS + _READINESS_TIMEOUT_SECONDS + 60.0


def _leased_overhead_seconds() -> float:
    """A leased-room case also pays the room drain's connect timeout."""
    return _fixed_overhead_seconds() + _CONNECT_TIMEOUT_SECONDS


# One chat case is a synthetic-user conversation of at most the environment's
# ``max_turns`` exchanges; this is its share of the run's wall-clock budget.
_CHAT_CASE_SECONDS = 180.0
# The kit's own default outer deadline (``TimeoutPolicy.run_seconds``).
_CHAT_MIN_RUN_SECONDS = 300.0


def _chat_run_seconds(case_count: int) -> int:
    """The chat child's outer run deadline.

    The kit runs a chat spec's cases one after another inside a single
    ``wait_for(run_seconds)``, so the deadline has to grow with the number of
    cases. It stays inside the parent activity's fixed chat budget, less the
    slack the parent keeps for spawning, uploads and finalizing.
    """
    ceiling = HOSTED_RUNNER_CHAT_TIMEOUT_SECONDS - HOSTED_RUNNER_PARENT_SLACK_SECONDS
    wanted = max(_CHAT_MIN_RUN_SECONDS, max(1, case_count) * _CHAT_CASE_SECONDS)
    return int(min(wanted, ceiling))


def _leased_room_run_seconds(case_count: int, max_seconds: float) -> float:
    """Estimated wall-clock a leased-room run reserves the single leased number.

    Cases on one leased number run strictly serially, each paying the call
    ceiling plus the fixed connect/readiness overhead and the room drain, so
    the run holds the number for about ``N * (max_seconds + overhead)``. This
    mirrors the leased-room branch of :func:`_voice_params` and the child's own
    outer deadline.
    """
    return (
        case_count * (max_seconds + _leased_overhead_seconds()) + _BASE_CLEANUP_SECONDS
    )


def _effective_voice_concurrency(
    transport_kind: str, max_concurrency: int, case_count: int
) -> int:
    """Cases that actually run in parallel. Telephony leases a single DID and
    stays strictly serial regardless of the requested ceiling; any other voice
    run parallelises up to the requested concurrency, bounded by the case count.
    Mirrors :func:`_voice_params` so the admission estimate and the emitted
    deadline cannot drift."""
    if transport_kind in {"sip_inbound", "sip_outbound"}:
        return 1
    return max(1, min(int(max_concurrency or 1), case_count))


def _hosted_run_seconds(
    case_count: int,
    max_seconds: float,
    *,
    effective_concurrency: int,
    leased_room: bool,
) -> float:
    """Estimated wall-clock a hosted voice run reserves a runner child slot.

    A leased-room run holds the one scarce DID for the serial leased estimate;
    any other run reserves the child for ``ceil(N / concurrency)`` case budgets.
    Mirrors the deadline math in :func:`_voice_params`."""
    if leased_room:
        return _leased_room_run_seconds(case_count, max_seconds)
    per_case_budget = max_seconds + _fixed_overhead_seconds() + _BASE_CLEANUP_SECONDS
    batches = -(-case_count // max(1, effective_concurrency))  # ceil division
    return batches * per_case_budget


class ConversationDirection(StrEnum):
    """Who opens a hosted voice conversation. The value is the wire string the
    SDK engine reads from the job (``livekit.py`` validates against exactly
    these); ``StrEnum`` is a ``str`` subclass so it serializes into the job JSON
    unchanged."""

    SIMULATOR_FIRST = "simulator_first"
    AGENT_FIRST = "agent_first"


_MODE_TO_ENVIRONMENT = {
    "chat": ("chat", "conversation"),
}

_CHAT_MODE = "chat"
_VOICE_WEBRTC_MODE = "voice_webrtc"
_VOICE_SIP_MODE = "voice_sip"
_VOICE_MODES = {_VOICE_WEBRTC_MODE, _VOICE_SIP_MODE}

# Env-var names the runner exposes per provider; the child reads secrets from
# these and the runner activity resolves them from ``ProviderCredentials``.
_PROVIDER_ENV = {
    "vapi": {"api_key": "VAPI_API_KEY"},
    "retell": {"api_key": "RETELL_API_KEY"},
    "livekit": {"api_key": "LIVEKIT_API_KEY", "api_secret": "LIVEKIT_API_SECRET"},
}


def _require(value, label: str):
    if value is None or (isinstance(value, str) and not value.strip()):
        raise HostedRunnerBuildError(f"voice runner job missing {label}")
    return value


def _require_e164(value, label: str):
    value = _require(value, label)
    # fullmatch (not match) so a trailing newline can't sneak past "$"; isinstance
    # guard so a non-string value raises the typed build error, not a bare TypeError.
    if not isinstance(value, str) or not _E164.fullmatch(value):
        raise HostedRunnerBuildError(f"voice runner job invalid {label}")
    return value


# Provider profiles — the factory that replaces the hardcoded provider->transport
# and per-provider agent-definition branches. Adding a web provider is one entry
# here, with no dispatch edits. This is the Django-side twin of the SDK's
# ``endpoints.profiles`` registry; the two repos share only the transport-kind
# string vocabulary (webrtc / vapi_websocket / retell_webcall / sip_outbound /
# sip_inbound) — that is the cross-repo job contract. The backend never imports
# the SDK.
_PROVIDER_PROFILES: dict[str, dict[str, Any]] = {
    "vapi": {
        "web_transport_kind": "vapi_websocket",
        "target_id_field": "assistant_id",
        "api_key_env": _PROVIDER_ENV["vapi"]["api_key"],
        "emits_web_evidence": True,
        "sip_inbound_originator": "vapi",
        "sip_inbound_originator_fields": (),
    },
    "retell": {
        "web_transport_kind": "retell_webcall",
        "target_id_field": "agent_id",
        "api_key_env": _PROVIDER_ENV["retell"]["api_key"],
        "emits_web_evidence": True,
        "sip_inbound_originator": "retell",
        "sip_inbound_originator_fields": (
            ("originator_agent_id", "assistant_id", _require),
            ("originator_from_number", "contact_number", _require_e164),
        ),
    },
    "livekit": {
        "web_transport_kind": "webrtc",
        "target_id_field": None,
        "api_key_env": None,
        "emits_web_evidence": False,
        "sip_inbound_originator": None,
        "sip_inbound_originator_fields": (),
    },
}

_DEFAULT_PROVIDER = "livekit"


def _provider_profile(provider: str) -> dict[str, Any]:
    return _PROVIDER_PROFILES.get(provider, _PROVIDER_PROFILES[_DEFAULT_PROVIDER])


class HostedRunnerBuildError(Exception):
    """Raised when a runner job cannot be assembled from the run test.

    ``public_message``, when set, is safe to show the user and is recorded on the
    run as its ``error_reason``.
    """

    def __init__(self, message: str, *, public_message: str | None = None) -> None:
        super().__init__(message)
        self.public_message = public_message


def resolve_runner_mode(agent_definition, agent_version=None) -> str:
    """Runner mode for a run test's agent definition (view + builder share this).

    TEXT → ``chat``. VOICE resolves to ``voice_sip`` when the target is reached
    over the phone (a ``contact_number`` is set) and ``voice_webrtc`` otherwise
    (web bridge / native LiveKit). Only ``voice_sip`` leases a DID slot — mirrors
    the native ``_needs_phone`` gate.

    ``agent_type`` is read the same "pinned version's snapshot is authoritative"
    way as every other field the builder cares about (``_agent_field``) — a
    definition edited to a different ``agent_type`` after a version was pinned
    must not change what an already-pinned run resolves to.
    """
    if agent_definition is None:
        raise HostedRunnerBuildError("run test has no agent definition")
    agent_type = _agent_field(
        agent_definition, agent_version, "agent_type", agent_definition.agent_type
    )
    if agent_type == AgentDefinition.AgentTypeChoices.TEXT:
        return _CHAT_MODE
    if _target_uses_phone(agent_definition, agent_version):
        return _VOICE_SIP_MODE
    return _VOICE_WEBRTC_MODE


# Voice providers the released SDK cannot drive yet — runs targeting these fall
# back to the native (legacy) simulation runner instead of the hosted path.
_HOSTED_UNSUPPORTED_PROVIDERS = {"bland"}


def hosted_runner_supports(agent_definition, agent_version=None) -> bool:
    """False when the target's provider isn't supported by the released SDK
    (e.g. Bland) so the caller can route the run to the native runner.

    A safety rail, not a field read: reject if either the snapshot or the
    (possibly stale) definition column names an unsupported provider — a
    rail must not be bypassable by a stale column or a versionless snapshot.
    Credentials are not consulted: ``ProviderCredentials.ProviderType`` has
    no Bland member (every other provider is coerced to vapi), so a
    credentials-derived rejection could never fire and would only cost a
    query.
    """
    if agent_definition is None:
        return False
    declared_provider = _agent_field(agent_definition, agent_version, "provider", "")
    declared = str(declared_provider or "").strip().lower()
    if declared in _HOSTED_UNSUPPORTED_PROVIDERS:
        return False
    column = str(getattr(agent_definition, "provider", "") or "").strip().lower()
    return column not in _HOSTED_UNSUPPORTED_PROVIDERS


def build_start_runner_job(
    *,
    test_execution_id: str,
    run_test_id: str,
    scenario_ids: list[str],
    mode: str = "chat",
    call_execution_ids: list[str] | None = None,
) -> dict[str, Any]:
    if mode != _CHAT_MODE and mode not in _VOICE_MODES:
        raise HostedRunnerBuildError(f"unsupported runner mode: {mode}")

    test_execution = TestExecution.objects.select_related(
        "run_test",
        "run_test__agent_definition",
        "run_test__agent_version",
        "run_test__simulator_agent",
        "agent_version",
        "simulator_agent",
    ).get(id=test_execution_id, deleted=False)
    run_test = test_execution.run_test
    agent_definition = run_test.agent_definition
    if agent_definition is None:
        raise HostedRunnerBuildError("run test has no agent definition")

    ordered_ids = [str(sid) for sid in (scenario_ids or test_execution.scenario_ids)]
    scenarios = _load_scenarios(ordered_ids, run_test)
    if not scenarios:
        raise HostedRunnerBuildError("no scenarios available for the runner job")

    # Rerun scope: when specific calls are requested, build only their cases,
    # keyed the way ALK /batch adopts rows — (scenario_id, row_id) in canonical
    # scenario→row order — so the SDK's positional case→row mapping still lines
    # up with exactly the rows /batch hands back.
    #
    # The version used to build the job is always ``resolve_run_agent_version``
    # — the one ladder shared with the view: the RunTest's own pin wins (what
    # a fresh dispatch or rerun request carries), then the execution's pin
    # (the native path backfills this after the run starts), then the
    # definition's current version. A single shared ladder keeps the view's
    # resolved mode and the builder's resolved transport looking at the same
    # version for the same execution.
    selected_keys: set[tuple[str, str | None]] | None = None
    agent_version = resolve_run_agent_version(run_test, test_execution)
    if call_execution_ids:
        requested = {str(cid) for cid in call_execution_ids}
        selected_calls = list(
            CallExecution.objects.filter(
                id__in=requested, test_execution=test_execution
            ).only("id", "scenario_id", "row_id")
        )
        if len(selected_calls) != len(requested):
            raise HostedRunnerBuildError(
                "one or more selected call executions do not belong to the execution"
            )
        selected_keys = {
            (str(call.scenario_id), str(call.row_id) if call.row_id else None)
            for call in selected_calls
        }

    # An SDK-started grouped run allocates its calls in the runner's order, as
    # its manifest lists them, so its cases follow that order, not row order.
    # An empty manifest yields zero cases rather than falling back to the full suite.
    execution_metadata = test_execution.execution_metadata or {}
    row_order = (
        [
            str(entry["dataset_row_id"])
            for entry in execution_metadata.get("harness_executions") or []
            if entry.get("dataset_row_id") is not None
        ]
        if execution_metadata.get("alk_grouped_manifest")
        else None
    )

    run_id = str(test_execution.id)

    if mode in _VOICE_MODES:
        simulator_agent = test_execution.simulator_agent or run_test.simulator_agent
        job = _build_voice_job(
            mode=mode,
            run_id=run_id,
            run_test=run_test,
            agent_definition=agent_definition,
            agent_version=agent_version,
            scenarios=scenarios,
            simulator_agent=simulator_agent,
            selected_keys=selected_keys,
            row_order=row_order,
        )
        # Freeze the identity resolved by this job, not a fresh lookup of a
        # mutable version or credentials at result time. Leave sibling calls
        # untouched when rebuilding only selected attempts.
        calls = test_execution.calls.filter(
            scenario_id__in=ordered_ids,
            deleted=False,
            status=CallExecution.CallStatus.PENDING,
        )
        if call_execution_ids:
            calls = calls.filter(id__in=call_execution_ids)
        record_hosted_voice_target(calls, agent_version, job["metadata"]["provider"])
        return job

    adapter, world_kind = _MODE_TO_ENVIRONMENT[mode]
    dataset = _personas_for_scenarios(
        scenarios,
        selected_keys=selected_keys,
        row_order=row_order,
        run_persona=_saved_run_persona(test_execution),
    )

    try:
        target = _build_target(
            agent_definition, run_id=run_id, agent_version=agent_version
        )
    except HostedRunnerBuildError as error:
        # A failure meant for the user is shown on the run, not only logged.
        if error.public_message:
            TestExecution.no_workspace_objects.filter(id=test_execution.id).update(
                error_reason=error.public_message
            )
        raise

    spec = {
        "schema_version": _SPEC_SCHEMA_VERSION,
        "run_id": run_id,
        "environment": {
            "adapter": adapter,
            "adapter_version": "1",
            "world_kind": world_kind,
            "config": {"max_turns": 6, "min_turns": 2, "modality": "text"},
            "secret_refs": {},
        },
        "target": target,
        "simulator": {
            "adapter": "synthetic_user",
            "adapter_version": "1",
            "config": {},
            "secret_refs": {},
        },
        "scenario": {
            "name": run_test.name or "hosted-run",
            "dataset": dataset,
        },
        "execution": {"timeout": {"run_seconds": _chat_run_seconds(len(dataset))}},
        "evidence": {"sources": [], "required_capabilities": []},
        "metadata": {
            "run_test_id": str(run_test.id),
            "test_execution_id": run_id,
            "organization_id": str(run_test.organization_id),
        },
    }

    job = {
        "schema_version": _JOB_SCHEMA_VERSION,
        "job_id": uuid.uuid4().hex,
        "mode": mode,
        "spec": spec,
        "sink": {
            "api_url": _sink_api_url(),
            "run_test_id": str(run_test.id),
            "test_execution_id": run_id,
            "secret_refs": {
                "internal_api_secret": _env_secret_ref(
                    "INTERNAL_API_SECRET", "internal_api_secret"
                ),
            },
        },
        "metadata": {
            "organization_id": str(run_test.organization_id),
            "run_id": run_id,
        },
    }
    return job


def _saved_run_persona(test_execution: Any) -> dict[str, Any] | None:
    """The saved persona a run was started with, as create_selected_harness_run stores it."""
    metadata = getattr(test_execution, "execution_metadata", None)
    persona = metadata.get("persona") if isinstance(metadata, dict) else None
    return persona if isinstance(persona, dict) and persona else None


def _load_scenarios(scenario_ids: list[str], run_test) -> list[Scenarios]:
    """The named scenarios of the run test's organization and workspace, in
    the given order; any other id is left out."""
    by_id = {
        str(scenario.id): scenario
        for scenario in Scenarios.objects.filter(
            run_test_scenario_scope(run_test), id__in=scenario_ids, deleted=False
        )
    }
    return [by_id[sid] for sid in scenario_ids if sid in by_id]


def _persona_for_scenario(scenario: Scenarios) -> dict[str, Any]:
    situation = (scenario.description or scenario.source or scenario.name or "").strip()
    return {
        "persona": {"name": scenario.name or "customer"},
        "situation": situation or f"Interact about: {scenario.name}",
        "outcome": "Get the request resolved.",
    }


def _personas_for_scenarios(
    scenarios: list[Scenarios],
    selected_keys: set[tuple[str, str | None]] | None = None,
    row_order: list[str] | None = None,
    run_persona: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Expand dataset scenarios into one SDK test case per platform row.

    The ALK sink allocates CallExecutions in scenario order and then dataset-row
    order. The hosted job must use that same order: otherwise a ten-row scenario
    allocates ten calls but the SDK submits only one report, leaving nine calls
    permanently pending.

    ``selected_keys`` (rerun scope) filters to only the given
    ``(scenario_id, row_id)`` cases while preserving that canonical order, so a
    partial rerun's job cases line up positionally with the exact rows ALK
    ``/batch`` re-adopts. ``None`` builds every case (a full run).

    ``row_order`` lists row ids in the order ALK ``/batch`` hands back an
    execution's calls when that is not row order; those rows come first, in it.
    An empty list (``[]``) means a grouped manifest yielded no calls and builds
    zero cases, distinct from ``None`` (a normal full run).
    """
    if row_order is not None and not row_order:
        if selected_keys:
            raise HostedRunnerBuildError(
                "selected call executions could not be mapped one-to-one to runner "
                f"cases (matched 0 of {len(selected_keys)})"
            )
        return []
    rank = {row_id: index for index, row_id in enumerate(row_order or [])}
    dataset_ids = [scenario.dataset_id for scenario in scenarios if scenario.dataset_id]
    rows_by_dataset: dict[Any, list[Row]] = defaultdict(list)
    rows = list(Row.objects.filter(dataset_id__in=dataset_ids).order_by("order"))
    for row in rows:
        rows_by_dataset[row.dataset_id].append(row)

    values_by_row: dict[Any, dict[str, str | None]] = defaultdict(dict)
    for cell in Cell.objects.filter(row_id__in=[row.id for row in rows]).select_related(
        "column"
    ):
        values_by_row[cell.row_id][cell.column.name] = cell.value

    def _selected(key: tuple[str, str | None]) -> bool:
        return selected_keys is None or key in selected_keys

    personas: list[dict[str, Any]] = []
    for scenario in scenarios:
        if not scenario.dataset_id:
            if _selected((str(scenario.id), None)):
                personas.append(_persona_for_scenario(scenario))
            continue

        scenario_rows = rows_by_dataset.get(scenario.dataset_id, [])
        if not scenario_rows:
            raise HostedRunnerBuildError(
                f"scenario {scenario.id} has a dataset with no rows"
            )
        if rank:
            scenario_rows = sorted(
                scenario_rows, key=lambda row: rank.get(str(row.id), len(rank))
            )
        for row in scenario_rows:
            if _selected((str(scenario.id), str(row.id))):
                personas.append(
                    _persona_for_dataset_row(scenario, values_by_row[row.id])
                )

    if selected_keys is not None and len(personas) != len(selected_keys):
        raise HostedRunnerBuildError(
            "selected call executions could not be mapped one-to-one to runner "
            f"cases (matched {len(personas)} of {len(selected_keys)})"
        )
    if isinstance(run_persona, dict) and run_persona:
        overlay = {
            k: v
            for k, v in run_persona.items()
            if k not in ("id", "simulation_type") and v not in (None, "", [])
        }
        for case in personas:
            base = dict(case.get("persona") or {})
            base.update(overlay)
            case["persona"] = base
    return personas


def _persona_for_dataset_row(
    scenario: Scenarios, row_values: dict[str, str | None]
) -> dict[str, Any]:
    values = dict(row_values)
    raw_persona = values.pop("persona", None)
    persona = _parse_persona(raw_persona)
    persona.setdefault("name", scenario.name or "customer")

    situation = str(values.pop("situation", "") or "").strip()
    outcome = str(values.pop("outcome", "") or "").strip()
    for key, value in values.items():
        if value not in (None, ""):
            persona.setdefault(key, value)

    return {
        "persona": persona,
        "situation": situation or f"Interact about: {scenario.name}",
        "outcome": outcome or "Get the request resolved.",
    }


def _parse_persona(value: str | None) -> dict[str, Any]:
    if not value:
        return {}
    for parser in (json.loads, ast.literal_eval):
        try:
            parsed = parser(value)
        except (SyntaxError, ValueError, TypeError, json.JSONDecodeError):
            continue
        if isinstance(parsed, dict):
            return parsed
    return {"description": value}


TARGET_API_KEY_ENV = "ALK_RUNNER_TARGET_API_KEY"


def _build_target(
    agent_definition, *, run_id: str | None = None, agent_version=None
) -> dict[str, Any]:
    credentials = _chat_target_credentials(
        agent_definition, agent_version=agent_version
    )
    if getattr(credentials, "https_required", False):
        from simulate.services.agent_definition import STORED_KEY_NEEDS_HTTPS

        raise HostedRunnerBuildError(
            "the chat endpoint is not https, so its stored key is not sent",
            public_message=STORED_KEY_NEEDS_HTTPS,
        )
    server_url = getattr(credentials, "server_url", None) if credentials else None
    if server_url:
        from tracer.services.simulation_mark import simulation_request_headers

        # The http target authenticates only with the customer's own stored
        # key for this endpoint, resolved by the runner activity from
        # ProviderCredentials. With no stored key the target gets no secret
        # ref at all (no Authorization header); it never takes a value from
        # the worker's environment.
        secret_refs: dict[str, dict[str, Any]] = {}
        if getattr(credentials, "api_key", ""):
            secret_refs["api_key"] = {
                **_provider_credential_ref(TARGET_API_KEY_ENV, credentials, "api_key"),
                "purpose": "api_key",
            }
        return {
            "adapter": "http",
            "adapter_version": "1",
            "config": {
                "url": server_url,
                "headers": simulation_request_headers(run_id=run_id),
            },
            "secret_refs": secret_refs,
            "required_capabilities": ["text"],
        }

    default_target = getattr(
        settings, "ALK_RUNNER_DEFAULT_CHAT_TARGET", None
    ) or os.getenv("ALK_RUNNER_DEFAULT_CHAT_TARGET")
    if not default_target:
        raise HostedRunnerBuildError(
            "no chat target: no stored chat endpoint source and "
            "ALK_RUNNER_DEFAULT_CHAT_TARGET is unset"
        )
    return {
        "adapter": "callable",
        "adapter_version": "1",
        "config": {"target": default_target},
        "secret_refs": {},
        "required_capabilities": ["text"],
    }


def _chat_target_credentials(agent_definition, agent_version=None):
    """The stored row naming the http chat endpoint and its key, if any.

    Only an explicit HTTP / OpenAI-compatible chat endpoint (``provider="others"``
    and ``agent_type="text"`` with an ``http://`` or ``https://`` ``websocket_url``)
    returns a chat target credential object. Its key is the agent's own stored
    row's; a save that switches the agent away from a voice provider (Vapi,
    Retell, LiveKit) does not carry that provider's key onto the row, and a save
    that moves the endpoint URL needs the key typed again.

    A stored key is only ever sent over https. For an ``http://`` endpoint the
    object carries no key and sets ``https_required``, so the build refuses the
    run rather than send the key in clear text.
    """
    from types import SimpleNamespace

    resolved_version = _resolve_agent_version(agent_definition, agent_version)
    snapshot = getattr(resolved_version, "configuration_snapshot", None)
    snap_dict = snapshot if isinstance(snapshot, dict) else {}
    latest_version = getattr(agent_definition, "latest_version", None)
    is_latest_version = (
        resolved_version is None
        or latest_version is None
        or getattr(resolved_version, "id", None) == getattr(latest_version, "id", None)
    )
    # Pre-PR snapshots have no ``websocket_url`` key at all. For an older
    # version with a legacy snapshot, keep the consistent definition-URL +
    # latest-version credential pair rather than dropping the endpoint or
    # pairing an older credential with a newer endpoint URL.
    legacy = not is_latest_version and "websocket_url" not in snap_dict
    cred_version = latest_version if legacy else resolved_version
    cred_snapshot = getattr(cred_version, "configuration_snapshot", None)
    cred_snap_dict = cred_snapshot if isinstance(cred_snapshot, dict) else {}

    def _chat_field(name: str, *, allow_definition_fallback: bool = True) -> str:
        val = snap_dict.get(name)
        if allow_definition_fallback and (val is None or str(val).strip() == ""):
            val = getattr(agent_definition, name, "")
        return str(val or "").strip()

    provider = _chat_field("provider").lower()
    agent_type = _chat_field("agent_type").lower()
    if provider != "others" or agent_type != "text":
        return None
    latest_snap = getattr(latest_version, "configuration_snapshot", None)
    latest_has_url = isinstance(latest_snap, dict) and bool(
        str(latest_snap.get("websocket_url") or "").strip()
    )
    endpoint_url = _chat_field(
        "websocket_url",
        allow_definition_fallback=is_latest_version or legacy or not latest_has_url,
    )
    if not endpoint_url.startswith(("http://", "https://")):
        return None

    from simulate.services.agent_definition import takes_stored_key
    from simulate.services.voice_binding import MARKER

    cred_row = None
    has_voice_stamp = bool(cred_snap_dict.get(MARKER))
    for candidate in (
        getattr(cred_version, "credentials", None),
        getattr(agent_definition, "credentials_legacy", None),
    ):
        if candidate is None:
            continue
        explicit_provider = getattr(candidate, "provider", None)
        provider_type = getattr(candidate, "provider_type", None)
        cand_provider = str(explicit_provider or provider_type or "").strip().lower()
        if cand_provider in ("others", ""):
            cred_row = candidate
            break
        # `_unbound_plan` stores non-voice keys in `ProviderCredentials` with `provider_type="vapi"`
        # without a voice-binding stamp or voice target fields.
        if (
            cand_provider == "vapi"
            and explicit_provider is None
            and not has_voice_stamp
            and not str(getattr(candidate, "assistant_id", "") or "").strip()
            and not str(getattr(candidate, "agent_name", "") or "").strip()
            and not str(getattr(candidate, "server_url", "") or "").strip()
        ):
            cred_row = candidate
            break

    raw_key = ""
    if cred_row is not None:
        decrypt = getattr(cred_row, "get_api_key", None)
        raw_key = str(
            decrypt() if callable(decrypt) else (getattr(cred_row, "api_key", "") or "")
        ).strip()
    cred_id = getattr(cred_row, "id", None) if cred_row else None
    api_key = raw_key if cred_id is not None else ""
    https_required = bool(api_key) and not takes_stored_key(endpoint_url)
    if https_required:
        # Neither the key nor the URL is logged.
        logger.warning(
            "hosted_chat_target_key_withheld",
            reason="endpoint_not_https",
            agent_definition_id=str(getattr(agent_definition, "id", "") or ""),
            credential_id=str(cred_id),
        )
        api_key = ""
    return SimpleNamespace(
        id=cred_id,
        server_url=endpoint_url,
        api_key=api_key,
        https_required=https_required,
    )


def _sink_api_url() -> str | None:
    return (
        getattr(settings, "ALK_RUNNER_API_URL", None)
        or os.getenv("ALK_RUNNER_API_URL")
        or os.getenv("FI_BASE_URL")
    )


def _env_secret_ref(env_var: str, purpose: str) -> dict[str, str]:
    return {"manager": "env", "key": env_var, "purpose": purpose}


# ---------------------------------------------------------------------------
# Voice runner jobs (#149) — webrtc / vapi_websocket / retell_webcall / sip
#
# The backend never imports the SDK: a voice job carries the same JSON-shaped
# ``VoiceRunConfig`` the child hydrates into ``AgentDefinition`` /
# ``LiveKitSimulatorRuntime`` / ``Scenario`` / ``SimulatorAgentDefinition``. The
# transport is derived from the platform's provider + phone the same way the
# native ``prepare_call`` does. Only ``voice_sip`` reaches the DID pool.
# ---------------------------------------------------------------------------

_ENV_LIVEKIT_URL = "LIVEKIT_URL"
_ENV_LIVEKIT_API_KEY = "LIVEKIT_API_KEY"
_ENV_LIVEKIT_API_SECRET = "LIVEKIT_API_SECRET"


def _leased_room_reuse_enabled() -> bool:
    # Read as an attribute only (never through ``_voice_setting``): its
    # settings-or-env fallback would let a stray environment string override
    # an explicit ``False`` and would read the string "false" as true.
    return bool(getattr(settings, "HOSTED_RUNNER_LEASED_ROOM_REUSE", False))


def _positive_setting(name: str, default: int) -> int:
    """A non-negative admission limit from settings; a bad value falls back to
    the default, and 0 disables the limit."""
    try:
        value = int(getattr(settings, name, default))
    except (TypeError, ValueError):
        return default
    return value if value >= 0 else default


def _enforce_hosted_voice_admission(
    case_count: int,
    *,
    max_call_minutes: int,
    effective_concurrency: int,
    leased_room: bool,
) -> None:
    """Refuse a hosted voice run that would reserve a runner child slot — and,
    for a leased-DID run, the one scarce leased number — for too many cases or
    too much wall-clock, before the workflow is dispatched. A global cap guards
    every hosted voice job (telephony and single-concurrency web runs are serial
    and otherwise unbounded); a leased-DID run additionally honours a tighter
    cap. Any limit set to 0 disables that specific check.
    """
    estimated = _hosted_run_seconds(
        case_count,
        _max_seconds_for(max_call_minutes),
        effective_concurrency=effective_concurrency,
        leased_room=leased_room,
    )

    max_cases = _positive_setting("HOSTED_RUNNER_MAX_CASES", 500)
    if max_cases and case_count > max_cases:
        raise HostedRunnerBuildError(
            f"hosted voice run selected {case_count} scenario rows but a run is "
            f"capped at {max_cases}; split it into smaller runs or raise "
            "HOSTED_RUNNER_MAX_CASES"
        )
    max_wallclock = _positive_setting(
        "HOSTED_RUNNER_MAX_WALLCLOCK_SECONDS", 6 * 60 * 60
    )
    if max_wallclock and estimated > max_wallclock:
        raise HostedRunnerBuildError(
            f"hosted voice run would reserve a runner slot about "
            f"{int(estimated // 60)} min ({case_count} rows at "
            f"{max_call_minutes} min each), over the {int(max_wallclock // 60)} "
            "min cap; reduce the row count or the per-call ceiling, chunk the "
            "run, or raise HOSTED_RUNNER_MAX_WALLCLOCK_SECONDS"
        )

    if not leased_room:
        return

    max_leased_cases = _positive_setting("HOSTED_RUNNER_LEASED_ROOM_MAX_CASES", 25)
    if max_leased_cases and case_count > max_leased_cases:
        raise HostedRunnerBuildError(
            f"phone simulation selected {case_count} scenario rows but a leased-"
            f"number run is capped at {max_leased_cases}; split it into smaller "
            "runs or raise HOSTED_RUNNER_LEASED_ROOM_MAX_CASES"
        )
    max_leased_wallclock = _positive_setting(
        "HOSTED_RUNNER_LEASED_ROOM_MAX_WALLCLOCK_SECONDS", 4 * 60 * 60
    )
    if max_leased_wallclock and estimated > max_leased_wallclock:
        raise HostedRunnerBuildError(
            f"phone simulation would hold the leased number about "
            f"{int(estimated // 60)} min ({case_count} rows at "
            f"{max_call_minutes} min each), over the "
            f"{int(max_leased_wallclock // 60)} min cap; reduce the row count or "
            "the per-call ceiling, or raise "
            "HOSTED_RUNNER_LEASED_ROOM_MAX_WALLCLOCK_SECONDS"
        )


def _build_voice_job(
    *,
    mode: str,
    run_id: str,
    run_test,
    agent_definition,
    agent_version,
    scenarios: list[Scenarios],
    simulator_agent=None,
    selected_keys: set[tuple[str, str | None]] | None = None,
    row_order: list[str] | None = None,
) -> dict[str, Any]:
    credentials = _voice_credentials(agent_definition, agent_version)
    provider = _voice_provider(agent_definition, credentials, agent_version)
    inbound = _resolve_agent_inbound(agent_version, agent_definition)
    target_speaks_first = _resolve_target_speaks_first(agent_version, agent_definition)
    transport_kind = _voice_transport_kind(
        agent_definition, provider, inbound, agent_version
    )
    dataset = _personas_for_scenarios(
        scenarios, selected_keys=selected_keys, row_order=row_order
    )

    if (transport_kind in {"sip_inbound", "sip_outbound"}) != (mode == _VOICE_SIP_MODE):
        raise HostedRunnerBuildError(
            f"mode {mode} does not match transport {transport_kind}"
        )
    # Only phone runs pick a carrier, so a bad TELEPHONY_PROVIDER cannot fail
    # a web or chat voice build.
    telephony_provider = (
        _telephony_provider() if transport_kind in _SIP_TRANSPORTS else None
    )

    # A run whose target DIALS our leased number (sip_inbound with an
    # originator) serves one scenario per leased room; a multi-scenario run
    # is refused unless reuse is switched on (D10).
    originator = _provider_profile(provider)["sip_inbound_originator"]
    leased_room = transport_kind == "sip_inbound" and bool(originator)
    # A run whose target DIALS our leased number serves one scenario per leased
    # room; a multi-scenario run is refused unless reuse is switched on (D10).
    if leased_room and len(dataset) > 1 and not _leased_room_reuse_enabled():
        raise HostedRunnerBuildError(
            f"phone simulation selected {len(dataset)} scenario rows but "
            "this runner serves one scenario per leased number; select a "
            "single scenario row, or enable HOSTED_RUNNER_LEASED_ROOM_REUSE "
            "on a runner whose simulator kit supports sequential room "
            "reuse"
        )
    # Every hosted voice job reserves a runner child slot for its full
    # wall-clock (telephony and single-concurrency web runs are serial), and a
    # leased-DID run also holds the one scarce number; bound the reservation
    # before the workflow is dispatched (D15 dropped the old flat ceilings;
    # these replace them with settings-tunable global and leased caps).
    _enforce_hosted_voice_admission(
        len(dataset),
        max_call_minutes=_max_call_minutes(simulator_agent),
        effective_concurrency=_effective_voice_concurrency(
            transport_kind, _target_max_concurrency(credentials), len(dataset)
        ),
        leased_room=leased_room,
    )

    secret_env: list[dict[str, Any]] = []
    agent_def, target_secret = _voice_agent_definition(
        agent_definition,
        provider,
        transport_kind,
        credentials,
        agent_version=agent_version,
    )
    secret_env.extend(target_secret)

    livekit_runtime, runtime_secret = _voice_livekit_runtime(
        run_id, provider, transport_kind, credentials
    )
    secret_env.extend(runtime_secret)

    job = {
        "schema_version": _JOB_SCHEMA_VERSION,
        "job_id": uuid.uuid4().hex,
        "mode": mode,
        "voice": {
            "agent_definition": agent_def,
            "scenario": {
                "name": run_test.name or "hosted-voice-run",
                "dataset": dataset,
            },
            "livekit_runtime": livekit_runtime,
            "simulator": _voice_simulator_config(dataset),
            "params": _voice_params(
                transport_kind,
                inbound=inbound,
                case_count=len(dataset),
                max_concurrency=_target_max_concurrency(credentials),
                max_call_minutes=_max_call_minutes(simulator_agent),
                target_speaks_first=target_speaks_first,
                leased_room=leased_room,
            ),
        },
        "sink": {
            "api_url": _sink_api_url(),
            "run_test_id": str(run_test.id),
            "test_execution_id": run_id,
            "secret_refs": {
                "internal_api_secret": _env_secret_ref(
                    "INTERNAL_API_SECRET", "internal_api_secret"
                ),
            },
        },
        "metadata": {
            "organization_id": str(run_test.organization_id),
            "run_id": run_id,
            "provider": provider,
            "transport": transport_kind,
            "secret_env": secret_env,
            # Phone jobs only: the runner picks the lease pool from it.
            **(
                {"telephony_provider": telephony_provider}
                if telephony_provider is not None
                else {}
            ),
        },
    }
    return job


def _resolve_agent_version(agent_definition, agent_version):
    """The version whose ``configuration_snapshot`` is the source of truth.

    One versionless ladder for the whole module: active_version, else
    latest_version — same rung ``resolve_run_agent_version`` ends on.
    """
    if agent_version is not None:
        return agent_version
    return getattr(agent_definition, "active_version", None) or getattr(
        agent_definition, "latest_version", None
    )


def _agent_field(agent_definition, agent_version, name: str, default=None):
    """Read an agent attribute from the version snapshot, never the definition.

    ``AgentDefinition``'s columns mirror only the latest save and are slated
    for retirement; a run is pinned to an ``AgentVersion`` and must see that
    version's ``configuration_snapshot``. When the snapshot is a dict it is
    authoritative — a key it lacks means "unset", the definition is not
    consulted. Only an agent with no version at all (no snapshot dict) falls
    back to the definition column.
    """
    version = _resolve_agent_version(agent_definition, agent_version)
    snapshot = getattr(version, "configuration_snapshot", None)
    if isinstance(snapshot, dict):
        return snapshot.get(name, default)
    return getattr(agent_definition, name, default)


def agent_field_for_version(agent_definition, agent_version, name: str, default=None):
    """Read an agent field for an exact, already-resolved version — for a
    caller with no ``RunTest`` row to hand ``agent_field_for_run`` (e.g. one
    not yet saved)."""
    return _agent_field(agent_definition, agent_version, name, default)


def resolve_run_agent_version(run_test, test_execution=None):
    """The one version ladder shared by the builder and the view.

    ``run_test.agent_version`` (the RunTest's own pin — what a fresh dispatch
    or a rerun request carries) wins; then ``test_execution.agent_version``
    (the native activity backfills this after a run starts, so a rerun of a
    natively-executed run can carry a pin the RunTest itself never had); then
    the definition's ``active_version``, falling back to ``latest_version`` —
    the same last rung every other version-resolving call site in this app
    uses (``views/agent_definition.py``, ``views/agent_version.py``,
    ``serializers/agent_definition.py``), so an unpinned run picks the same
    version the rest of the platform would call current.
    """
    if run_test.agent_version is not None:
        return run_test.agent_version
    backfilled = getattr(test_execution, "agent_version", None)
    if backfilled is not None:
        return backfilled
    agent_definition = run_test.agent_definition
    return getattr(agent_definition, "active_version", None) or getattr(
        agent_definition, "latest_version", None
    )


# Distinguishes an omitted ``agent_version=`` from an explicit ``None``: an
# explicit ``None`` skips the run/execution rungs below, but ``_agent_field``
# still resolves the definition's own active/latest ladder for that ``None``
# (it reaches the column only when the agent has neither).
_UNSET = object()


def agent_field_for_run(
    run_test, name: str, default=None, *, test_execution=None, agent_version=_UNSET
):
    """Read an agent field for a run test the same way the builder does.

    Resolves the version with :func:`resolve_run_agent_version` and reads the
    field through :func:`_agent_field`, so a view-side eligibility check (an
    ``agent_type`` gate, say) agrees with what the builder will read for the
    same run/execution instead of re-deriving its own, possibly different,
    answer from the definition column directly. ``agent_version``, when
    given (including an explicit ``None``), is read verbatim instead of going
    through the run/execution ladder — for a caller that already resolved the
    exact version to check (e.g. a version change pending in the same
    request that hasn't been saved onto ``run_test`` yet). An explicit
    ``None`` still resolves through ``_agent_field``'s own definition-level
    fallback (``active_version`` or ``latest_version``), not straight to the
    column.
    """
    resolved_version = (
        agent_version
        if agent_version is not _UNSET
        else resolve_run_agent_version(run_test, test_execution)
    )
    return _agent_field(run_test.agent_definition, resolved_version, name, default)


def _target_uses_phone(agent_definition, agent_version=None) -> bool:
    contact_number = _agent_field(agent_definition, agent_version, "contact_number", "")
    return bool(str(contact_number or "").strip())


def _voice_credentials(agent_definition, agent_version):
    """Provider credentials for the target, preferring the versioned row (the
    native path reads ``agent_version.credentials``) then the legacy 1:1 on the
    agent definition. Returns None when neither exists.

    An unpinned run now reaches here with ``agent_version`` resolved to
    active/latest (``resolve_run_agent_version``) rather than ``None``, so
    this prefers that version's own credentials over ``credentials_legacy`` —
    intended: the platform's credential-editing endpoints write to the
    version-scoped row, not the legacy one.
    """
    if agent_version is not None:
        credentials = getattr(agent_version, "credentials", None)
        if credentials is not None:
            return credentials
    return getattr(agent_definition, "credentials_legacy", None)


def _voice_provider(agent_definition, credentials, agent_version=None) -> str:
    provider = (
        getattr(credentials, "provider_type", None)
        or _agent_field(agent_definition, agent_version, "provider", None)
        or "livekit"
    )
    return str(provider).strip().lower()


def _resolve_agent_inbound(agent_version, agent_definition) -> bool:
    """Resolve the agent's inbound/outbound intent the way native does.

    Same whole-dict precedence as ``_agent_field``: once the pinned version has
    a snapshot dict, it alone decides — a key it lacks means "unset" and
    defaults to inbound, the ``AgentDefinition.inbound`` column is NOT
    consulted. Only an agent with no version at all (no snapshot dict) falls
    back to the column. A later definition-level toggle must not reach back
    and flip the call direction of an older pinned version that predates it.
    """
    raw_inbound = _agent_field(agent_definition, agent_version, "inbound", True)
    if isinstance(raw_inbound, str):
        return raw_inbound.strip().lower() == "true"
    return bool(raw_inbound)


def _resolve_target_speaks_first(agent_version, agent_definition) -> bool | None:
    """Resolve the explicit "does the target agent speak first?" toggle.

    Tri-state: ``True``/``False`` override the conversation direction; ``None``
    means "auto" (derive from inbound/outbound). Same whole-dict precedence as
    ``_agent_field`` (see ``_resolve_agent_inbound``): a snapshot dict silent on
    the key means "unset" (``None`` — auto), not a column fallback; only a
    version with no snapshot dict at all falls back to the
    ``AgentDefinition.target_speaks_first`` column. Coerces the
    ``"true"``/``"false"`` strings the snapshot may hold (``bool("false")`` is
    truthy — must parse, not cast).
    """
    raw = _agent_field(agent_definition, agent_version, "target_speaks_first", None)
    if raw is None:
        return None
    if isinstance(raw, str):
        return raw.strip().lower() == "true"
    return bool(raw)


def _voice_transport_kind(
    agent_definition, provider: str, inbound: bool, agent_version=None
) -> str:
    if _target_uses_phone(agent_definition, agent_version):
        # From the target agent's perspective: an inbound agent receives the
        # call, so the simulator dials out to it (sip_outbound); an outbound
        # agent places the call, so it dials the simulator's leased DID
        # (sip_inbound). Mirrors the native is_outbound gate.
        return "sip_outbound" if inbound else "sip_inbound"
    return _provider_profile(provider)["web_transport_kind"]


def _provider_credential_ref(env_var: str, credentials, field: str) -> dict[str, Any]:
    return {
        "key": env_var,
        "manager": "provider_credentials",
        "credential_id": str(credentials.id),
        "field": field,
    }


def _env_passthrough_ref(env_var: str) -> dict[str, Any]:
    return {"key": env_var, "manager": "env", "source": env_var}


def _vapi_control_secret_ref(credentials) -> dict[str, Any] | None:
    """Use the authorized target credential row's saved Vapi control config.

    ``config_json.monitorPlan.controlAuthenticationEnabled`` declares the
    target's control policy. Its customer-owned public control key is the row's
    encrypted ``api_secret`` (saved on the agent's Vapi connection); a plaintext
    ``config_json.public_api_key`` is read only for rows that already hold one.
    Only the credential reference enters the job payload. This does not fetch
    provider configuration or use worker-env credentials.
    """
    config = getattr(credentials, "config_json", None) or {}
    plan = config.get("monitorPlan", {}) if isinstance(config, dict) else None
    authenticated = (
        plan.get("controlAuthenticationEnabled", False)
        if isinstance(plan, dict)
        else None
    )
    if type(authenticated) is not bool:
        raise HostedRunnerBuildError(
            "invalid Vapi control authentication configuration"
        )
    if not authenticated:
        return None
    _require(getattr(credentials, "id", None), "Vapi customer credential")
    saved_key = getattr(credentials, "api_secret", None)
    public_key = saved_key if isinstance(saved_key, str) and saved_key else None
    if public_key is None:
        public_key = config.get("public_api_key")
    if not isinstance(public_key, str) or not public_key.strip():
        if not is_cloud_env(getattr(settings, "CLOUD_DEPLOYMENT", "") or ""):
            # v1.56.1 self-host parity: the operator is the customer. The
            # activity may use their worker public key, never on Cloud.
            return None
        # On Cloud retain the reference even when its value is absent. The
        # activity refuses before spawn and returns a user-facing failure detail
        # (a build-activity exception would become a generic ActivityError).
    return _provider_credential_ref(
        "VAPI_PUBLIC_API_KEY", credentials, "public_api_key"
    )


def _voice_agent_definition(
    agent_definition,
    provider: str,
    transport_kind: str,
    credentials,
    agent_version=None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    def field(name: str, default=None):
        return _agent_field(agent_definition, agent_version, name, default)

    name = field("agent_name") or f"{provider}-target"
    system_prompt = (
        str(field("description") or "")
    ).strip() or "You are a helpful voice agent."
    agent_def: dict[str, Any] = {"name": name, "system_prompt": system_prompt}
    secret_env: list[dict[str, Any]] = []

    profile = _provider_profile(provider)
    if transport_kind in {"webrtc", "vapi_websocket", "retell_webcall"}:
        if profile["target_id_field"] is None:
            # webrtc: reached by managed dispatch on the agent name, no target
            agent_def["agent_name"] = (
                getattr(credentials, "agent_name", "") or field("assistant_id") or name
            )
            agent_def["transport"] = {"kind": transport_kind}
        else:
            env_var = profile["api_key_env"]
            agent_def["target"] = {
                "provider": provider,
                profile["target_id_field"]: _require(
                    getattr(credentials, "assistant_id", None) or field("assistant_id"),
                    f"{provider} {profile['target_id_field']}",
                ),
                "api_key_env": env_var,
            }
            agent_def["transport"] = {"kind": transport_kind}
            if profile["emits_web_evidence"]:
                agent_def["provider_evidence"] = {
                    "provider": provider,
                    "call_id_source": "originator_response",
                }
            secret_env.append(_credential_or_env(env_var, credentials, "api_key"))
            if provider == "vapi":
                control_ref = _vapi_control_secret_ref(credentials)
                if control_ref is not None:
                    secret_env.append(control_ref)
    elif transport_kind == "sip_outbound":
        sip_call_to = _require_e164(field("contact_number"), "agent contact_number")
        from simulate.services.phone_telephony import dial_destination_error

        if destination_error := dial_destination_error(sip_call_to):
            raise HostedRunnerBuildError(
                f"voice runner job disallowed agent contact_number: {destination_error}"
            )
        carrier = _telephony_provider()
        agent_def["transport"] = {
            "kind": "sip_outbound",
            "sip_trunk_id": _require(
                _carrier_setting("LIVEKIT_OUTBOUND_TRUNK_ID", carrier),
                _carrier_setting_name("LIVEKIT_OUTBOUND_TRUNK_ID", carrier),
            ),
            "sip_number": _require(
                _carrier_setting("PSTN_CALLER_NUMBER", carrier),
                _carrier_setting_name("PSTN_CALLER_NUMBER", carrier),
            ),
            "sip_call_to": sip_call_to,
            "participant_identity": "sip-caller-{invocation_id}-{test_case_id}",
            "answer_timeout_seconds": 60,
        }
    elif transport_kind == "sip_inbound":
        # The DID + dispatch rule are leased by the runner activity (voice_sip
        # only) and injected before the child runs — not known at build time.
        transport: dict[str, Any] = {
            "kind": "sip_inbound",
            "readiness_timeout_seconds": 120,
        }
        originator = profile["sip_inbound_originator"]
        if originator is not None:
            transport["inbound_call_originator"] = originator
            env_var = _PROVIDER_ENV[originator]["api_key"]
            secret_env.append(_credential_or_env(env_var, credentials, "api_key"))
            if originator == "vapi":
                control_ref = _vapi_control_secret_ref(credentials)
                if control_ref is not None:
                    secret_env.append(control_ref)
            for job_field_name, source_attribute, validator in profile[
                "sip_inbound_originator_fields"
            ]:
                value = getattr(credentials, source_attribute, None) or field(
                    source_attribute
                )
                label = f"{provider} {job_field_name}"
                transport[job_field_name] = validator(value, label)
            # ALK requires provider evidence for any API-originated call so the
            # originator response's call id is retained and reconciled, with an
            # explicit poll budget rather than an inherited model default.
            agent_def["provider_evidence"] = {
                "provider": originator,
                "call_id_source": "originator_response",
                "poll_interval_seconds": 3,
                "poll_deadline_seconds": 45,
            }
        agent_def["transport"] = transport
    else:  # pragma: no cover - guarded upstream
        raise HostedRunnerBuildError(f"unknown transport: {transport_kind}")

    return agent_def, secret_env


def _voice_livekit_runtime(
    run_id: str, provider: str, transport_kind: str, credentials
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The simulator's LiveKit room. For a native LiveKit target (webrtc) the
    room lives on the customer's project (their agent is registered there), so
    the runtime uses the customer credentials. Every other transport runs the
    simulator on the platform (system) LiveKit."""
    room_name = f"hosted-{run_id}-{{test_case_id}}"
    if transport_kind == "webrtc" and credentials is not None:
        url = getattr(credentials, "server_url", "") or _voice_setting("LIVEKIT_URL")
        runtime = {
            "url": _require(url, "livekit server_url"),
            "room_name": room_name,
            "api_key_env": _ENV_LIVEKIT_API_KEY,
            "api_secret_env": _ENV_LIVEKIT_API_SECRET,
        }
        secret_env = [
            _credential_or_env(_ENV_LIVEKIT_API_KEY, credentials, "api_key"),
            _credential_or_env(_ENV_LIVEKIT_API_SECRET, credentials, "api_secret"),
        ]
        return runtime, secret_env

    runtime = {
        "url": _require(_voice_setting("LIVEKIT_URL"), "system LIVEKIT_URL"),
        "room_name": room_name,
        "api_key_env": _ENV_LIVEKIT_API_KEY,
        "api_secret_env": _ENV_LIVEKIT_API_SECRET,
    }
    secret_env = [
        _env_passthrough_ref(_ENV_LIVEKIT_API_KEY),
        _env_passthrough_ref(_ENV_LIVEKIT_API_SECRET),
    ]
    return runtime, secret_env


def _voice_simulator_config(
    dataset: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    stt = {
        "provider": _voice_setting("SIMULATOR_STT_PROVIDER") or "deepgram",
        "model": _voice_setting("SIMULATOR_STT_MODEL") or "nova-3",
    }
    language = _voice_setting("SIMULATOR_STT_LANGUAGE") or _dataset_language(dataset)
    if language:
        stt["language"] = language

    # The simulator must SPEAK the persona's language, so the hosted runner
    # picks the voice model per language (the SDK just builds whatever provider
    # it is handed). English keeps Deepgram Aura-2 andromeda (cheaper, natural);
    # every other/unknown language uses the multilingual streaming Gemini voice,
    # because Deepgram Aura-2 is English-only and a non-English persona would
    # otherwise come out as English gibberish. Env overrides
    # (SIMULATOR_TTS_PROVIDER / SIMULATOR_TTS_MODEL) still win per field.
    if _is_english_language(language):
        default_tts_provider, default_tts_model = "deepgram", "aura-2-andromeda-en"
    else:
        default_tts_provider, default_tts_model = (
            "gemini",
            "gemini-3.1-flash-tts-preview",
        )
    tts = {
        "provider": _voice_setting("SIMULATOR_TTS_PROVIDER") or default_tts_provider,
        "model": _voice_setting("SIMULATOR_TTS_MODEL") or default_tts_model,
    }

    return {
        "llm": {
            # Match ALK's supported default and the credential present in the
            # hosted worker. The previous Google default selected Vertex from
            # a configured-but-unmounted credentials path, so the simulator
            # never spoke and otherwise-connected calls timed out.
            "provider": _voice_setting("SIMULATOR_LLM_PROVIDER") or "openai",
            "model": _voice_setting("SIMULATOR_LLM_MODEL") or "gpt-4.1",
        },
        "stt": stt,
        "tts": tts,
    }


def _is_english_language(language: str | None) -> bool:
    """Only a language explicitly resolved to English routes to Deepgram; an
    unknown/unset or ``multi`` language uses the multilingual Gemini voice
    (routing English gibberish to a non-English persona is the failure to
    avoid, so unknown defaults to multilingual)."""
    if not language:
        return False
    return language.strip().lower().replace("_", "-").split("-")[0] == "en"


def _dataset_language(dataset: list[dict[str, Any]] | None) -> str | None:
    languages = {
        str(persona["language"]).strip().lower()
        for case in dataset or []
        if isinstance((persona := case.get("persona")), dict)
        and persona.get("language")
    }
    if not languages:
        return None
    if len(languages) > 1:
        return "multi"
    label_to_code = {
        label.lower(): code for code, label in AgentDefinition.LanguageChoices.choices
    }
    return label_to_code.get(languages.pop())


def _max_call_minutes(simulator_agent) -> int:
    """Per-call conversation ceiling in minutes from the simulator agent (the
    native ``max_call_duration_in_minutes``), defaulting to 30."""
    value = getattr(simulator_agent, "max_call_duration_in_minutes", None)
    try:
        return max(1, int(value)) if value else _DEFAULT_MAX_CALL_MINUTES
    except (TypeError, ValueError):
        return _DEFAULT_MAX_CALL_MINUTES


def _target_max_concurrency(credentials) -> int:
    """Per-agent session ceiling that bounds concurrent cases within a run.

    Reads the same ``ProviderCredentials.max_concurrency`` column for every
    provider (livekit / vapi / retell), so web-call targets run cases in
    parallel just like native LiveKit. Missing creds fall back to serial.
    Telephony (SIP) is clamped back to 1 downstream (``_voice_params`` and the
    engine's ``profile.is_sip``) since a run leases a single DID. The ceiling is
    clamped to ``DEFAULT_ORG_LIMIT`` here too — serializer validation only guards
    new writes, so a stored row above the cap would otherwise run hot."""
    from simulate.temporal.constants import DEFAULT_ORG_LIMIT

    if credentials is None:
        return 1
    try:
        value = max(1, int(getattr(credentials, "max_concurrency", 1) or 1))
    except (TypeError, ValueError):
        return 1
    return min(value, DEFAULT_ORG_LIMIT)


def _voice_params(
    transport_kind: str,
    *,
    inbound: bool,
    case_count: int = 1,
    max_concurrency: int = 1,
    max_call_minutes: int = _DEFAULT_MAX_CALL_MINUTES,
    target_speaks_first: bool | None = None,
    leased_room: bool = False,
) -> dict[str, Any]:
    # Who opens the conversation. The explicit ``target_speaks_first`` toggle on
    # the agent definition wins when set (True: wait for the target's greeting;
    # False: the simulator opens). When unset (None), fall back to the target's
    # call direction, matching the native platform (ee/voice ``voice_small.py``
    # sets the simulator's first_message_mode the same way): an INBOUND target
    # RECEIVES the call, so the simulator (the caller) speaks first; an OUTBOUND
    # target PLACES the call, so the target speaks first.
    if target_speaks_first is not None:
        conversation_direction = (
            ConversationDirection.AGENT_FIRST
            if target_speaks_first
            else ConversationDirection.SIMULATOR_FIRST
        )
    else:
        conversation_direction = (
            ConversationDirection.SIMULATOR_FIRST
            if inbound
            else ConversationDirection.AGENT_FIRST
        )
    # Retell has no per-call first-message control wired in the SDK, so its target
    # cannot be made to greet first — pin Retell to simulator_first regardless of
    # the toggle (its target-opens case is unsupported; the simulator opens).
    if transport_kind == "retell_webcall":
        conversation_direction = ConversationDirection.SIMULATOR_FIRST
    # Telephone leases a single DID, so the engine keeps those cases serial
    # regardless of the requested ceiling; mirror that here for the deadline.
    effective_concurrency = _effective_voice_concurrency(
        transport_kind, max_concurrency, case_count
    )

    connect_timeout = _CONNECT_TIMEOUT_SECONDS
    readiness_timeout = _READINESS_TIMEOUT_SECONDS
    base_cleanup = _BASE_CLEANUP_SECONDS
    # A conversation runs until it ends naturally (min turns + quiet, provider
    # disconnect); ``max_seconds`` is only the hard ceiling. Use the simulator's
    # configured call duration (native default 30 min) — the old flat 120s
    # ceiling cut real calls off at ~2 minutes.
    max_seconds = _max_seconds_for(max_call_minutes)

    # The child sums ``max_seconds + connect + readiness + cleanup + 60`` into
    # its own outer run deadline (child_run_seconds mirrors this). D15: that
    # deadline is the child's budget, not capped against a parent ceiling —
    # the parent derives its timeout from the child's number instead.
    fixed_overhead = _fixed_overhead_seconds()
    # A leased pool room hosts one case at a time and pays the drain's
    # connect_timeout on top of the usual per-case overhead.
    leased_overhead = _leased_overhead_seconds()

    cleanup_timeout = base_cleanup
    # Cases run in parallel up to ``effective_concurrency``, so the run's
    # wall-clock is ``ceil(N/C)`` case budgets; contribute those extra budgets
    # through cleanup_timeout. A leased room serialises every case (telephony
    # forces effective_concurrency to 1) and pays the drain's connect_timeout
    # per case, so its real cost is the deadline identity below rather than
    # the batch heuristic used for non-leased runs.
    if case_count > 1 and leased_room:
        cleanup_timeout = (
            (case_count - 1) * max_seconds
            + case_count * leased_overhead
            - fixed_overhead
            + base_cleanup
        )
    elif case_count > 1:
        per_case_budget = max_seconds + fixed_overhead + base_cleanup
        batches = -(-case_count // effective_concurrency)  # ceil division
        cleanup_timeout = base_cleanup + (batches - 1) * per_case_budget
    elif leased_room:
        # A single leased case never reaches the accumulation above but still
        # pays the drain (K1 runs it on every leased-room run, not only
        # multi-case ones), so it needs its own standalone allowance.
        cleanup_timeout = base_cleanup + connect_timeout

    return {
        "record_audio": True,
        "recording_root": "recordings",
        "max_seconds": max_seconds,
        # Below this many messages a call is treated as insufficient/failed, and
        # the simulator won't end the call earlier. Kept low so short but valid
        # conversations aren't marked failed.
        "min_turn_messages": 4,
        "conversation_direction": conversation_direction.value,
        "connect_timeout": connect_timeout,
        "readiness_timeout": readiness_timeout,
        "cleanup_timeout": cleanup_timeout,
        "max_concurrency": effective_concurrency,
    }


def child_run_seconds(params: dict[str, Any]) -> int:
    """The child's own run deadline (D15) — line-for-line the same sum the
    kit computes from these same voice params (agent-learning-kit
    src/fi/simulate/hosted/child_entrypoint.py:140), so the parent's timeout
    can derive from it instead of imposing a second, competing cap."""
    # Round up, not truncate: a fractional second must never make the
    # parent's derived deadline shorter than what the child actually needs.
    return math.ceil(
        max(
            300.0,
            float(params.get("max_seconds", 45.0))
            + float(params.get("connect_timeout", 15.0))
            + float(params.get("readiness_timeout", 30.0))
            + float(params.get("cleanup_timeout", 30.0))
            + 60.0,
        )
    )


def _credential_or_env(env_var: str, credentials, field: str) -> dict[str, Any]:
    if credentials is not None and getattr(credentials, "id", None) is not None:
        return _provider_credential_ref(env_var, credentials, field)
    return _env_passthrough_ref(env_var)


def _voice_setting(name: str) -> str | None:
    return getattr(settings, name, None) or os.getenv(name)


_SIP_TRANSPORTS = frozenset({"sip_inbound", "sip_outbound"})
_DEFAULT_TELEPHONY_PROVIDER = "twilio"
_TELEPHONY_PROVIDERS = frozenset({_DEFAULT_TELEPHONY_PROVIDER, "telnyx"})


def _telephony_provider() -> str:
    """PSTN carrier for hosted phone runs (``TELEPHONY_PROVIDER``).

    Unset or blank keeps ``twilio``, so existing runs are unchanged. Any value
    outside the supported set fails the build rather than guessing a carrier.
    """
    configured = _voice_setting("TELEPHONY_PROVIDER")
    value = (
        configured.strip().lower()
        if isinstance(configured, str) and configured.strip()
        else _DEFAULT_TELEPHONY_PROVIDER
    )
    if value not in _TELEPHONY_PROVIDERS:
        raise HostedRunnerBuildError(f"unsupported telephony provider: {value}")
    return value


def _carrier_setting_name(name: str, carrier: str) -> str:
    """Setting name for ``carrier``: Twilio keeps the shared ``<NAME>``, any
    other carrier uses ``<NAME>_<CARRIER>``."""
    if carrier == _DEFAULT_TELEPHONY_PROVIDER:
        return name
    return f"{name}_{carrier.upper()}"


def _carrier_setting(name: str, carrier: str) -> str | None:
    """Carrier-scoped voice setting with no fallback to the shared Twilio value,
    so a half-configured Telnyx run fails the build instead of dialing out over
    the Twilio trunk or caller id."""
    return _voice_setting(_carrier_setting_name(name, carrier))
