"""Prompts setting adapter (v1 kind)."""

from __future__ import annotations

import copy
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any
from uuid import UUID

from django.db import transaction
from django.db.models import QuerySet

from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.services.prompt_service import (
    ServiceError,
    _normalize_message_content,
    create_prompt_template,
    create_prompt_version,
    delete_prompt_template,
    set_default_prompt_version,
)
from tfc.utils.base_model import workspace_scope_q
from workspace_config.adapters.base import canonical_hash
from workspace_config.types import (
    KEY_PATTERN,
    ApplyCtx,
    ApplyItemError,
    CurrentResource,
    PlanChange,
    SettingKind,
    SpecError,
    UpdateOutcome,
)

ALLOWED_PROMPT_KEYS = frozenset(
    {"description", "model", "configuration", "messages", "placeholders"}
)
ALLOWED_MESSAGE_KEYS = frozenset(
    {"role", "content", "name", "tool_calls", "tool_call_id"}
)
DERIVED_CONFIG_KEYS = frozenset({"model_detail", "modelDetail"})


def _drop_derived_config_keys(config: Mapping[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for k, v in config.items():
        if k in DERIVED_CONFIG_KEYS:
            continue
        cleaned[str(k)] = copy.deepcopy(v)
    return cleaned


def _canonicalize_messages(
    raw_messages: Any, *, path_prefix: str
) -> list[dict[str, Any]]:
    if not isinstance(raw_messages, list) or len(raw_messages) == 0:
        raise SpecError(
            f"{path_prefix}.messages",
            "Must be a non-empty list of chat messages.",
        )

    messages_copy: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_messages):
        msg_path = f"{path_prefix}.messages[{idx}]"
        if not isinstance(item, Mapping):
            raise SpecError(msg_path, "Each message must be an object.")
        unknown = sorted(set(item.keys()) - ALLOWED_MESSAGE_KEYS)
        if unknown:
            raise SpecError(
                msg_path,
                f"Unknown message field(s): {', '.join(unknown)}.",
            )
        role = item.get("role")
        if not isinstance(role, str) or not role.strip():
            raise SpecError(
                f"{msg_path}.role", "Message role must be a non-empty string."
            )
        if "content" not in item:
            raise SpecError(f"{msg_path}.content", "Message content is required.")
        content = item["content"]
        if isinstance(content, str):
            pass
        elif isinstance(content, list):
            for part_idx, part in enumerate(content):
                if not isinstance(part, Mapping) or not isinstance(
                    part.get("type"), str
                ):
                    raise SpecError(
                        f"{msg_path}.content[{part_idx}]",
                        "Each structured content item must be an object with a string 'type'.",
                    )
        else:
            raise SpecError(
                f"{msg_path}.content",
                "Message content must be a string or a list of content blocks.",
            )
        msg_dict = copy.deepcopy(dict(item))
        msg_dict["role"] = role.strip()
        messages_copy.append(msg_dict)

    _normalize_message_content(messages_copy)
    return messages_copy


def _canonicalize_snapshot(
    *,
    description: str,
    snapshot: Any,
) -> dict[str, Any]:
    """Build the canonical user-declared spec from a stored PromptVersion snapshot.

    Handles both list-shaped snapshots (legacy/service list) and dict-shaped snapshots.
    Drops derived keys such as ``configuration.model_detail``.
    """
    entry: Mapping[str, Any]
    if isinstance(snapshot, list):
        entry = snapshot[0] if snapshot and isinstance(snapshot[0], Mapping) else {}
    elif isinstance(snapshot, Mapping):
        entry = snapshot
    else:
        entry = {}

    raw_config = entry.get("configuration")
    config_dict = (
        _drop_derived_config_keys(raw_config) if isinstance(raw_config, Mapping) else {}
    )
    raw_messages = entry.get("messages")
    messages_list: list[dict[str, Any]] = []
    if isinstance(raw_messages, list):
        for msg in raw_messages:
            if isinstance(msg, Mapping):
                filtered = {
                    str(k): copy.deepcopy(v)
                    for k, v in msg.items()
                    if str(k) in ALLOWED_MESSAGE_KEYS
                }
                messages_list.append(filtered)
    _normalize_message_content(messages_list)

    canonical: dict[str, Any] = {
        "description": description or "",
        "configuration": config_dict,
        "messages": messages_list,
    }
    placeholders = entry.get("placeholders")
    if isinstance(placeholders, list) and len(placeholders) > 0:
        canonical["placeholders"] = copy.deepcopy(placeholders)
    return canonical


def _pick_default_version(versions: list[PromptVersion]) -> PromptVersion | None:
    """Pick the active default PromptVersion from versions ordered newest-first."""
    for version in versions:
        if version.is_default and not version.is_draft:
            return version
    for version in versions:
        if version.is_default:
            return version
    for version in versions:
        if not version.is_draft:
            return version
    return versions[0] if versions else None


def _select_default_version(template: PromptTemplate) -> PromptVersion | None:
    """Pick the active default PromptVersion for ``template``."""
    versions = list(
        PromptVersion.no_workspace_objects.filter(
            original_template=template,
            deleted=False,
        ).order_by("-created_at")
    )
    return _pick_default_version(versions)


def _diff_reasons(before_spec: dict[str, Any], after_spec: dict[str, Any]) -> list[str]:
    reasons: list[str] = []
    before_cfg = before_spec.get("configuration") or {}
    after_cfg = after_spec.get("configuration") or {}
    before_model = before_cfg.get("model")
    after_model = after_cfg.get("model")
    if before_model != after_model:
        reasons.append(f"model {before_model or 'unset'} → {after_model or 'unset'}")

    other_cfg_keys = (set(before_cfg.keys()) | set(after_cfg.keys())) - {"model"}
    changed_cfg = sorted(
        k for k in other_cfg_keys if before_cfg.get(k) != after_cfg.get(k)
    )
    if changed_cfg:
        if len(changed_cfg) == 1:
            reasons.append(f"{changed_cfg[0]} changed")
        else:
            reasons.append("configuration changed")

    before_msgs = before_spec.get("messages") or []
    after_msgs = after_spec.get("messages") or []
    if before_msgs != after_msgs:
        before_sys = [m for m in before_msgs if m.get("role") == "system"]
        after_sys = [m for m in after_msgs if m.get("role") == "system"]
        before_non_sys = [m for m in before_msgs if m.get("role") != "system"]
        after_non_sys = [m for m in after_msgs if m.get("role") != "system"]
        if before_sys != after_sys and before_non_sys == after_non_sys:
            reasons.append("system message changed")
        elif before_sys == after_sys and before_non_sys != after_non_sys:
            reasons.append("messages changed")
        else:
            reasons.append("messages changed")

    if (before_spec.get("description") or "") != (after_spec.get("description") or ""):
        reasons.append("description changed")

    if (before_spec.get("placeholders") or []) != (
        after_spec.get("placeholders") or []
    ):
        reasons.append("placeholders changed")

    return reasons


class PromptsAdapter:
    """Adapter managing workspace ``PromptTemplate`` + default ``PromptVersion``."""

    kind: str = SettingKind.PROMPTS

    def normalize(self, key: str, spec: Mapping[str, Any]) -> dict[str, Any]:
        path_prefix = f"prompts.{key}"
        if not isinstance(key, str) or not KEY_PATTERN.match(key):
            raise SpecError(
                path_prefix,
                "Prompt name must start with a letter or digit and use only letters, digits, spaces, '_', '.', or '-' (max 200 chars).",
            )
        if not isinstance(spec, Mapping):
            raise SpecError(path_prefix, "Prompt definition must be an object.")

        unknown = sorted(set(spec.keys()) - ALLOWED_PROMPT_KEYS)
        if unknown:
            raise SpecError(
                path_prefix,
                f"Unknown field(s): {', '.join(unknown)}.",
            )

        raw_description = spec.get("description", "")
        if raw_description is None:
            raw_description = ""
        if not isinstance(raw_description, str):
            raise SpecError(
                f"{path_prefix}.description", "Description must be a string."
            )
        if len(raw_description) > 2000:
            raise SpecError(
                f"{path_prefix}.description",
                "Description must be at most 2000 characters.",
            )

        raw_config = spec.get("configuration", {})
        if raw_config is None:
            raw_config = {}
        if not isinstance(raw_config, Mapping):
            raise SpecError(
                f"{path_prefix}.configuration",
                "Configuration must be an object.",
            )
        config_dict = _drop_derived_config_keys(raw_config)

        top_model = spec.get("model")
        cfg_model = config_dict.get("model")
        if top_model is not None and (
            not isinstance(top_model, str) or not top_model.strip()
        ):
            raise SpecError(f"{path_prefix}.model", "Model must be a non-empty string.")
        if cfg_model is not None and (
            not isinstance(cfg_model, str) or not cfg_model.strip()
        ):
            raise SpecError(
                f"{path_prefix}.configuration.model",
                "Model must be a non-empty string.",
            )
        if top_model and cfg_model and top_model.strip() != cfg_model.strip():
            raise SpecError(
                f"{path_prefix}.model",
                "Top-level 'model' disagrees with 'configuration.model'. Specify one value.",
            )
        resolved_model = (top_model or cfg_model or "").strip()
        if not resolved_model:
            raise SpecError(
                f"{path_prefix}.model",
                "A model name is required (set 'model' or 'configuration.model').",
            )
        config_dict["model"] = resolved_model

        messages = _canonicalize_messages(spec.get("messages"), path_prefix=path_prefix)

        canonical: dict[str, Any] = {
            "description": raw_description,
            "configuration": config_dict,
            "messages": messages,
        }
        if "placeholders" in spec and spec["placeholders"] is not None:
            placeholders = spec["placeholders"]
            if not isinstance(placeholders, list):
                raise SpecError(
                    f"{path_prefix}.placeholders",
                    "Placeholders must be a list.",
                )
            if len(placeholders) > 0:
                canonical["placeholders"] = copy.deepcopy(placeholders)

        return canonical

    def read(
        self,
        workspace: Any,
        *,
        keys: Iterable[str] = (),
        ids: Iterable[UUID] = (),
    ) -> dict[str, CurrentResource]:
        key_set = set(keys)
        id_set = set(ids)
        if not key_set and not id_set:
            return {}

        base_qs = PromptTemplate.no_workspace_objects.filter(
            workspace_scope_q(PromptTemplate, workspace),
            organization_id=workspace.organization_id,
            deleted=False,
        )

        by_name: dict[str, list[PromptTemplate]] = {}
        if key_set:
            for tmpl in base_qs.filter(name__in=key_set).order_by("created_at", "id"):
                by_name.setdefault(tmpl.name, []).append(tmpl)

        if id_set:
            seen_ids = {t.id for group in by_name.values() for t in group}
            for tmpl in base_qs.filter(id__in=id_set).order_by("created_at", "id"):
                if tmpl.id not in seen_ids:
                    by_name.setdefault(tmpl.name, []).append(tmpl)

        single_templates = [
            templates[0] for templates in by_name.values() if len(templates) == 1
        ]
        versions_by_template: dict[UUID, list[PromptVersion]] = {}
        if single_templates:
            for ver in PromptVersion.no_workspace_objects.filter(
                original_template_id__in=[t.id for t in single_templates],
                deleted=False,
            ).order_by("-created_at"):
                if ver.original_template_id is not None:
                    versions_by_template.setdefault(
                        ver.original_template_id, []
                    ).append(ver)

        result: dict[str, CurrentResource] = {}
        for name, templates in by_name.items():
            if len(templates) > 1:
                result[name] = CurrentResource(
                    object_id=None,
                    spec=None,
                    hash=None,
                    ambiguous=True,
                    ambiguous_ids=tuple(str(t.id) for t in templates),
                )
                continue

            tmpl = templates[0]
            version = _pick_default_version(versions_by_template.get(tmpl.id, []))
            snapshot = version.prompt_config_snapshot if version is not None else {}
            canonical_spec = _canonicalize_snapshot(
                description=tmpl.description or "",
                snapshot=snapshot,
            )
            result[name] = CurrentResource(
                object_id=tmpl.id,
                spec=canonical_spec,
                hash=canonical_hash(canonical_spec),
                version_id=version.id if version is not None else None,
                version_label=version.template_version if version is not None else None,
            )
        return result

    def read_by_id(self, workspace: Any, object_id: UUID) -> CurrentResource | None:
        tmpl = PromptTemplate.no_workspace_objects.filter(
            workspace_scope_q(PromptTemplate, workspace),
            organization_id=workspace.organization_id,
            id=object_id,
            deleted=False,
        ).first()
        if tmpl is None:
            return None
        version = _select_default_version(tmpl)
        snapshot = version.prompt_config_snapshot if version is not None else {}
        canonical_spec = _canonicalize_snapshot(
            description=tmpl.description or "",
            snapshot=snapshot,
        )
        return CurrentResource(
            object_id=tmpl.id,
            spec=canonical_spec,
            hash=canonical_hash(canonical_spec),
            version_id=version.id if version is not None else None,
            version_label=version.template_version if version is not None else None,
        )

    def describe_change(
        self,
        op: str,
        before_spec: dict[str, Any] | None,
        after_spec: dict[str, Any] | None,
        *,
        drift_note: str | None = None,
    ) -> str:
        if op == "add":
            model = ((after_spec or {}).get("configuration") or {}).get("model", "")
            base = f"New prompt ({model})" if model else "New prompt"
            return f"{drift_note} · {base}" if drift_note else base
        if op == "remove":
            return "Remove prompt from workspace"
        if op == "adopt":
            if (
                before_spec
                and after_spec
                and canonical_hash(before_spec) != canonical_hash(after_spec)
            ):
                reasons = _diff_reasons(before_spec, after_spec)
                detail = ", ".join(reasons) if reasons else "content updated"
                return f"Adopt existing prompt ({detail})"
            return "Adopt existing prompt (no content change)"
        if op == "change":
            reasons = (
                _diff_reasons(before_spec, after_spec)
                if before_spec and after_spec
                else []
            )
            detail = ", ".join(reasons) if reasons else "content updated"
            summary = f"New default version ({detail})"
            return f"{drift_note}; {summary}" if drift_note else summary
        return op

    def _to_prompt_config(self, spec: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {
                "messages": copy.deepcopy(spec["messages"]),
                "configuration": copy.deepcopy(spec["configuration"]),
                "placeholders": copy.deepcopy(spec.get("placeholders", [])),
            }
        ]

    def create(self, ctx: ApplyCtx, key: str, spec: dict[str, Any]) -> UpdateOutcome:
        result = create_prompt_template(
            name=key,
            organization=ctx.organization,
            workspace=ctx.workspace,
            user=ctx.user,
            description=spec.get("description", ""),
            prompt_config=self._to_prompt_config(spec),
            is_draft=False,
            commit_message=f"Applied {ctx.plan_ref}",
        )
        if isinstance(result, ServiceError):
            if result.code == "DUPLICATE_NAME":
                raise ApplyItemError(
                    "name_taken",
                    "A prompt with this name was created while the plan applied.",
                )
            raise ApplyItemError(result.code.lower(), result.message)
        return UpdateOutcome(
            object_id=result["template"].id,
            new_version_id=result["version"].id,
            version_label=result["version"].template_version,
        )

    def update(
        self,
        ctx: ApplyCtx,
        current: CurrentResource,
        spec: dict[str, Any],
    ) -> UpdateOutcome:
        if current.object_id is None:
            raise ApplyItemError("not_found", "Prompt template no longer exists.")

        result = create_prompt_version(
            template_id=current.object_id,
            organization=ctx.organization,
            workspace=ctx.workspace,
            prompt_config=self._to_prompt_config(spec),
            commit_message=f"Applied {ctx.plan_ref}",
            set_default=True,
        )
        if isinstance(result, ServiceError):
            raise ApplyItemError(result.code.lower(), result.message)

        template = result["template"]
        new_description = spec.get("description", "")
        if (template.description or "") != new_description:
            template.description = new_description
            template.save(update_fields=["description", "updated_at"])

        return UpdateOutcome(
            object_id=template.id,
            new_version_id=result["version"].id,
            version_label=result["version"].template_version,
        )

    def remove(self, ctx: ApplyCtx, current: CurrentResource) -> datetime:
        if current.object_id is None:
            raise ApplyItemError("not_found", "Prompt template no longer exists.")
        template = PromptTemplate.no_workspace_objects.filter(
            workspace_scope_q(PromptTemplate, ctx.workspace),
            id=current.object_id,
            organization=ctx.organization,
            deleted=False,
        ).first()
        if template is None:
            raise ApplyItemError("not_found", "Prompt template was already removed.")
        removed_at: datetime = delete_prompt_template(template)
        return removed_at

    def revert(
        self,
        ctx: ApplyCtx,
        object_id: UUID,
        before_version_id: UUID,
        before_spec: dict[str, Any] | None = None,
    ) -> None:
        template = PromptTemplate.no_workspace_objects.filter(
            workspace_scope_q(PromptTemplate, ctx.workspace),
            id=object_id,
            organization=ctx.organization,
            deleted=False,
        ).first()
        if template is None:
            raise ApplyItemError("not_found", "Prompt template no longer exists.")
        try:
            set_default_prompt_version(template=template, version_id=before_version_id)
        except PromptVersion.DoesNotExist as exc:
            raise ApplyItemError(
                "version_not_found",
                "The previous default version no longer exists.",
            ) from exc

        if before_spec is not None:
            restored_description = before_spec.get("description", "")
            if (template.description or "") != restored_description:
                template.description = restored_description
                template.save(update_fields=["description", "updated_at"])

    def restore(
        self,
        ctx: ApplyCtx,
        key: str,
        object_id: UUID,
        removed_at: datetime,
    ) -> None:
        # Refuse if a live prompt in this workspace now owns the name.
        name_conflict = PromptTemplate.no_workspace_objects.filter(
            workspace_scope_q(PromptTemplate, ctx.workspace),
            organization=ctx.organization,
            name=key,
            deleted=False,
        ).exists()
        if name_conflict:
            raise ApplyItemError(
                "name_taken",
                f"A live prompt named '{key}' already exists in this workspace.",
            )

        # QuerySet(model=...) bypasses both soft-delete and thread-local workspace filters.
        qs: QuerySet[PromptTemplate] = QuerySet(model=PromptTemplate)
        template = qs.filter(
            id=object_id,
            organization=ctx.organization,
            deleted=True,
        ).first()
        if template is None:
            raise ApplyItemError(
                "not_found",
                "Removed prompt template can no longer be restored.",
            )

        with transaction.atomic():
            template.deleted = False
            template.deleted_at = None
            template.save(update_fields=["deleted", "deleted_at", "updated_at"])
            version_qs: QuerySet[PromptVersion] = QuerySet(model=PromptVersion)
            version_qs.filter(
                original_template=template,
                deleted=True,
                deleted_at=removed_at,
            ).update(deleted=False, deleted_at=None)

    def undo(
        self,
        op: str,
        *,
        before_version_label: str | None = None,
        content_changed: bool = True,
    ) -> tuple[bool, str]:
        if op == "add":
            return True, "Removes the prompt again"
        if op == "change":
            if before_version_label:
                return (
                    True,
                    f"Sets {before_version_label} back as the default; new version stays in history",
                )
            return (
                True,
                "Sets the previous version back as the default; new version stays in history",
            )
        if op == "remove":
            return True, "Restores the prompt and its versions"
        if op == "adopt":
            if content_changed:
                if before_version_label:
                    return (
                        True,
                        f"Stops managing the prompt and sets {before_version_label} back as the default",
                    )
                return (
                    True,
                    "Stops managing the prompt and restores the previous default version",
                )
            return True, "Stops managing the prompt; leaves it unchanged"
        if op == "revert":
            return True, "Sets the newer version back as the default"
        if op == "restore":
            return True, "Removes the prompt again"
        if op == "release":
            return True, "Re-adopts the prompt on the next plan"
        return False, "Cannot be rolled back"

    def version_exists(self, object_id: UUID, version_id: UUID) -> bool:
        return PromptVersion.no_workspace_objects.filter(
            original_template_id=object_id,
            id=version_id,
            deleted=False,
        ).exists()

    def is_change_reversible(self, change: PlanChange) -> bool:
        if not change.get("reversible", True):
            return False
        op = change["op"]
        if op == "change":
            obj_id = change.get("object_id")
            ver_id = change.get("before_version_id")
            if not obj_id or not ver_id:
                return False
            return self.version_exists(UUID(obj_id), UUID(ver_id))
        if op == "adopt" and change.get("base_hash") != change.get("target_hash"):
            obj_id = change.get("object_id")
            ver_id = change.get("before_version_id")
            if obj_id and ver_id:
                return self.version_exists(UUID(obj_id), UUID(ver_id))
        return True
