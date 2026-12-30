"""
Guardrail Sync Service — merges guardrail policies into the org config
and pushes the result to the gateway.
"""

import copy
import hashlib
import uuid
from dataclasses import dataclass
from typing import Any

import structlog
from django.db import DatabaseError, transaction

from agentcc.guardrail_collision_merge import (
    drop_replaced_aliases,
    enforce_policy_check_names,
    global_policy_checks_to_merge,
    merge_policy_checks_within_policy,
)
from agentcc.guardrail_config_validation import canonical_check_name
from agentcc.guardrail_settings import same_destination
from agentcc.models import AgentccOrgConfig
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.services.org_config_history import record_guardrail_change
from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL, SENSITIVE_KEYS

logger = structlog.get_logger(__name__)

UI_GUARDRAILS_POLICY_NAME = "__ui_guardrails__"
_POLICY_METADATA_KEYS = ("_policy", "_policy_name", "_mode", "_scope")

# Pipeline settings saved from the Settings tab, in every spelling push and
# the serializer read. Only these survive a sync; everything else in the
# section is rebuilt from the policies as before, so inline key policies and
# other keys are not carried past the validation they were saved under.
_PIPELINE_SETTING_KEYS = (
    "fail_open",
    "failOpen",
    "pipeline_mode",
    "pipelineMode",
    "timeout_ms",
)

_MAX_ACTIVE_VERSION_RELOCKS = 3


class ActiveVersionConflictError(Exception):
    """The active version kept changing during lock acquisition."""


def org_config_versions(org):
    return AgentccOrgConfig.no_workspace_objects.using(
        transaction.get_connection().alias
    ).filter(organization=org, deleted=False)


def lock_org_config_writer(org) -> None:
    """Serialize org-config writes per organization within a transaction."""
    conn = transaction.get_connection()
    if conn.vendor != "postgresql":
        return
    org_id = getattr(org, "pk", None)
    if org_id is None:
        org_id = getattr(org, "id", org)
    lock_id = int.from_bytes(
        hashlib.sha256(f"agentcc-org-config:{org_id}".encode()).digest()[:8],
        "big",
        signed=True,
    )
    with conn.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [lock_id])


def lock_active_org_config(org):
    """Lock the organization's active config in the caller's transaction."""
    lock_org_config_writer(org)
    candidates = org_config_versions(org).filter(is_active=True)
    # At READ COMMITTED a lock wait can skip the now-inactive row
    # without seeing its replacement until the next statement.
    for _ in range(1 + _MAX_ACTIVE_VERSION_RELOCKS):
        active = candidates.select_for_update().first()
        if active is not None or not candidates.exists():
            return active
    raise ActiveVersionConflictError("The active config version changed. Please retry.")


def push_active_org_config(org, deliver) -> tuple[bool, int | None]:
    """After commit, push under lock and return the outcome and attempted version."""
    try:
        with transaction.atomic():
            config = lock_active_org_config(org)
            if config is None:
                return False, None
            return deliver(str(org.id), config), config.version
    except DatabaseError as exc:
        logger.warning(
            "org_config_push_failed",
            org_id=str(org.id),
            error=type(exc).__name__,
        )
        return False, None


@dataclass(frozen=True)
class PreservedPolicyOwner:
    """Trusted owning policy and internal metadata copied from an active config."""

    policy: AgentccGuardrailPolicy
    metadata: dict[str, Any]
    source_name: str
    source_config: dict[str, Any] | None = None


def _iter_guardrail_checks(guardrails: object) -> list[tuple[str, dict[str, Any]]]:
    """Return ``(name, entry)`` pairs from the active checks section in push order."""
    if not isinstance(guardrails, dict):
        return []
    raw_checks = guardrails.get("checks")
    if isinstance(raw_checks, dict) and raw_checks:
        return [
            (name, entry)
            for name, entry in raw_checks.items()
            if isinstance(name, str) and name and isinstance(entry, dict)
        ]
    if isinstance(raw_checks, list) and raw_checks:
        return [
            (entry["name"], entry)
            for entry in raw_checks
            if isinstance(entry, dict)
            and isinstance(entry.get("name"), str)
            and entry["name"]
        ]
    raw_rules = guardrails.get("rules")
    if isinstance(raw_rules, list):
        return [
            (entry["name"], entry)
            for entry in raw_rules
            if isinstance(entry, dict)
            and isinstance(entry.get("name"), str)
            and entry["name"]
        ]
    return []


def has_plaintext_guardrail_secret(check: object) -> bool:
    """Return True when ``check`` carries a real (non-sentinel) secret value."""
    if not isinstance(check, dict):
        return False
    cfg = check.get("config")
    if not isinstance(cfg, dict):
        return False
    return any(
        key in SENSITIVE_KEYS and bool(value) and value != ENCRYPTED_SENTINEL
        for key, value in cfg.items()
    )


def has_encrypted_guardrail_sentinel(check: object) -> bool:
    """Return True when ``check`` carries an ``__encrypted__`` secret sentinel."""
    if not isinstance(check, dict):
        return False
    cfg = check.get("config")
    if not isinstance(cfg, dict):
        return False
    return any(
        key in SENSITIVE_KEYS and value == ENCRYPTED_SENTINEL
        for key, value in cfg.items()
    )


def strip_internal_check_keys(entry: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow copy of ``entry`` without server-owned ``_`` metadata keys."""
    return {key: value for key, value in entry.items() if not key.startswith("_")}


def strip_guardrails_internal_keys(guardrails_patch: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of a guardrail patch with client ``_`` keys stripped from items."""
    cleaned = dict(guardrails_patch)
    raw_checks = cleaned.get("checks")
    if isinstance(raw_checks, dict):
        cleaned["checks"] = {
            name: strip_internal_check_keys(entry) if isinstance(entry, dict) else entry
            for name, entry in raw_checks.items()
        }
    elif isinstance(raw_checks, list):
        cleaned["checks"] = [
            strip_internal_check_keys(item) if isinstance(item, dict) else item
            for item in raw_checks
        ]
    raw_rules = cleaned.get("rules")
    if isinstance(raw_rules, list):
        cleaned["rules"] = [
            strip_internal_check_keys(item) if isinstance(item, dict) else item
            for item in raw_rules
        ]
    return cleaned


def _policy_metadata(entry: dict[str, Any]) -> dict[str, Any]:
    return {key: entry[key] for key in _POLICY_METADATA_KEYS if key in entry}


def _policy_check_entry(name: str, entry: dict[str, Any]) -> dict[str, Any]:
    """Normalize an org-config check entry into policy ``checks`` list format."""
    normalized = strip_internal_check_keys(copy.deepcopy(entry))
    normalized["name"] = name
    if "confidence_threshold" in normalized and "threshold" not in normalized:
        normalized["threshold"] = normalized["confidence_threshold"]
    return normalized


def _parse_uuid(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return None


def preserved_policy_owners(
    org: Any,
    previous_guardrails: object,
    *,
    exclude_policy_id: str | None = None,
    include_ui_policy: bool = False,
) -> dict[str, PreservedPolicyOwner]:
    """Map canonical check names in ``previous_guardrails`` to trusted org policies.

    Only non-deleted policies belonging to ``org`` are returned, so client
    payloads cannot attach arbitrary or cross-organization ``_policy`` links.
    """
    candidates: list[tuple[str, str, dict[str, Any]]] = []
    candidate_ids: set[str] = set()
    for name, entry in _iter_guardrail_checks(previous_guardrails):
        pid = _parse_uuid(entry.get("_policy"))
        if pid is None or pid == exclude_policy_id:
            continue
        candidates.append((name, pid, entry))
        candidate_ids.add(pid)
    if not candidate_ids:
        return {}

    qs = AgentccGuardrailPolicy.no_workspace_objects.filter(
        id__in=candidate_ids,
        organization=org,
        deleted=False,
    )
    if not include_ui_policy:
        qs = qs.exclude(name=UI_GUARDRAILS_POLICY_NAME)
    policies_by_id = {
        str(policy.id): policy
        for policy in qs.only("id", "name", "encrypted_check_configs")
    }

    owners: dict[str, PreservedPolicyOwner] = {}
    for name, pid, entry in candidates:
        policy = policies_by_id.get(pid)
        if policy is None:
            continue
        raw_cfg = entry.get("config")
        owners[canonical_check_name(name)] = PreservedPolicyOwner(
            policy=policy,
            metadata=_policy_metadata(entry),
            source_name=name,
            source_config=copy.deepcopy(raw_cfg) if isinstance(raw_cfg, dict) else None,
        )
    return owners


def lookup_preserved_owner(
    owners: dict[str, PreservedPolicyOwner], name: str
) -> PreservedPolicyOwner | None:
    """Return the trusted policy owner for ``name`` (matching canonical aliases)."""
    return owners.get(canonical_check_name(name))


def _owner_secrets_for_check(
    owner: PreservedPolicyOwner, check_name: str
) -> dict[str, Any]:
    from agentcc.serializers.guardrail_policy import _decrypt_secrets

    if not owner.policy.encrypted_check_configs:
        return {}
    decrypted = _decrypt_secrets(owner.policy.encrypted_check_configs)
    if check_name in decrypted and isinstance(decrypted[check_name], dict):
        return dict(decrypted[check_name])
    source_secrets = decrypted.get(owner.source_name)
    if isinstance(source_secrets, dict):
        return dict(source_secrets)
    return {}


SecretRotation = tuple[str, dict[str, Any], PreservedPolicyOwner]


def seed_preserved_secrets_for_rotation(
    policy: AgentccGuardrailPolicy,
    rotations: list[SecretRotation],
) -> None:
    """Carry untouched ``__encrypted__`` sibling keys into ``policy`` on rotation."""
    if not rotations:
        return
    from agentcc.serializers.guardrail_policy import _decrypt_secrets, _encrypt_secrets

    secrets: dict[str, Any] = (
        _decrypt_secrets(policy.encrypted_check_configs)
        if policy.encrypted_check_configs
        else {}
    )
    policy_checks: list[Any] = (
        list(policy.checks) if isinstance(policy.checks, list) else []
    )
    existing_check_names = {
        check.get("name")
        for check in policy_checks
        if isinstance(check, dict) and isinstance(check.get("name"), str)
    }
    changed = False
    checks_seeded = False
    for check_name, check_data, owner in rotations:
        cfg = check_data.get("config")
        if not isinstance(cfg, dict):
            continue
        if not same_destination(cfg, owner.source_config):
            continue
        sentinel_keys = [
            key
            for key, value in cfg.items()
            if key in SENSITIVE_KEYS and value == ENCRYPTED_SENTINEL
        ]
        if not sentinel_keys:
            continue
        owner_secrets = _owner_secrets_for_check(owner, check_name)
        for key in sentinel_keys:
            if key in owner_secrets:
                secrets.setdefault(check_name, {})[key] = owner_secrets[key]
                changed = True
                if check_name not in existing_check_names:
                    policy_checks.append(
                        {
                            "name": check_name,
                            "config": copy.deepcopy(owner.source_config or {}),
                        }
                    )
                    existing_check_names.add(check_name)
                    checks_seeded = True
    if changed:
        policy.encrypted_check_configs = _encrypt_secrets(secrets)
    if checks_seeded:
        policy.checks = policy_checks


def _merge_check_secrets_into_ui_policy(
    ui_policy: AgentccGuardrailPolicy,
    check_name: str,
    check_entry: dict[str, Any],
    *,
    submitted_keys: set[str],
    fallback_owner: PreservedPolicyOwner | None = None,
) -> bool:
    """Encrypt ``submitted_keys`` into ``ui_policy`` and replace them with sentinel.

    Returns True when at least one plaintext secret was encrypted.
    """
    cfg = check_entry.get("config")
    if not isinstance(cfg, dict):
        return False
    to_encrypt = {
        key: cfg[key]
        for key in submitted_keys
        if key in SENSITIVE_KEYS and cfg.get(key) and cfg[key] != ENCRYPTED_SENTINEL
    }
    sentinel_keys = {
        key
        for key, value in cfg.items()
        if key in SENSITIVE_KEYS and value == ENCRYPTED_SENTINEL
    }
    if not to_encrypt and not ui_policy.encrypted_check_configs:
        return False

    from agentcc.serializers.guardrail_policy import _decrypt_secrets, _encrypt_secrets

    all_secrets: dict[str, dict[str, Any]] = (
        _decrypt_secrets(ui_policy.encrypted_check_configs)
        if ui_policy.encrypted_check_configs
        else {}
    )
    existing_for_check = dict(all_secrets.get(check_name, {}))
    fallback_secrets = (
        _owner_secrets_for_check(fallback_owner, check_name)
        if fallback_owner is not None and sentinel_keys
        else {}
    )
    updated_for_check: dict[str, Any] = {}
    for key in sentinel_keys:
        if key in existing_for_check:
            updated_for_check[key] = existing_for_check[key]
        elif key in fallback_secrets:
            updated_for_check[key] = fallback_secrets[key]
    for key, value in to_encrypt.items():
        updated_for_check[key] = value
        cfg[key] = ENCRYPTED_SENTINEL

    if updated_for_check:
        all_secrets[check_name] = updated_for_check
    else:
        all_secrets.pop(check_name, None)
    ui_policy.encrypted_check_configs = (
        _encrypt_secrets(all_secrets) if all_secrets else None
    )
    return bool(to_encrypt)


def _upsert_ui_policy_check(
    checks: list[dict[str, Any]], check_entry: dict[str, Any]
) -> list[dict[str, Any]]:
    canonical = canonical_check_name(check_entry["name"])
    updated = list(checks)
    for idx, existing in enumerate(updated):
        if (
            isinstance(existing, dict)
            and isinstance(existing.get("name"), str)
            and canonical_check_name(existing["name"]) == canonical
        ):
            updated[idx] = check_entry
            return updated
    updated.append(check_entry)
    return updated


def preserve_checks_list_policy_refs(
    org: Any,
    raw_checks: list[Any],
    previous_guardrails: object,
    *,
    ui_policy: AgentccGuardrailPolicy | None = None,
) -> list[Any]:
    """Preserve trusted ``_policy`` refs on a list-shaped ``guardrails.checks`` save."""
    owners = preserved_policy_owners(org, previous_guardrails, include_ui_policy=True)
    result: list[Any] = []
    ui_changed = False
    ui_checks: list[dict[str, Any]] = (
        copy.deepcopy(ui_policy.checks)
        if ui_policy is not None and isinstance(ui_policy.checks, list)
        else []
    )
    for item in raw_checks:
        if not isinstance(item, dict):
            result.append(item)
            continue
        clean = strip_internal_check_keys(copy.deepcopy(item))
        name = clean.get("name")
        if not isinstance(name, str) or not name:
            result.append(clean)
            continue
        owner = lookup_preserved_owner(owners, name)
        if has_plaintext_guardrail_secret(clean) and ui_policy is not None:
            cfg = clean.get("config")
            submitted = (
                {
                    key
                    for key, value in cfg.items()
                    if key in SENSITIVE_KEYS and value and value != ENCRYPTED_SENTINEL
                }
                if isinstance(cfg, dict)
                else set()
            )
            fallback = (
                owner
                if owner is not None and str(owner.policy.id) != str(ui_policy.id)
                else None
            )
            _merge_check_secrets_into_ui_policy(
                ui_policy,
                name,
                clean,
                submitted_keys=submitted,
                fallback_owner=fallback,
            )
            ui_checks = _upsert_ui_policy_check(
                ui_checks, _policy_check_entry(name, clean)
            )
            ui_changed = True
            result.append({**clean, "_policy": str(ui_policy.id)})
        elif owner is not None:
            result.append({**clean, **owner.metadata})
        else:
            result.append(clean)

    if ui_changed and ui_policy is not None:
        ui_policy.checks = ui_checks
        ui_policy.save(
            update_fields=["checks", "encrypted_check_configs", "updated_at"]
        )
    return result


def encrypt_rule_secrets_into_ui_policy(
    raw_rules: list[Any], ui_policy: AgentccGuardrailPolicy
) -> list[Any]:
    """Encrypt plaintext rule credentials into ``ui_policy`` and link each rule.

    For an org-config save whose ``guardrails.checks`` is a list and whose
    ``rules`` carry plaintext credentials. A rule with a plaintext credential
    is mirrored into ``ui_policy`` with the credential encrypted, keeps the
    sentinel in its place and gets ``_policy``. Every other rule is returned
    as sent.
    """
    result: list[Any] = []
    ui_checks: list[dict[str, Any]] = (
        copy.deepcopy(ui_policy.checks) if isinstance(ui_policy.checks, list) else []
    )
    changed = False
    for rule in raw_rules:
        name = rule.get("name") if isinstance(rule, dict) else None
        if not (
            isinstance(name, str) and name and has_plaintext_guardrail_secret(rule)
        ):
            result.append(rule)
            continue
        clean = strip_internal_check_keys(copy.deepcopy(rule))
        cfg = clean["config"]
        submitted = {
            key
            for key, value in cfg.items()
            if key in SENSITIVE_KEYS and value and value != ENCRYPTED_SENTINEL
        }
        _merge_check_secrets_into_ui_policy(
            ui_policy, name, clean, submitted_keys=submitted
        )
        ui_checks = _upsert_ui_policy_check(ui_checks, _policy_check_entry(name, clean))
        changed = True
        result.append({**clean, "_policy": str(ui_policy.id)})

    if changed:
        ui_policy.checks = ui_checks
        ui_policy.save(
            update_fields=["checks", "encrypted_check_configs", "updated_at"]
        )
    return result


def submitted_guardrail_secret_keys(guardrails_patch: object) -> dict[str, set[str]]:
    """Collect sensitive config keys submitted as plaintext in a guardrail patch."""
    if not isinstance(guardrails_patch, dict):
        return {}
    result: dict[str, set[str]] = {}
    sources: list[tuple[str, dict[str, Any]]] = []
    raw_checks = guardrails_patch.get("checks")
    if isinstance(raw_checks, dict):
        sources.extend(
            (name, entry)
            for name, entry in raw_checks.items()
            if isinstance(name, str) and name and isinstance(entry, dict)
        )
    elif isinstance(raw_checks, list):
        sources.extend(
            (entry["name"], entry)
            for entry in raw_checks
            if isinstance(entry, dict)
            and isinstance(entry.get("name"), str)
            and entry["name"]
        )
    raw_rules = guardrails_patch.get("rules")
    if isinstance(raw_rules, list):
        sources.extend(
            (entry["name"], entry)
            for entry in raw_rules
            if isinstance(entry, dict)
            and isinstance(entry.get("name"), str)
            and entry["name"]
        )
    for name, entry in sources:
        cfg = entry.get("config")
        if not isinstance(cfg, dict):
            continue
        keys = {
            key
            for key, value in cfg.items()
            if key in SENSITIVE_KEYS and value and value != ENCRYPTED_SENTINEL
        }
        if keys:
            result.setdefault(canonical_check_name(name), set()).update(keys)
    return result


def _find_live_guardrail_entry(
    guardrails: object,
    name: str,
    *,
    target_field: str | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """Locate the live dict for ``name`` inside ``guardrails`` (checks or rules)."""
    if not isinstance(guardrails, dict):
        return None
    canonical = canonical_check_name(name)
    fields: list[str] = ["checks", "rules"]
    if target_field == "rules":
        fields = ["rules", "checks"]
    for field in fields:
        section = guardrails.get(field)
        if isinstance(section, dict):
            if name in section and isinstance(section[name], dict):
                return name, section[name]
            for key, entry in section.items():
                if (
                    isinstance(key, str)
                    and isinstance(entry, dict)
                    and canonical_check_name(key) == canonical
                ):
                    return key, entry
        elif isinstance(section, list):
            for entry in reversed(section):
                if (
                    isinstance(entry, dict)
                    and isinstance(entry.get("name"), str)
                    and canonical_check_name(entry["name"]) == canonical
                ):
                    return entry["name"], entry
    return None


def policy_owner_for_check(
    org: Any,
    guardrails: object,
    check_name: str,
    *,
    target_field: str | None = None,
) -> tuple[str, str] | None:
    """Return ``(policy_id, policy_name)`` if owned by a live named policy.

    Returns ``None`` when the check has no owning policy, belongs only to the
    internal ``__ui_guardrails__`` quick-editor mirror policy, or points at a
    missing or deleted policy row.
    """
    found = _find_live_guardrail_entry(
        guardrails, check_name, target_field=target_field
    )
    if found is None:
        return None
    _, entry = found
    pid = _parse_uuid(entry.get("_policy"))
    if pid is None:
        return None
    raw_name = entry.get("_policy_name")
    if raw_name == UI_GUARDRAILS_POLICY_NAME:
        return None
    policy = (
        AgentccGuardrailPolicy.no_workspace_objects.filter(
            id=pid,
            organization=org,
            deleted=False,
        )
        .exclude(name=UI_GUARDRAILS_POLICY_NAME)
        .only("id", "name")
        .first()
    )
    if policy is None:
        return None
    resolved_name = (
        raw_name.strip()
        if isinstance(raw_name, str) and raw_name.strip()
        else str(policy.name or "").strip()
    )
    return str(policy.id), resolved_name


def lock_ui_guardrails_policy(
    org: Any, *, create: bool = False
) -> tuple[AgentccGuardrailPolicy | None, bool]:
    """Lock ``__ui_guardrails__``, optionally creating it ahead of active_config."""
    qs = AgentccGuardrailPolicy.no_workspace_objects.select_for_update()
    if create:
        return qs.get_or_create(
            organization=org,
            name=UI_GUARDRAILS_POLICY_NAME,
            deleted=False,
            defaults={
                "checks": [],
                "scope": AgentccGuardrailPolicy.SCOPE_GLOBAL,
                "is_active": True,
            },
        )
    return (
        qs.filter(
            organization=org,
            name=UI_GUARDRAILS_POLICY_NAME,
            deleted=False,
        ).first(),
        False,
    )


_QuickEditorUpsert = tuple[str, dict[str, Any], set[str], PreservedPolicyOwner | None]


def mirror_quick_editor_checks(
    org: Any,
    previous_guardrails: object,
    new_guardrails: object,
    *,
    edited_names: set[str],
    deleted_names: set[str] | None = None,
    submitted_secrets: dict[str, set[str]] | None = None,
    target_field: str | None = None,
) -> None:
    """Persist gateway quick-editor checks in ``__ui_guardrails__`` so sync keeps them.

    Checks already owned by another global policy stay owned by that policy
    unless the quick-editor request submits a new plaintext credential. Checks
    that submit no plaintext credential leave their ``new_guardrails`` entry
    untouched to preserve existing shape contracts.
    """
    deleted_canonicals = {canonical_check_name(n) for n in (deleted_names or set())}
    if not edited_names and not deleted_canonicals:
        return

    submitted_map = submitted_secrets or {}
    ui_policy, _ = lock_ui_guardrails_policy(org, create=False)
    ui_policy_id = str(ui_policy.id) if ui_policy is not None else None
    external_owners = preserved_policy_owners(
        org, previous_guardrails, exclude_policy_id=ui_policy_id
    )

    to_upsert: list[_QuickEditorUpsert] = []
    seen_canonicals: set[str] = set()
    for raw_name in edited_names:
        canonical = canonical_check_name(raw_name)
        if canonical in seen_canonicals:
            continue
        seen_canonicals.add(canonical)
        found = _find_live_guardrail_entry(
            new_guardrails, raw_name, target_field=target_field
        )
        if found is None:
            continue
        entry_name, entry = found
        submitted_keys = submitted_map.get(canonical, set())
        owner = lookup_preserved_owner(external_owners, entry_name)
        prev_found = _find_live_guardrail_entry(
            previous_guardrails, entry_name, target_field=target_field
        )
        prev_entry = prev_found[1] if prev_found is not None else None
        prev_pid = prev_entry.get("_policy") if prev_entry is not None else None
        owned_by_other = owner is not None or (
            isinstance(prev_pid, str) and bool(prev_pid) and prev_pid != ui_policy_id
        )
        if owned_by_other and not submitted_keys:
            if owner is not None and not entry.get("_policy"):
                entry.update(owner.metadata)
            continue
        if (
            ui_policy_id is not None
            and prev_pid == ui_policy_id
            and not entry.get("_policy")
            and has_encrypted_guardrail_sentinel(entry)
        ):
            entry["_policy"] = ui_policy_id
        to_upsert.append((entry_name, entry, submitted_keys, owner))

    if not to_upsert and not (deleted_canonicals and ui_policy is not None):
        return

    if ui_policy is None:
        ui_policy, _ = lock_ui_guardrails_policy(org, create=True)
        ui_policy_id = str(ui_policy.id) if ui_policy is not None else None
    if ui_policy is None:
        return

    ui_checks: list[dict[str, Any]] = (
        copy.deepcopy(ui_policy.checks) if isinstance(ui_policy.checks, list) else []
    )

    if deleted_canonicals:
        removed_names = [
            check["name"]
            for check in ui_checks
            if isinstance(check, dict)
            and isinstance(check.get("name"), str)
            and canonical_check_name(check["name"]) in deleted_canonicals
        ]
        ui_checks = [
            check
            for check in ui_checks
            if not (
                isinstance(check, dict)
                and isinstance(check.get("name"), str)
                and canonical_check_name(check["name"]) in deleted_canonicals
            )
        ]
        if removed_names and ui_policy.encrypted_check_configs:
            from agentcc.serializers.guardrail_policy import (
                _decrypt_secrets,
                _encrypt_secrets,
            )

            all_secrets = _decrypt_secrets(ui_policy.encrypted_check_configs)
            for removed_name in removed_names:
                all_secrets.pop(removed_name, None)
            ui_policy.encrypted_check_configs = (
                _encrypt_secrets(all_secrets) if all_secrets else None
            )

    for entry_name, live_entry, submitted_keys, owner in to_upsert:
        encrypted = _merge_check_secrets_into_ui_policy(
            ui_policy,
            entry_name,
            live_entry,
            submitted_keys=submitted_keys,
            fallback_owner=owner,
        )
        if encrypted and ui_policy_id is not None:
            for meta_key in _POLICY_METADATA_KEYS:
                live_entry.pop(meta_key, None)
            live_entry["_policy"] = ui_policy_id
        ui_checks = _upsert_ui_policy_check(
            ui_checks, _policy_check_entry(entry_name, live_entry)
        )

    ui_policy.checks = ui_checks
    ui_policy.save(update_fields=["checks", "encrypted_check_configs", "updated_at"])


def _with_synced_checks(saved, checks):
    """Merge policy-synced ``checks`` into ``saved`` without wiping org-wide rules.

    Preserves:
    - Pipeline settings (``_PIPELINE_SETTING_KEYS``).
    - Org-wide rules stored in ``saved["rules"]`` (written by Add check /
      ``update-guardrail``) so saving a key-scoped policy or syncing policies
      never deletes org-wide rules.
    - Direct (non-policy) org-wide entries stored in a ``saved["checks"]`` dict
      (entries without ``_policy``) when no global policy checks exist.
    """
    kept = saved if isinstance(saved, dict) else {}
    settings = {key: kept[key] for key in _PIPELINE_SETTING_KEYS if key in kept}
    if settings.get("timeout_ms") == "":
        del settings["timeout_ms"]

    preserved: dict = {**settings}

    # Always preserve org-wide rules added outside guardrail policies.
    saved_rules = kept.get("rules")
    if isinstance(saved_rules, list) and saved_rules:
        preserved["rules"] = list(saved_rules)

    # When global policies produce no checks (e.g. only key-scoped policies
    # exist), keep any direct non-policy org-wide entries in a checks dict.
    if not checks and isinstance(kept.get("checks"), dict):
        direct_checks = {
            name: entry
            for name, entry in kept["checks"].items()
            if not (isinstance(entry, dict) and entry.get("_policy"))
        }
        if direct_checks:
            preserved["checks"] = direct_checks
            return preserved

    preserved["checks"] = checks
    return preserved


def sync_guardrail_policies(org, user=None, *, push=True):
    """
    Collect all active guardrail policies for the org, merge their checks
    into a single guardrail config, update the active org config version, and
    push to the gateway. The settings history names ``user`` when that changed
    the checks of the version.

    Returns:
        True on successful gateway push, False on failure or skip.
    """
    # Gather only SCOPE_GLOBAL active policies ordered by priority. Merge the
    # reserved __ui_guardrails__ row first so named global policies always take
    # precedence deterministically while distinct quick-editor checks survive.
    policies = sorted(
        AgentccGuardrailPolicy.no_workspace_objects.filter(
            organization=org,
            is_active=True,
            deleted=False,
            scope=AgentccGuardrailPolicy.SCOPE_GLOBAL,
        ).order_by("priority", "name"),
        key=lambda policy: (
            policy.name != UI_GUARDRAILS_POLICY_NAME,
            policy.priority,
            policy.name,
        ),
    )

    # Merge checks — last policy wins per check, under any of its names; within
    # a single policy that already stores duplicate or aliased entries for the
    # same check, collapse them field by field before merging across policies.
    # A monitor policy's checks only log or warn, and give way to an enforce
    # policy's check of the same name in either priority order.
    enforce_names = enforce_policy_check_names(policies)
    merged_checks: dict[str, dict[str, Any]] = {}
    for policy in policies:
        policy_checks = global_policy_checks_to_merge(
            policy, merge_policy_checks_within_policy(policy.checks), enforce_names
        )
        drop_replaced_aliases(merged_checks, policy_checks)
        for check in policy_checks:
            name = check.get("name")
            if not name:
                continue
            config = check.get("config")
            if config is not None and not isinstance(config, dict):
                from agentcc.services.config_push import OrgConfigRejected

                raise OrgConfigRejected(
                    "The gateway cannot accept this config: "
                    "policy check config must be a JSON object."
                )
            merged_entry = {
                **check,
                "_policy": str(policy.id),
                "_policy_name": policy.name,
                "_mode": policy.mode,
                "_scope": policy.scope,
            }
            if (
                "confidence_threshold" in merged_entry
                and "threshold" not in merged_entry
            ):
                merged_entry["threshold"] = merged_entry["confidence_threshold"]
            merged_checks[name] = merged_entry

    from agentcc.services.config_push import lock_org_payload

    try:
        with transaction.atomic():
            lock_org_payload(org)
            active_config = lock_active_org_config(org)

            if not active_config:
                logger.info(
                    "guardrail_sync_skipped",
                    reason="no active org config",
                    org_id=str(org.id),
                )
                return False

            synced_checks = dict(merged_checks)
            covered_canonicals = {canonical_check_name(n) for n in synced_checks}
            for name, entry in _iter_guardrail_checks(active_config.guardrails):
                if entry.get("_policy") or not has_plaintext_guardrail_secret(entry):
                    continue
                canonical = canonical_check_name(name)
                if canonical in covered_canonicals:
                    continue
                synced_checks[name] = _policy_check_entry(name, entry)
                covered_canonicals.add(canonical)

            # The gateway contract has no guardrails.enabled; an empty map means
            # "no org-wide checks" and keeps the org's payload valid.
            checks: Any = list(synced_checks.values()) if synced_checks else {}

            # Update guardrails in-place on the active config instead of
            # creating a new version. This prevents unbounded version
            # accumulation — only explicit user saves from the org config UI
            # should create new versions.
            before = copy.deepcopy(active_config.guardrails)
            active_config.guardrails = _with_synced_checks(
                active_config.guardrails, checks
            )
            active_config.save(update_fields=["guardrails", "updated_at"])
            if user is not None and active_config.guardrails != before:
                record_guardrail_change(org, user, active_config)
            if push:
                # Checked as every other org-config save is, before the commit,
                # so a config the gateway cannot take is not kept. A caller
                # passing push=False validates the config itself after further
                # changes.
                from agentcc.services.config_push import validate_org_config

                validate_org_config(active_config)
    except ActiveVersionConflictError:
        # The active version kept changing while the write waited for its
        # lock: nothing was written, so there is nothing to deliver.
        logger.info(
            "guardrail_sync_skipped",
            reason="active version changed during the write",
            org_id=str(org.id),
        )
        return False

    if not push:
        return active_config

    from agentcc.services.config_push import push_org_config

    try:
        synced, version = push_active_org_config(org, push_org_config)
    except ActiveVersionConflictError:
        logger.info(
            "guardrail_sync_skipped",
            reason="active version changed during delivery",
            org_id=str(org.id),
        )
        return False
    if synced:
        logger.info(
            "guardrail_sync_success",
            org_id=str(org.id),
            version=version,
            policy_count=len(policies),
        )
    return synced


# --- Gateway V2 additive helpers ---
def policy_guardrails(org):
    """The guardrails section a policy sync writes for ``org``, and the number
    of policies it merged: the checks of the org's active global policies,
    by priority, the last policy winning per check, as a checks list whose
    entries name their policy (``_policy``). As in the sync, a check's aliases
    count as its name, and a monitor policy's checks only log or warn and never
    replace an enforce policy's.

    The Guardrails page's switch and edit on such a section write the version
    they save with this section too (guardrail_policy_checks), so a later
    sync keeps what they changed.
    """
    # Gather only SCOPE_GLOBAL active policies ordered by priority
    policies = list(
        AgentccGuardrailPolicy.no_workspace_objects.filter(
            organization=org,
            is_active=True,
            deleted=False,
            scope=AgentccGuardrailPolicy.SCOPE_GLOBAL,
        ).order_by("priority", "name")
    )

    # Merge checks — last policy wins per check, under any of its names
    enforce_names = enforce_policy_check_names(policies)
    merged_checks: dict[str, dict[str, Any]] = {}
    for policy in policies:
        policy_checks = global_policy_checks_to_merge(
            policy, policy.checks, enforce_names
        )
        drop_replaced_aliases(merged_checks, policy_checks)
        for check in policy_checks:
            name = check.get("name")
            if name:
                merged_checks[name] = {
                    **check,
                    "_policy": str(policy.id),
                    "_policy_name": policy.name,
                    "_mode": policy.mode,
                    "_scope": policy.scope,
                }

    # With no check left in any active global policy, the section is an empty
    # checks list, which the push sends as an empty section, so the gateway
    # stops running the checks it had. Earlier releases stored
    # {"enabled": false, "checks": []} here, a push the gateway contract
    # refused (release round 6B, fix (a)).
    merged_guardrails = {"checks": list(merged_checks.values())}
    if merged_checks:
        merged_guardrails = {"enabled": True, **merged_guardrails}  # type: ignore[dict-item]
    return merged_guardrails, len(policies)
