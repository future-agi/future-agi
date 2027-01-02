"""Single-field updates to editable environment and agent settings."""

from __future__ import annotations

import copy
from typing import Any

from django.db import transaction
from django.utils import timezone

from simulate.constants.harness_environment import environment_name_error
from simulate.constants.run_plan import RunPlanEditableField
from simulate.models import AgentVersion, HarnessAgentVersionRuntime, HostedHarnessJob
from simulate.selectors.harness_run_plan import latest_environment_blocker_candidate

_PATCH_CANDIDATE_STATUSES = frozenset(
    {
        HarnessAgentVersionRuntime.PreflightStatus.PENDING.value,
        HarnessAgentVersionRuntime.PreflightStatus.FAILED.value,
        HarnessAgentVersionRuntime.PreflightStatus.PASSED.value,
    }
)


def _merge_agent_config(
    container: Any, updates: dict[str, str], *, nested_key: str | None
) -> dict[str, Any]:
    copied = copy.deepcopy(container) if isinstance(container, dict) else {}
    if nested_key is not None:
        raw_target = copied.get(nested_key)
        target = dict(raw_target) if isinstance(raw_target, dict) else {}
        raw_config = target.get("config")
        config = dict(raw_config) if isinstance(raw_config, dict) else {}
        config.update(updates)
        target["config"] = config
        copied[nested_key] = target
        return copied
    raw_config = copied.get("config")
    config = dict(raw_config) if isinstance(raw_config, dict) else {}
    config.update(updates)
    copied["config"] = config
    return copied


def _create_config_agent_version(
    environment: HostedHarnessJob,
    default_version: AgentVersion,
    config_updates: dict[str, str],
    *,
    user: Any,
) -> AgentVersion:
    from simulate.services.harness_agent_versions import (
        _outstanding_request,
        create_agent_version,
    )
    from simulate.services.harness_versioning.assembly import legacy_runtime
    from simulate.services.harness_versioning.backfill import effective_runtime

    environment_id = str(environment.id)
    candidate = latest_environment_blocker_candidate(
        environment,
        default_version,
        statuses=_PATCH_CANDIDATE_STATUSES,
    )
    outstanding = _outstanding_request(environment, default_version)
    outstanding_runtime: HarnessAgentVersionRuntime | None = None
    if outstanding is not None:
        if candidate is not None and candidate.agent_version_id == outstanding.id:
            outstanding_runtime = candidate
        else:
            outstanding_runtime = (
                HarnessAgentVersionRuntime.no_workspace_objects.select_related(
                    "agent_version"
                )
                .filter(agent_version_id=outstanding.id)
                .defer("credential_blob")
                .first()
            )

    def _request_key(runtime_row: HarnessAgentVersionRuntime) -> tuple[str, int, Any]:
        return (
            str(
                ((runtime_row.agent_payload or {}).get("requested_at") or {}).get(
                    environment_id
                )
                or ""
            ),
            runtime_row.agent_version.version_number or 0,
            runtime_row.created_at,
        )

    chosen_runtime: HarnessAgentVersionRuntime | None = None
    if candidate is not None and outstanding_runtime is not None:
        chosen_runtime = (
            outstanding_runtime
            if _request_key(outstanding_runtime) > _request_key(candidate)
            else candidate
        )
    elif candidate is not None:
        chosen_runtime = candidate
    elif outstanding_runtime is not None:
        chosen_runtime = outstanding_runtime

    if chosen_runtime is not None:
        parent = chosen_runtime.agent_version
        parent_runtime: HarnessAgentVersionRuntime | None = chosen_runtime
    else:
        parent = default_version
        parent_runtime = (
            HarnessAgentVersionRuntime.no_workspace_objects.filter(
                agent_version_id=parent.id
            )
            .defer("credential_blob")
            .first()
        )
    facts = effective_runtime(
        environment,
        parent_runtime,
        version=parent if environment.agent_version_id == parent.id else None,
    )
    raw_base = (
        facts.agent_payload
        if facts is not None and isinstance(facts.agent_payload, dict)
        else (environment.payload or {}).get("agent")
    )
    updated_agent_payload = _merge_agent_config(
        raw_base, config_updates, nested_key=None
    )
    source: dict[str, Any] | None = None
    if parent_runtime is None or legacy_runtime(parent_runtime):
        raw_source = (environment.payload or {}).get("source")
        if isinstance(raw_source, dict) and raw_source:
            source = copy.deepcopy(raw_source)

    return create_agent_version(
        parent.agent_definition,
        parent=parent,
        env=environment,
        agent_payload=updated_agent_payload,
        source=source,
        trigger=HarnessAgentVersionRuntime.Trigger.AGENT_PAYLOAD,
        user=user,
        activate=True,
    )


def _merge_allowed_egress_domains(payload: Any, domains: list[str]) -> dict[str, Any]:
    copied = copy.deepcopy(payload) if isinstance(payload, dict) else {}
    raw_security = copied.get("security")
    security = dict(raw_security) if isinstance(raw_security, dict) else {}
    security.setdefault("untrusted_source", True)
    security.setdefault("read_only_source", True)
    security.setdefault("allow_privileged", False)
    security.setdefault("allow_host_runtime_control", False)
    security["allowed_egress_domains"] = list(domains)
    copied["security"] = security
    return copied


def patch_environment_settings(
    environment: HostedHarnessJob,
    *,
    name: str | None = None,
    start_command: str | None = None,
    session_id: str | None = None,
    allowed_egress_domains: list[str] | None = None,
    user: Any = None,
) -> HostedHarnessJob:
    """Update only the requested editable field(s), leaving every other setting untouched.

    Serializes reads, parent selection, config merging, and candidate creation per
    environment under a transaction-scoped advisory lock. For versioned environments,
    ``start_command`` and ``session_id`` create a new ``AgentVersion`` through
    ``create_agent_version`` (building on the latest applicable pending or failed
    blocker-fix candidate) with preflight queued and activation scoped exclusively to
    ``environment``.
    """
    from simulate.services.harness_agent_versions import advisory_xact_lock
    from simulate.services.harness_versioning.versions import versioning_enabled
    from simulate.services.hosted_harness_gateway import (
        _normalize_egress_domains,
        _validate_egress_domains,
    )

    cleaned_name = name.strip() if name is not None else None
    config_updates: dict[str, str] = {}
    if start_command is not None:
        cleaned_start_command = start_command.strip()
        if not cleaned_start_command:
            raise ValueError("start_command must not be blank")
        config_updates[RunPlanEditableField.START_COMMAND.value] = cleaned_start_command
    if session_id is not None:
        cleaned_session_id = session_id.strip()
        if not cleaned_session_id:
            raise ValueError("session_id must not be blank")
        config_updates[RunPlanEditableField.SESSION_ID.value] = cleaned_session_id

    cleaned_egress_domains: list[str] | None = None
    if allowed_egress_domains is not None:
        _validate_egress_domains(allowed_egress_domains)
        cleaned_egress_domains = sorted(
            _normalize_egress_domains(allowed_egress_domains)
        )

    if cleaned_name is None and not config_updates and cleaned_egress_domains is None:
        raise ValueError("Provide at least one editable setting to update")
    if cleaned_name is not None and not cleaned_name:
        raise ValueError("name must not be blank")
    if cleaned_name is not None:
        name_error = environment_name_error(cleaned_name)
        if name_error is not None:
            raise ValueError(name_error)

    with transaction.atomic():
        advisory_xact_lock(f"harness-env-settings:{environment.id}")
        fresh: HostedHarnessJob = HostedHarnessJob.no_workspace_objects.get(
            id=environment.id
        )
        if config_updates:
            default_version: AgentVersion | None = None
            if versioning_enabled() and fresh.agent_version_id is not None:
                default_version = (
                    AgentVersion.no_workspace_objects.select_related("agent_definition")
                    .filter(
                        id=fresh.agent_version_id,
                        organization_id=fresh.organization_id,
                    )
                    .first()
                )
            if default_version is not None:
                _create_config_agent_version(
                    fresh,
                    default_version,
                    config_updates,
                    user=user,
                )
            else:
                unversioned: HostedHarnessJob = (
                    HostedHarnessJob.no_workspace_objects.select_for_update().get(
                        id=fresh.id
                    )
                )
                unversioned.payload = _merge_agent_config(
                    unversioned.payload, config_updates, nested_key="agent"
                )
                unversioned.content_updated_at = timezone.now()
                unversioned.save(
                    update_fields=["payload", "content_updated_at", "updated_at"]
                )

        if cleaned_egress_domains is not None:
            from simulate.services.browser_sites import browser_sites_at_pin
            from simulate.services.hosted_harness_gateway import (
                _known_simulator_egress_inputs,
                _resolved_egress_domains,
                _validate_resolved_egress_domains,
            )
            from simulate.services.hosted_sandbox import sandbox_egress_domain_limit
            from simulate.services.public_benchmarks import assert_benchmark_mutable

            locked_egress: HostedHarnessJob = (
                HostedHarnessJob.no_workspace_objects.select_for_update().get(
                    id=fresh.id
                )
            )
            assert_benchmark_mutable(locked_egress)
            merged_payload = _merge_allowed_egress_domains(
                locked_egress.payload, cleaned_egress_domains
            )
            effective_sites = browser_sites_at_pin(merged_payload)
            agent_block = merged_payload.get("agent") or {}
            secret_refs = (
                agent_block.get("secret_refs")
                if isinstance(agent_block, dict)
                else None
            ) or {}
            target_inputs = {str(alias): "" for alias in secret_refs}
            resolved_domains = _resolved_egress_domains(
                merged_payload,
                target_inputs,
                _known_simulator_egress_inputs(),
                None,
                browser_sites=effective_sites,
            )
            _validate_resolved_egress_domains(
                resolved_domains, max_domains=sandbox_egress_domain_limit()
            )
            locked_egress.payload = merged_payload
            locked_egress.content_updated_at = timezone.now()
            locked_egress.save(
                update_fields=["payload", "content_updated_at", "updated_at"]
            )

        if cleaned_name is not None:
            locked_name: HostedHarnessJob = (
                HostedHarnessJob.no_workspace_objects.select_for_update().get(
                    id=fresh.id
                )
            )
            locked_name.name = cleaned_name
            locked_name.content_updated_at = timezone.now()
            locked_name.save(update_fields=["name", "content_updated_at", "updated_at"])

        refreshed: HostedHarnessJob = HostedHarnessJob.no_workspace_objects.get(
            id=environment.id
        )
        return refreshed


__all__ = ["patch_environment_settings"]
