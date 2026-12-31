import copy
import uuid
from collections.abc import Mapping
from typing import Any

import structlog
from rest_framework import serializers

from agentcc.guardrail_config_validation import (
    BUILTIN_CONFIG_NAMES,
    builtin_config_error,
    can_redact,
    colliding_check_names,
    duplicate_check_identity,
    go_pattern_error,
    guardrails_empty_pattern_error,
    guardrails_remediation_error,
    is_pairs_list_config,
    mask_policy_check_secrets,
    remediation_error,
    restore_policy_check_secrets,
)
from agentcc.guardrail_settings import (
    DESTINATION_FINGERPRINT_KEY,
    ambiguous_check_names,
    destination_fingerprint,
    destination_fingerprint_matches,
    same_destination,
)
from agentcc.models import AgentccAPIKey
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.services.api_key_scope import scope_api_keys_for_request
from agentcc.services.guardrail_mistakes import guardrail_notes, new_check_error
from agentcc.services.keyword_blocklist_rules import first_unknown_key_error
from agentcc.services.org_config_secrets import (
    OrgConfigTextRefused,
    refuse_control_characters,
)
from agentcc.services.outbound_settings import (
    ENCRYPTED_SENTINEL,
    guardrail_env_reference_error,
    guardrail_settings_error,
    is_plaintext_guardrail_secret,
)
from integrations.services.credentials import CredentialManager

logger = structlog.get_logger(__name__)

# The actions a key policy check can take. Redact needs a check that can
# rewrite the request (can_redact).
_POLICY_ACTIONS = ("block", "redact", "warn", "log")


def _nonblank_strings(value):
    return isinstance(value, list) and all(
        isinstance(item, str) and item.strip() for item in value
    )


def _blocklist_terms_error(config):
    """Why a keyword-blocklist config's words/patterns cannot run, or None.

    Mirrors the gateway: without ``patterns``, ``words`` is a nonempty array
    of nonblank strings. With ``patterns`` (Go RE2 regexes), each of
    ``patterns`` and any ``words`` is an array of nonblank strings, and
    together they hold at least one entry. The raw pattern is never echoed.
    """
    words = config.get("words")
    if "patterns" not in config:
        if not _nonblank_strings(words) or not words:
            return "words must be a non-empty array of non-blank strings"
        return None
    if "words" in config and not _nonblank_strings(words):
        return "words must be an array of non-blank strings"
    patterns = config["patterns"]
    if not _nonblank_strings(patterns):
        return "patterns must be an array of non-blank regex strings"
    for index, pattern in enumerate(patterns):
        if reason := go_pattern_error(pattern):
            return f"patterns[{index}]: {reason}"
    if not patterns and not words:
        return "words or patterns must hold at least one entry"
    return None


def _keyword_blocklist_error(config):
    """Why an active keyword-blocklist check's config cannot run, or None."""
    if not isinstance(config, dict):
        return "config must be a JSON object with words or patterns"
    if reason := first_unknown_key_error(config, path="config"):
        return reason
    if reason := _blocklist_terms_error(config):
        return reason
    if "whole_word" in config and not isinstance(config["whole_word"], bool):
        return "whole_word must be a boolean"
    if "max_matches" in config:
        maximum = config["max_matches"]
        # Gateway JSON numbers become float64 before conversion to
        # a 64-bit int. Reject values that round beyond that range.
        if (
            isinstance(maximum, bool)
            or not isinstance(maximum, (int, float))
            or not 0 < maximum < 2**63
            or maximum != int(maximum)
            or float(maximum) >= 2**63
        ):
            return "max_matches must be a positive integer below 2^63"
    return None


# Identity token supplied only by the org-config view, never request data. The
# exception also requires the original and effective row to remain global.
_ORG_CONFIG_EDITOR_CONTEXT = object()


def _is_secret_key(key):
    from agentcc.services.org_config_secrets import _is_guardrail_secret_key

    return _is_guardrail_secret_key(key)


def _extract_mapping_secrets(mapping, check_secrets):
    stack = [(mapping, "")]
    while stack:
        current, prefix = stack.pop()
        for key in list(current.keys()):
            value = current[key]
            path = f"{prefix}.{key}" if prefix else key
            if isinstance(value, dict):
                stack.append((value, path))
            elif is_plaintext_guardrail_secret(key, value):
                check_secrets[path] = value
                current[key] = ENCRYPTED_SENTINEL


def _collect_sentinel_paths(mapping):
    paths = set()
    stack = [(mapping, "")]
    while stack:
        current, prefix = stack.pop()
        for key, value in current.items():
            path = f"{prefix}.{key}" if prefix else key
            if isinstance(value, dict):
                stack.append((value, path))
            elif _is_secret_key(key) and value == ENCRYPTED_SENTINEL:
                paths.add(path)
    return paths


def _lookup_secret_path(secret_bucket, path):
    if not isinstance(secret_bucket, dict):
        return False, None
    if path in secret_bucket:
        return True, secret_bucket[path]
    current = secret_bucket
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return False, None
        current = current[part]
    return True, current


def _extract_secrets(checks):
    """
    Extract sensitive values from check configs (including nested dicts and
    name-matched credential keys).

    Returns:
        (sanitized_checks, secrets_map)
        sanitized_checks: checks with sensitive values replaced by sentinel
        secrets_map: {check_name: {dotted_key: real_value, ...}}
    """
    sanitized = copy.deepcopy(checks)
    secrets = {}
    for check in sanitized:
        if not isinstance(check, dict):
            continue
        name = check.get("name")
        if not name:
            continue
        check_secrets: dict[str, Any] = {}
        cfg = check.get("config")
        if isinstance(cfg, dict):
            _extract_mapping_secrets(cfg, check_secrets)
        for key in list(check.keys()):
            if key == "config":
                continue
            # A credential one level up (``client_id`` beside ``config``).
            if is_plaintext_guardrail_secret(key, check[key]):
                check_secrets[key] = check[key]
                check[key] = ENCRYPTED_SENTINEL
        if check_secrets:
            check_secrets[DESTINATION_FINGERPRINT_KEY] = destination_fingerprint(cfg)
            secrets[name] = check_secrets
    return sanitized, secrets


def _encrypt_secrets(secrets_map):
    """Encrypt a secrets map to bytes using CredentialManager."""
    if not secrets_map:
        return None
    return CredentialManager.encrypt(secrets_map)


def _decrypt_secrets(encrypted_blob):
    """Decrypt an encrypted blob to a secrets map."""
    if not encrypted_blob:
        return {}
    try:
        return CredentialManager.decrypt(bytes(encrypted_blob))
    except Exception:
        logger.warning("guardrail_credential_decrypt_failed")
        return {}


class AgentccGuardrailPolicySerializer(serializers.ModelSerializer):
    class Meta:
        model = AgentccGuardrailPolicy
        fields = [
            "id",
            "organization",
            "name",
            "description",
            "scope",
            "checks",
            "mode",
            "is_active",
            "priority",
            "applied_keys",
            "applied_projects",
            "runs_on_gateway",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "organization",
            # Set by the policy API on every save; a key policy saved before
            # the gateway ran them stays dormant until saved again.
            "runs_on_gateway",
            "created_at",
            "updated_at",
        ]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # Read-only: a stored remediation the gateway does not support, described
        # the same way a save refuses it, so a policy saved before stays loadable.
        data["guardrail_remediation_error"] = guardrails_remediation_error(
            {"checks": data.get("checks")}, path="checks"
        )
        # Read-only too: the rules and patterns with a mistake, and what comes of it.
        data["guardrail_notes"] = guardrail_notes(
            {"checks": data.get("checks")},
            on_a_key=data.get("scope") == AgentccGuardrailPolicy.SCOPE_KEY,
        )
        if "checks" in data:
            data["checks"] = mask_policy_check_secrets(data["checks"])
        return data

    def validate_name(self, value):
        if value.startswith("__"):
            raise serializers.ValidationError("Names starting with __ are reserved")
        return value

    def _preserved_out_of_scope_key_ids(self, org, request):
        """Stored live org key IDs on this policy that the caller cannot see.

        Guardrail policies are organization-scoped, while the API key list is
        scoped to the caller's workspace. Merging back live out-of-scope IDs on
        update prevents a save from workspace A from silently dropping guardrail
        coverage on keys in workspace B.
        """
        if self.instance is None or org is None or request is None:
            return []
        initial_data = getattr(self, "initial_data", None)
        initial_scope = (
            initial_data.get("scope") if isinstance(initial_data, Mapping) else None
        )
        effective_scope = (
            initial_scope if initial_scope is not None else self.instance.scope
        )
        if effective_scope == AgentccGuardrailPolicy.SCOPE_GLOBAL:
            return []

        stored = []
        for key_id in getattr(self.instance, "applied_keys", None) or []:
            try:
                parsed = str(uuid.UUID(key_id)) if isinstance(key_id, str) else None
            except (ValueError, AttributeError):
                parsed = None
            if parsed is not None and parsed not in stored:
                stored.append(parsed)
        if not stored:
            return []

        stored_org_keys = AgentccAPIKey.no_workspace_objects.filter(
            organization=org, deleted=False, id__in=stored
        )
        live_ids = {
            str(key_id) for key_id in stored_org_keys.values_list("id", flat=True)
        }
        if not live_ids:
            return []
        visible_ids = {
            str(key_id)
            for key_id in scope_api_keys_for_request(
                stored_org_keys, request
            ).values_list("id", flat=True)
        }
        return [
            key_id
            for key_id in stored
            if key_id in live_ids and key_id not in visible_ids
        ]

    def validate_applied_keys(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError("applied_keys must be a list")
        normalized = []
        malformed = []
        for key_id in value:
            try:
                parsed = str(uuid.UUID(key_id)) if isinstance(key_id, str) else None
            except (ValueError, AttributeError):
                parsed = None
            if parsed is None:
                malformed.append(str(key_id))
            elif parsed not in normalized:
                normalized.append(parsed)
        org = self.context.get("organization")
        request = self.context.get("request")
        preserved = self._preserved_out_of_scope_key_ids(org, request)
        known = set(preserved)
        if org is not None and normalized:
            keys = AgentccAPIKey.no_workspace_objects.filter(
                organization=org, deleted=False, id__in=normalized
            )
            if request is not None:
                keys = scope_api_keys_for_request(keys, request)
            known |= {str(key_id) for key_id in keys.values_list("id", flat=True)}
        invalid = malformed + [key_id for key_id in normalized if key_id not in known]
        if invalid:
            raise serializers.ValidationError(
                f"Unknown or unauthorized key IDs: {invalid}"
            )
        for key_id in preserved:
            if key_id not in normalized:
                normalized.append(key_id)
        return normalized

    def validate(self, attrs):
        self._validate_reserved_transition(attrs)
        self._validate_stored_checks_before_running(attrs)
        self._validate_one_entry_per_global_check(attrs)
        if "checks" in attrs:
            self._validate_submitted_patterns(attrs)
            self._validate_builtin_checks_before_running(attrs, attrs["checks"])
        if self.instance is not None and not ({"scope", "applied_keys"} & attrs.keys()):
            # A change that leaves scope and keys alone (Active, mode, checks)
            # is not refused for a pairing an older version saved.
            return attrs
        scope = attrs.get("scope", self.instance.scope if self.instance else "global")
        keys = attrs.get(
            "applied_keys", self.instance.applied_keys if self.instance else []
        )
        if scope == AgentccGuardrailPolicy.SCOPE_KEY and not keys:
            raise serializers.ValidationError(
                {"applied_keys": "Key policies require at least one applied key"}
            )
        if scope != AgentccGuardrailPolicy.SCOPE_KEY and keys:
            raise serializers.ValidationError(
                {"applied_keys": "Only key policies may have applied keys"}
            )
        # Project policies are persisted but not evaluated by the gateway yet.
        return attrs

    def _organization(self):
        """Whose policy this is: the stored one's, else the one of the request."""
        if self.instance is not None and self.instance.organization_id:
            return self.instance.organization
        return self.context.get("organization")

    def _validate_submitted_patterns(self, attrs):
        # Only checks this save sends: a stored empty pattern does not stop a
        # rename or another change.
        active = attrs.get(
            "is_active", self.instance.is_active if self.instance else True
        )
        if not active or self._is_org_config_row():
            return
        section = {"checks": attrs["checks"]}
        scope = attrs.get("scope", self.instance.scope if self.instance else None)
        reason = guardrails_empty_pattern_error(section, "checks")
        # A policy that the settings hold was judged with them, where it is known
        # whether a push takes it along.
        if not reason and not self.context.get("policy_in_settings"):
            reason = new_check_error(
                section,
                self._organization(),
                "checks",
                on_a_key=scope == AgentccGuardrailPolicy.SCOPE_KEY,
                was=self.instance.checks if self.instance else None,
            )
        if reason:
            raise serializers.ValidationError({"checks": reason})

    def _validate_reserved_transition(self, attrs):
        instance = self.instance
        if (
            instance is not None
            and instance.name.startswith("__")
            and instance.scope != AgentccGuardrailPolicy.SCOPE_KEY
            and (
                attrs.get("scope", instance.scope) != instance.scope
                or attrs.get("name", instance.name) != instance.name
            )
        ):
            # Check the original identity, including simultaneous rename/repair.
            # Refuse rename alone too, so it cannot erase that identity before a
            # second request changes scope. Already-key legacy rows can recover.
            raise serializers.ValidationError(
                {"scope": "Reserved policies cannot be renamed or reassigned"}
            )

    def _validate_stored_checks_before_running(self, attrs):
        # Every save through this API makes an active key policy run on the
        # gateway. A row saved before checks were validated can hold values
        # this API refuses (a threshold of 50 never fires, as scores stop at
        # 1), so a save that leaves its checks alone must not activate them.
        instance = self.instance
        if instance is None or "checks" in attrs:
            return
        scope = attrs.get("scope", instance.scope)
        active = attrs.get("is_active", instance.is_active)
        if not active:
            return
        # Saving any active policy pushes its stored checks (a global one
        # through the global sync), so outbound addresses and environment
        # values are checked for every scope, the org config row included.
        # A stored check turned off does not run, and every turn-on checks it
        # again, so it never blocks this save, a secret key in it included.
        # This API refuses a "${NAME}" secret key when it is submitted.
        if reason := guardrail_settings_error(
            instance.checks,
            path="checks",
            lookups=self.context.get("lookups"),
            submitted=False,
        ):
            raise serializers.ValidationError(
                {"checks": self._stored_checks_message(reason)}
            )
        if self._is_org_config_row():
            return
        if scope == AgentccGuardrailPolicy.SCOPE_GLOBAL:
            # The global sync pushes these checks as stored, and the remaining
            # non-blocklist builtin checks below run for key policies only.
            self._validate_stored_remediation(instance.checks)
        if scope != AgentccGuardrailPolicy.SCOPE_KEY:
            self._validate_stored_keyword_blocklists(instance.checks)
            return
        try:
            self.validate_checks(instance.checks, stored=True)
            self._validate_builtin_checks_before_running(attrs, instance.checks)
        except serializers.ValidationError as e:
            details = (
                e.detail.get("checks", []) if isinstance(e.detail, dict) else e.detail
            )
            if not isinstance(details, list):
                details = [details]
            reasons = "; ".join(str(d) for d in details)
            raise serializers.ValidationError(
                {"checks": self._stored_checks_message(reasons)}
            ) from e

    def _validate_stored_remediation(self, checks):
        # A remediation the gateway does not read leaves detected content as
        # is. A check turned off does not run, so it is not checked.
        if not isinstance(checks, list):
            return
        for i, check in enumerate(checks):
            if not isinstance(check, dict) or not check.get("enabled", True):
                continue
            config = check.get("config")
            if isinstance(config, list):
                try:
                    config = dict(config)  # The push reads key/value pairs as a map.
                except (TypeError, ValueError):
                    continue
            name = check.get("name")
            if isinstance(name, str) and (reason := remediation_error(name, config)):
                message = self._stored_checks_message(f"Check at index {i}: {reason}")
                raise serializers.ValidationError({"checks": message})

    def _validate_stored_keyword_blocklists(self, checks):
        # Active global and project policies must not activate or keep running
        # an unusable keyword-blocklist check (for example blocklist_id or
        # empty words/patterns) when saved without resubmitting checks.
        if not isinstance(checks, list):
            return
        for i, check in enumerate(checks):
            if (
                not isinstance(check, dict)
                or not check.get("enabled", True)
                or check.get("name") != "keyword-blocklist"
            ):
                continue
            config = check.get("config")
            if isinstance(config, list):
                try:
                    config = dict(config)
                except (TypeError, ValueError):
                    pass
            if reason := _keyword_blocklist_error(config):
                message = self._stored_checks_message(
                    f"Check at index {i} (keyword-blocklist): {reason}"
                )
                raise serializers.ValidationError({"checks": message})

    def _validate_one_entry_per_global_check(self, attrs):
        # The global sync merges checks by their raw name, so a later entry of
        # the same check in one policy would silently replace an earlier one
        # before any collision is seen. Refuse it here instead. Across
        # different global policies the later policy still wins, as the sync
        # documents.
        instance = self.instance
        scope = attrs.get("scope", instance.scope if instance else "global")
        if scope != AgentccGuardrailPolicy.SCOPE_GLOBAL or self._is_org_config_row():
            return
        if "checks" in attrs:
            checks = attrs["checks"]
        elif instance is not None and attrs.get("is_active", instance.is_active):
            checks = instance.checks
        else:
            return
        if not isinstance(checks, list):
            return
        pairs = colliding_check_names(
            check.get("name") for check in checks if isinstance(check, dict)
        )
        if not pairs:
            return
        named = "; ".join(
            f"'{first}'" if first == later else f"'{first}' and '{later}'"
            for first, later in pairs
        )
        raise serializers.ValidationError(
            {
                "checks": (
                    f"A policy names one check twice ({named}). "
                    "Keep one entry per check."
                )
            }
        )

    def _stored_checks_message(self, reasons):
        # Apply only accepts assignments, so checks must be saved separately.
        guidance = (
            "PATCH the policy with corrected checks, scope='key', "
            "and intended applied_keys, then retry apply."
            if getattr(self.context.get("view"), "action", None) == "apply"
            else "Send corrected checks with this save."
        )
        return f"The stored checks cannot run on the gateway ({reasons}). {guidance}"

    def _validate_builtin_checks_before_running(self, attrs, checks):
        # Validate effective state, not just the submitted field: operators must
        # still be able to deactivate a legacy row or disable its broken check.
        instance = self.instance
        scope = attrs.get("scope", instance.scope if instance else "global")
        active = attrs.get("is_active", instance.is_active if instance else True)
        if self._is_org_config_row() or not active:
            return
        is_key_scope = scope == AgentccGuardrailPolicy.SCOPE_KEY
        if is_key_scope and duplicate_check_identity(checks):
            raise serializers.ValidationError(
                {
                    "checks": (
                        "Duplicate canonical check identities cannot run on the gateway. "
                        "Remove duplicates or deactivate the policy."
                    )
                }
            )
        for i, check in enumerate(checks):
            if not check.get("enabled", True):
                continue
            name = check["name"]
            if name != "keyword-blocklist":
                if not is_key_scope:
                    continue
                reason = builtin_config_error(
                    name,
                    check.get("config", {}),
                    check.get("threshold", check.get("confidence_threshold", 0.8)),
                )
                if reason:
                    raise serializers.ValidationError(
                        {"checks": f"Check at index {i} ({name}): {reason}"}
                    )
                continue
            if reason := _keyword_blocklist_error(check.get("config")):
                raise serializers.ValidationError(
                    {"checks": f"Check at index {i} (keyword-blocklist): {reason}"}
                )

    def _is_org_config_row(self):
        # The org config editor (views/org_config.py) stores org-wide checks in
        # the reserved __ui_guardrails__ row, and re-sends every org check on
        # each settings save, including values the Overview tab and the
        # update-guardrail API wrote (any action, a threshold such as 50).
        # Those writers are not bounded like this API, so refusing such a
        # value here would block every later settings save. The gateway
        # contract still validates that row's checks before they go live.
        instance = self.instance
        data = getattr(self, "initial_data", {})
        return (
            self.context.get("org_config_editor") is _ORG_CONFIG_EDITOR_CONTEXT
            and isinstance(instance, AgentccGuardrailPolicy)
            and instance.name == "__ui_guardrails__"
            and instance.scope == AgentccGuardrailPolicy.SCOPE_GLOBAL
            and data.get("scope", instance.scope) == AgentccGuardrailPolicy.SCOPE_GLOBAL
            and data.get("name", instance.name) == instance.name
        )

    def validate_checks(self, value, *, stored: bool = False):
        # With ``stored``, ``value`` is the row's saved checks, whose outbound
        # settings _validate_stored_checks_before_running has checked already,
        # leaving out the checks turned off.
        if not isinstance(value, list):
            raise serializers.ValidationError("checks must be a JSON array")
        data = getattr(self, "initial_data", {})
        inactive = False
        if not stored:
            # An inactive policy's checks do not run. A save that makes the
            # policy active again checks its stored checks then. Secret keys
            # are stored encrypted, so that later check cannot see a "${NAME}"
            # value: under a secret key it is refused here, active or not, in
            # a check turned off too. Other keys of a check turned off are not
            # checked, as guardrail_settings_error says.
            inactive = (
                data.get(
                    "is_active", self.instance.is_active if self.instance else True
                )
                is False
            )
            if inactive:
                reason = guardrail_env_reference_error(value, "checks")
            else:
                reason = guardrail_settings_error(
                    value, path="checks", lookups=self.context.get("lookups")
                )
            if reason:
                raise serializers.ValidationError(reason)
        strict = not self._is_org_config_row()
        scope = data.get("scope", self.instance.scope if self.instance else "global")
        for i, check in enumerate(value):
            if not isinstance(check, dict):
                raise serializers.ValidationError(
                    f"Check at index {i} must be a JSON object"
                )
            if not isinstance(check.get("name"), str) or not check["name"].strip():
                raise serializers.ValidationError(
                    f"Check at index {i} must have a non-empty name"
                )
            if not strict:
                if (
                    "config" in check
                    and check["config"] is not None
                    and not isinstance(check["config"], dict)
                ):
                    raise serializers.ValidationError(
                        f"Check at index {i} has invalid config"
                    )
                continue
            if "action" in check and check["action"] not in _POLICY_ACTIONS:
                raise serializers.ValidationError(
                    f"Check at index {i} has invalid action"
                )
            if (
                check.get("action") == "redact"
                and check.get("enabled", True) is not False
                and not can_redact(check["name"])
            ):
                # The gateway would run it as log and forward the raw text.
                raise serializers.ValidationError(
                    f"Check at index {i} ({check['name']}) cannot redact content; "
                    "only pii-detection, secret-detection and keyword-blocklist "
                    "can. Choose block, warn or log."
                )
            for field in ("threshold", "confidence_threshold"):
                if field in check and (
                    isinstance(check[field], bool)
                    or not isinstance(check[field], (int, float))
                    or not 0 <= check[field] <= 1
                ):
                    raise serializers.ValidationError(
                        f"Check at index {i} has invalid {field}"
                    )
            if "enabled" in check and not isinstance(check["enabled"], bool):
                raise serializers.ValidationError(
                    f"Check at index {i} has invalid enabled"
                )
            # Skipped for a save that leaves the policy inactive. A later save that
            # makes it run checks the stored value, so turning off is never blocked.
            if (
                not inactive
                and check.get("enabled", True)
                and (reason := remediation_error(check["name"], check.get("config")))
            ):
                raise serializers.ValidationError(f"Check at index {i}: {reason}")
            # Defer selected builtin config to effective-state validation so
            # malformed config cannot block deactivation/disable recovery. Keep
            # nonselected public envelope rules (and the existing keyword rule).
            deferred_config = check["name"] == "keyword-blocklist" or (
                scope == AgentccGuardrailPolicy.SCOPE_KEY
                and check["name"] in BUILTIN_CONFIG_NAMES
            )
            if "config" in check and (
                (not deferred_config and not isinstance(check["config"], dict))
                or (deferred_config and is_pairs_list_config(check["config"]))
            ):
                raise serializers.ValidationError(
                    f"Check at index {i} has invalid config"
                )
        return value

    def validate_scope(self, value):
        valid = [c[0] for c in AgentccGuardrailPolicy.SCOPE_CHOICES]
        if value not in valid:
            raise serializers.ValidationError(
                f"scope must be one of: {', '.join(valid)}"
            )
        return value

    def validate_mode(self, value):
        valid = [c[0] for c in AgentccGuardrailPolicy.MODE_CHOICES]
        if value not in valid:
            raise serializers.ValidationError(
                f"mode must be one of: {', '.join(valid)}"
            )
        return value

    def create(self, validated_data):
        checks = validated_data.get("checks", [])
        if checks is not None:
            try:
                refuse_control_characters("checks", checks)
            except OrgConfigTextRefused as exc:
                raise serializers.ValidationError({"checks": str(exc)}) from exc
        sanitized, secrets = _extract_secrets(checks)
        validated_data["checks"] = sanitized
        instance = super().create(validated_data)
        if secrets:
            instance.encrypted_check_configs = _encrypt_secrets(secrets)
            instance.save(update_fields=["encrypted_check_configs"])
        return instance

    def update(self, instance, validated_data):
        checks = validated_data.get("checks")
        if checks is not None:
            try:
                refuse_control_characters("checks", checks)
            except OrgConfigTextRefused as exc:
                raise serializers.ValidationError({"checks": str(exc)}) from exc
            existing_secrets = _decrypt_secrets(instance.encrypted_check_configs)
            # A read masks a secret a legacy row still stores in plain text;
            # sent back, the placeholder keeps that stored value.
            restore_policy_check_secrets(checks, instance.checks)

            # Capture which sensitive keys the user *explicitly* sent as the
            # sentinel — those mean "keep existing encrypted value". Must do
            # this BEFORE _extract_secrets, which sanitizes everything to
            # sentinel and would otherwise make every key look preserved.
            preserve = {}  # {check_name: set(keys)}
            # A kept secret stays with the destination it was saved for: a
            # check whose destination changes must send its credential again.
            # A name used more than once, before or after the edit, is
            # ambiguous and keeps no secret.
            ambiguous = ambiguous_check_names(instance.checks)
            ambiguous |= ambiguous_check_names(checks)
            saved = {
                check.get("name"): check
                for check in (instance.checks or [])
                if isinstance(check, dict) and check.get("name")
            }
            # A value saved before its key became sensitive is still plain
            # text in the stored check; a placeholder sent back keeps it.
            legacy: dict[str, dict[str, str]] = {}  # {check_name: {key: plain text}}
            for check in checks:
                name = check.get("name")
                saved_check = saved.get(name)
                if not name or name in ambiguous or not isinstance(saved_check, dict):
                    continue
                # Top-level fields and config fields are kept on the same
                # terms a push fills them (services/config_push.py).
                if not same_destination(check, saved_check):
                    continue
                cfg = check.get("config")
                saved_cfg = saved_check.get("config")
                if isinstance(cfg, dict) and not same_destination(cfg, saved_cfg):
                    continue
                if name in existing_secrets and not destination_fingerprint_matches(
                    cfg, existing_secrets[name]
                ):
                    continue
                # (path, place the path is read from in the saved check)
                sent: list[tuple[str, Any]] = []
                if isinstance(cfg, dict):
                    sent.extend(
                        (path, saved_cfg) for path in _collect_sentinel_paths(cfg)
                    )
                sent.extend(
                    (key, saved_check)
                    for key, value in check.items()
                    if key != "config"
                    and _is_secret_key(key)
                    and value == ENCRYPTED_SENTINEL
                )
                for path, saved_place in sent:
                    preserve.setdefault(name, set()).add(path)
                    found, old = _lookup_secret_path(saved_place, path)
                    if found and is_plaintext_guardrail_secret(
                        path.rsplit(".", 1)[-1], old
                    ):
                        legacy.setdefault(name, {}).setdefault(path, old)

            sanitized, new_secrets = _extract_secrets(checks)
            by_name_cfg = {
                check.get("name"): check.get("config")
                for check in checks
                if isinstance(check, dict) and check.get("name")
            }

            for name, keys in preserve.items():
                existing_bucket = existing_secrets.get(name)
                for key in keys:
                    found, existing_val = _lookup_secret_path(existing_bucket, key)
                    if found:
                        new_secrets.setdefault(name, {})[key] = existing_val
                    elif key in legacy.get(name, {}):
                        new_secrets.setdefault(name, {})[key] = legacy[name][key]
                if (
                    name in new_secrets
                    and DESTINATION_FINGERPRINT_KEY not in new_secrets[name]
                ):
                    new_secrets[name][DESTINATION_FINGERPRINT_KEY] = (
                        destination_fingerprint(by_name_cfg.get(name))
                    )

            validated_data["checks"] = sanitized
            instance.encrypted_check_configs = (
                _encrypt_secrets(new_secrets) if new_secrets else None
            )

        return super().update(instance, validated_data)
