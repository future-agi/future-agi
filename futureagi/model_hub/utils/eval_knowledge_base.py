"""Validate knowledge base references carried in stored evaluation configs.

Every lookup uses explicit organization and workspace arguments and never reads
the ambient workspace context, matching ``model_hub.services.knowledge_base_scope``.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any
from uuid import UUID

from model_hub.models.develop_dataset import KnowledgeBaseFile
from model_hub.services.knowledge_base_scope import (
    KnowledgeBaseUnavailable,
    scope_workspace,
)
from model_hub.utils.workspace_scope import workspace_filter

_KB_SINGLE_KEYS = ("kb_id", "knowledge_base_id")
_KB_LIST_KEYS = ("knowledge_bases",)
_KB_NESTED_KEYS = ("params", "run_config", "config")
_KB_ITEM_ID_KEYS = ("id", "kb_id", "knowledge_base_id")


def _parse_kb_uuid(value: Any) -> UUID:
    value = getattr(value, "pk", value)
    if isinstance(value, bool):
        raise KnowledgeBaseUnavailable()
    if isinstance(value, UUID):
        return value
    if not isinstance(value, str):
        raise KnowledgeBaseUnavailable()
    text = value.strip()
    if not text:
        raise KnowledgeBaseUnavailable()
    try:
        return UUID(text)
    except (TypeError, ValueError):
        raise KnowledgeBaseUnavailable() from None


def _is_empty_kb_value(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, set, dict)):
        return len(value) == 0
    return False


def _collect_kb_items(raw: Any, collected: list[Any], *, allow_list: bool) -> None:
    if _is_empty_kb_value(raw):
        return
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped.startswith(("[", "{")):
            try:
                parsed = json.loads(stripped)
            except (TypeError, ValueError):
                collected.append(raw)
                return
            _collect_kb_items(parsed, collected, allow_list=True)
            return
        collected.append(stripped)
        return
    if isinstance(raw, Mapping):
        matched = False
        for key in _KB_ITEM_ID_KEYS:
            if key in raw and not _is_empty_kb_value(raw[key]):
                matched = True
                _collect_kb_items(raw[key], collected, allow_list=False)
        if not matched:
            collected.append(raw)
        return
    if allow_list and isinstance(raw, (list, tuple, set)):
        for entry in raw:
            if _is_empty_kb_value(entry):
                continue
            _collect_kb_items(entry, collected, allow_list=True)
        return
    collected.append(raw)


def extract_config_knowledge_base_ids(config: Any) -> list[Any]:
    """Return every knowledge base reference found in a stored config mapping."""
    if not isinstance(config, Mapping):
        return []
    collected: list[Any] = []
    stack: list[Mapping[str, Any]] = [config]
    seen: set[int] = set()
    while stack:
        current = stack.pop()
        obj_id = id(current)
        if obj_id in seen:
            continue
        seen.add(obj_id)
        for key in _KB_SINGLE_KEYS:
            if key in current:
                _collect_kb_items(current[key], collected, allow_list=False)
        for key in _KB_LIST_KEYS:
            if key in current:
                _collect_kb_items(current[key], collected, allow_list=True)
        for nested_key in _KB_NESTED_KEYS:
            nested = current.get(nested_key)
            if isinstance(nested, Mapping):
                stack.append(nested)
    return collected


def _scoped_kb_queryset(organization: Any, workspace: Any) -> Any:
    organization_id = getattr(organization, "pk", organization)
    workspace_id = getattr(workspace, "pk", workspace)
    if not organization_id:
        return KnowledgeBaseFile.no_workspace_objects.none()
    resolved_workspace = scope_workspace(organization_id, workspace_id)
    if resolved_workspace is not None:
        return KnowledgeBaseFile.no_workspace_objects.filter(
            workspace_filter(resolved_workspace),
            organization_id=resolved_workspace.organization_id,
            deleted=False,
        )
    if workspace_id:
        return KnowledgeBaseFile.no_workspace_objects.none()
    return KnowledgeBaseFile.no_workspace_objects.filter(
        organization_id=organization_id,
        workspace__isnull=True,
        deleted=False,
    )


def resolve_eval_knowledge_base(
    kb_id: Any, *, organization: Any, workspace: Any
) -> KnowledgeBaseFile:
    """Return the live ``KnowledgeBaseFile`` usable in ``(organization, workspace)``."""
    parsed = _parse_kb_uuid(kb_id)
    kb = _scoped_kb_queryset(organization, workspace).filter(pk=parsed).first()
    if not isinstance(kb, KnowledgeBaseFile):
        raise KnowledgeBaseUnavailable()
    return kb


def validate_eval_knowledge_base_ids(
    kb_ids: Iterable[Any], *, organization: Any, workspace: Any
) -> dict[UUID, KnowledgeBaseFile]:
    """Validate every non-empty KB id against ``(organization, workspace)``."""
    candidates: list[Any] = []
    for raw in kb_ids:
        _collect_kb_items(raw, candidates, allow_list=True)
    if not candidates:
        return {}
    unique_ids: list[UUID] = []
    seen: set[UUID] = set()
    for candidate in candidates:
        parsed = _parse_kb_uuid(candidate)
        if parsed not in seen:
            seen.add(parsed)
            unique_ids.append(parsed)
    found: dict[UUID, KnowledgeBaseFile] = {
        kb.pk: kb
        for kb in _scoped_kb_queryset(organization, workspace).filter(pk__in=unique_ids)
    }
    if len(found) != len(unique_ids):
        raise KnowledgeBaseUnavailable()
    return found


def validate_eval_config_knowledge_bases(
    config: Any, *, organization: Any, workspace: Any
) -> dict[UUID, KnowledgeBaseFile]:
    """Validate every knowledge base reference nested inside a stored config."""
    candidates = extract_config_knowledge_base_ids(config)
    if not candidates:
        return {}
    return validate_eval_knowledge_base_ids(
        candidates, organization=organization, workspace=workspace
    )


def validate_eval_configs_knowledge_bases(
    evaluations_config: Iterable[Any] | None, *, organization: Any, workspace: Any
) -> dict[UUID, KnowledgeBaseFile]:
    """Validate every KB reference across a list of evaluation config entries."""
    if not evaluations_config:
        return {}
    candidates: list[Any] = []
    for entry in evaluations_config:
        candidates.extend(extract_config_knowledge_base_ids(entry))
    if not candidates:
        return {}
    return validate_eval_knowledge_base_ids(
        candidates, organization=organization, workspace=workspace
    )
