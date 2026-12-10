import copy
import uuid

import structlog
from rest_framework import serializers

from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.services import guardrail_urls
from agentcc.services.guardrail_env_refs import (
    GuardrailEnvReference,
    GuardrailEvalIdMissing,
    policy_checks_env_reference_path,
    policy_checks_missing_eval_id_path,
)
from agentcc.services.keyword_blocklist_rules import (
    KeywordBlocklistUnknownKey,
    policy_blocklist_configs,
    reject_new_unknown_keys,
)
from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL, SENSITIVE_KEYS
from integrations.services.credentials import CredentialManager
from agentcc.guardrail_config_validation import BUILTIN_CONFIG_NAMES, builtin_config_error, duplicate_check_identity
from agentcc.models import AgentccAPIKey
from agentcc.services.outbound_settings import guardrail_env_reference_error, guardrail_settings_error

logger = structlog.get_logger(__name__)

# Identity token supplied only by the org-config view, never request data. The
# exception also requires the original and effective row to remain global.
_ORG_CONFIG_EDITOR_CONTEXT = object()

# docs-agentcc-711, item 2: the gateway receives only an org's global
# policies (guardrail_sync), so a policy set to its keys or its projects
# stopped running for every key, the targeted ones included. Key and project
# scope are refused on every write path (create, update, apply); a policy a
# release before this one left at key or project scope still reads back, and
# setting it to global (or agentcc_find_scoped_guardrail_policies --repair
# --apply) restores it.
SCOPED_POLICY_NOT_SUPPORTED = "scoped_policy_not_supported"
SCOPED_POLICY_NOT_SUPPORTED_MESSAGE = (
    "Guardrail policies apply to every key of the organization. Key and "
    "project scope are not supported, so the policy was left unchanged."
)
_SCOPE_HELP = (
    "Always global: the policy runs for every key of the organization. Key "
    "and project scope are not supported (400 scoped_policy_not_supported)."
)
_APPLIED_HELP = (
    "Not used. Kept from earlier releases, which stored the keys or projects "
    "a policy was applied to; a policy runs for every key of the organization."
)
_READ_SCOPE_HELP = (
    "The stored scope. Global for every policy this release writes. A policy "
    "an earlier release left at key or project scope reads back as stored and "
    "is not pushed until it is set to global."
)


class _GlobalScopeField(serializers.ChoiceField):
    """The scope a write may set: global only. A stored key or project scope
    from an earlier release reads back as stored."""

    def __init__(self, **kwargs):
        super().__init__(
            choices=[(AgentccGuardrailPolicy.SCOPE_GLOBAL, "Global")], **kwargs
        )

    def to_internal_value(self, data):
        if data in (
            AgentccGuardrailPolicy.SCOPE_KEY,
            AgentccGuardrailPolicy.SCOPE_PROJECT,
        ):
            raise serializers.ValidationError(
                SCOPED_POLICY_NOT_SUPPORTED_MESSAGE, code=SCOPED_POLICY_NOT_SUPPORTED
            )
        return super().to_internal_value(data)


def _extract_secrets(checks):
    """
    Extract sensitive values from check configs.

    Returns:
        (sanitized_checks, secrets_map)
        sanitized_checks: checks with sensitive values replaced by sentinel
        secrets_map: {check_name: {key: real_value, ...}}
    """
    sanitized = copy.deepcopy(checks)
    secrets = {}
    for check in sanitized:
        name = check.get("name")
        cfg = check.get("config")
        if not name or not isinstance(cfg, dict):
            continue
        check_secrets = {}
        for key in list(cfg.keys()):
            if key in SENSITIVE_KEYS and cfg[key] and cfg[key] != ENCRYPTED_SENTINEL:
                check_secrets[key] = cfg[key]
                cfg[key] = ENCRYPTED_SENTINEL
        if check_secrets:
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
    scope = _GlobalScopeField(required=False, help_text=_SCOPE_HELP)
    applied_keys = serializers.JSONField(read_only=True, help_text=_APPLIED_HELP)
    applied_projects = serializers.JSONField(read_only=True, help_text=_APPLIED_HELP)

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

    def validate_name(self, value):
        if value.startswith("__"):
            raise serializers.ValidationError("Names starting with __ are reserved")
        return value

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
        known = set()
        if org is not None and normalized:
            known = {
                str(key_id)
                for key_id in AgentccAPIKey.no_workspace_objects.filter(
                    organization=org, deleted=False, id__in=normalized
                ).values_list("id", flat=True)
            }
        invalid = malformed + [key_id for key_id in normalized if key_id not in known]
        if invalid:
            raise serializers.ValidationError(
                f"Unknown or unauthorized key IDs: {invalid}"
            )
        return normalized

    def validate(self, attrs):
        self._validate_reserved_transition(attrs)
        self._validate_stored_checks_before_running(attrs)
        if "checks" in attrs:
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
        if self._is_org_config_row() or scope != AgentccGuardrailPolicy.SCOPE_KEY:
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
        if (
            self._is_org_config_row()
            or scope != AgentccGuardrailPolicy.SCOPE_KEY
            or not active
        ):
            return
        if duplicate_check_identity(checks):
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
            config = check.get("config")
            reason = None
            if not isinstance(config, dict):
                reason = "config must be a JSON object with words"
            else:
                words = config.get("words")
                if (
                    not isinstance(words, list)
                    or not words
                    or any(
                        not isinstance(word, str) or not word.strip() for word in words
                    )
                ):
                    reason = "words must be a non-empty array of non-blank strings"
                elif "whole_word" in config and not isinstance(
                    config["whole_word"], bool
                ):
                    reason = "whole_word must be a boolean"
                elif "max_matches" in config:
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
                        reason = "max_matches must be a positive integer below 2^63"
            if reason:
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
                continue
            if "action" in check and check["action"] not in ("block", "warn", "log"):
                raise serializers.ValidationError(
                    f"Check at index {i} has invalid action"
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
            # Defer selected builtin config to effective-state validation so
            # malformed config cannot block deactivation/disable recovery. Keep
            # nonselected public envelope rules (and the existing keyword rule).
            deferred_config = check["name"] == "keyword-blocklist" or (
                scope == AgentccGuardrailPolicy.SCOPE_KEY
                and check["name"] in BUILTIN_CONFIG_NAMES
            )
            if (
                not deferred_config
                and "config" in check
                and not isinstance(check["config"], dict)
            ):
                raise serializers.ValidationError(
                    f"Check at index {i} has invalid config"
                )
            # A check's name is a non-empty string, the key the gateway runs
            # it under. A number saved, and guardrail_sync then stored it
            # where the contract refuses it, so every later org-config save
            # answered 400; a list or an object broke every sync; null or ""
            # left the check out of every push.
            name = check["name"]
            if not isinstance(name, str) or not name.strip():
                raise serializers.ValidationError(
                    f"checks[{i}].name must be a non-empty string",
                    code="guardrail_check_name_invalid",
                )
            # A check's config is an object (or absent / null: no settings,
            # pushed as {}). Anything else used to save, and guardrail_sync
            # then stored it in the active org config, where no push could
            # transform it.
            config = check.get("config")
            if config is not None and not isinstance(config, dict):
                raise serializers.ValidationError(
                    f"checks[{i}].config must be a JSON object",
                    code="guardrail_check_config_not_an_object",
                )
        # A "${VAR}" in a string the gateway could expand (a futureagi check's
        # credentials or base_url, an external-provider check's top-level
        # settings) would be expanded against the gateway's own environment
        # once the policy is merged into an org config and pushed. Refuse it
        # here, on the policy
        # save path, as the org-config write paths do; any other "${" is
        # plain text.
        path = policy_checks_env_reference_path(value, "checks")
        if path:
            raise serializers.ValidationError(
                str(GuardrailEnvReference(path)), code=GuardrailEnvReference.code
            )
        # A check's callback URL must be well-formed before a policy sync
        # pushes it into the org config and the gateway dials it. The policy
        # write path bypasses the config writer, so it is
        # checked here.
        try:
            guardrail_urls.reject_bad_policy_check_urls(value)
        except guardrail_urls.BadGuardrailURL as e:
            raise serializers.ValidationError(str(e), code=e.code) from None
        # A keyword-blocklist check runs on words, whole_word and max_matches
        # only; any other key (a stored blocklist's id) used to save silently
        # and block nothing (docs-agentcc-711, item 1). One the stored policy
        # already holds with the same value is kept.
        stored = self.instance.checks if self.instance is not None else []
        missing_eval_path = policy_checks_missing_eval_id_path(value, stored, "checks")
        if missing_eval_path:
            raise serializers.ValidationError(
                str(GuardrailEvalIdMissing(missing_eval_path)),
                code=GuardrailEvalIdMissing.code,
            )
        try:
            reject_new_unknown_keys(
                policy_blocklist_configs(value), policy_blocklist_configs(stored)
            )
        except KeywordBlocklistUnknownKey as e:
            raise serializers.ValidationError(str(e), code=e.code) from None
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
            existing_secrets = _decrypt_secrets(instance.encrypted_check_configs)

            # Capture which sensitive keys the user *explicitly* sent as the
            # sentinel — those mean "keep existing encrypted value". Must do
            # this BEFORE _extract_secrets, which sanitizes everything to
            # sentinel and would otherwise make every key look preserved.
            preserve = {}  # {check_name: set(keys)}
            for check in checks:
                name = check.get("name")
                cfg = check.get("config")
                if not name or not isinstance(cfg, dict):
                    continue
                for key, value in cfg.items():
                    if key in SENSITIVE_KEYS and value == ENCRYPTED_SENTINEL:
                        preserve.setdefault(name, set()).add(key)

            sanitized, new_secrets = _extract_secrets(checks)

            for name, keys in preserve.items():
                for key in keys:
                    if name in existing_secrets and key in existing_secrets[name]:
                        new_secrets.setdefault(name, {})[key] = existing_secrets[name][
                            key
                        ]

            validated_data["checks"] = sanitized
            instance.encrypted_check_configs = (
                _encrypt_secrets(new_secrets) if new_secrets else None
            )

        return super().update(instance, validated_data)


class AgentccGuardrailPolicyReadSerializer(AgentccGuardrailPolicySerializer):
    """A policy as the API returns it: list, retrieve and the create, PUT and
    PATCH responses. Writes go through AgentccGuardrailPolicySerializer, which
    accepts scope global only; a policy an earlier release left at key or
    project scope still reads back as stored, so the response declares every
    stored scope. Output only: no view validates input with it."""

    scope = serializers.ChoiceField(
        choices=AgentccGuardrailPolicy.SCOPE_CHOICES,
        read_only=True,
        help_text=_READ_SCOPE_HELP,
    )

    class Meta(AgentccGuardrailPolicySerializer.Meta):
        ref_name = "AgentccGuardrailPolicyRead"
