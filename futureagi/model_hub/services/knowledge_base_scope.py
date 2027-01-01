"""Resolve knowledge base references inside one organization and workspace.

Every lookup takes an explicit organization and workspace and never reads the
ambient workspace context, so request handlers and background workers apply
the same rule. A workspace can use its own knowledge bases; the organization's
default workspace can also use the organization's knowledge bases saved
without a workspace.
"""

from __future__ import annotations

import json
from typing import TypeVar
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db.models import (
    Case,
    Exists,
    IntegerField,
    Model,
    OuterRef,
    Q,
    QuerySet,
    Value,
    When,
)

from accounts.models.workspace import Workspace
from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import Files, KnowledgeBaseFile
from model_hub.utils.workspace_scope import workspace_filter

_ModelT = TypeVar("_ModelT", bound=Model)


class KnowledgeBaseUnavailable(ValueError):
    """The knowledge base is missing, deleted or not usable from the workspace."""

    def __init__(self):
        super().__init__("Knowledge base not found in this workspace.")


def _reference_id(value):
    value = getattr(value, "pk", value)
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (TypeError, ValueError):
        raise KnowledgeBaseUnavailable() from None


def scope_workspace(organization_id, workspace_id):
    """Return the active workspace a stored record belongs to, or ``None``.

    A record saved without a workspace belongs to its organization's default
    workspace.
    """
    organization_id = getattr(organization_id, "pk", organization_id)
    workspace_id = getattr(workspace_id, "pk", workspace_id)
    if not organization_id:
        return None
    try:
        candidates = Workspace.no_workspace_objects.filter(
            organization_id=organization_id,
            is_active=True,
        )
        if workspace_id:
            candidates = candidates.filter(pk=workspace_id)
        else:
            candidates = candidates.filter(is_default=True)
        return candidates.first()
    except (ValidationError, TypeError, ValueError):
        return None


def knowledge_base_files_for_scope(
    organization_id, workspace_id, *, organization_wide: bool = False
):
    """Return the live knowledge bases usable from a stored scope.

    When ``workspace_id`` is absent and ``organization_wide`` is true (for an
    explicit organization-wide caller such as Falcon with no workspace), every
    live knowledge base of the organization is included. Otherwise a missing
    workspace resolves through the organization's active default workspace.
    """
    org_id = getattr(organization_id, "pk", organization_id)
    ws_id = getattr(workspace_id, "pk", workspace_id)
    if organization_wide and not ws_id:
        if not org_id:
            return KnowledgeBaseFile.no_workspace_objects.none()
        try:
            org_uuid = org_id if isinstance(org_id, UUID) else UUID(str(org_id))
        except (TypeError, ValueError):
            return KnowledgeBaseFile.no_workspace_objects.none()
        return KnowledgeBaseFile.no_workspace_objects.filter(
            organization_id=org_uuid,
            deleted=False,
        )
    workspace = scope_workspace(org_id, ws_id)
    if workspace is None:
        return KnowledgeBaseFile.no_workspace_objects.none()
    return KnowledgeBaseFile.no_workspace_objects.filter(
        workspace_filter(workspace),
        organization_id=workspace.organization_id,
        deleted=False,
    )


def resolve_scoped_knowledge_base(
    kb_id, *, organization_id, workspace_id, organization_wide: bool = False
):
    """Return knowledge base ``kb_id`` if the stored scope can use it.

    Raises ``KnowledgeBaseUnavailable`` otherwise.
    """
    queryset = knowledge_base_files_for_scope(
        organization_id,
        workspace_id,
        organization_wide=organization_wide,
    )
    kb = queryset.filter(pk=_reference_id(kb_id)).first()
    if kb is None:
        raise KnowledgeBaseUnavailable()
    return kb


def shown_knowledge_base_status(kb: KnowledgeBaseFile) -> str:
    """The status to show for ``kb``: one that never got a file is not started.

    Up to v1.68.0 a knowledge base created without files was stored as
    Processing, and no run ever changed that. Only those have neither a file
    nor a size: one that is being filled from a dataset has its cells' size.
    """
    if kb.status == StatusType.PROCESSING.value and not kb.size and not kb.files.all():
        return StatusType.NOT_STARTED.value
    return kb.status


def knowledge_base_has_indexed_content(kb: KnowledgeBaseFile) -> bool:
    """Return True when a knowledge base has at least one indexed file ready for use."""
    active_files = kb.files.filter(deleted=False)
    if active_files.exists():
        return active_files.filter(status=StatusType.COMPLETED.value).exists()
    return kb.status in (
        StatusType.COMPLETED.value,
        StatusType.PARTIAL_COMPLETED.value,
    )


def filter_and_rank_knowledge_base_search(
    queryset: QuerySet[_ModelT],
    search: object,
    *,
    secondary_order: tuple[str, ...] = ("-created_at",),
) -> QuerySet[_ModelT]:
    """Filter a knowledge-base queryset by name search with exact matches first.

    Rank order when ``search`` is non-empty:
    0. Exact case-sensitive name match (``name__exact``)
    1. Exact case-insensitive name match (``name__iexact``)
    2. Remaining substring matches (``name__icontains``)

    Secondary ordering defaults to ``("-created_at",)`` matching ``BaseModel``.
    """
    if not search:
        return queryset
    term = str(search)
    ranked: QuerySet[_ModelT] = (
        queryset.filter(name__icontains=term)
        .annotate(
            _kb_name_match_rank=Case(
                When(name__exact=term, then=Value(0)),
                When(name__iexact=term, then=Value(1)),
                default=Value(2),
                output_field=IntegerField(),
            )
        )
        .order_by("_kb_name_match_rank", *secondary_order)
    )
    return ranked


def with_indexed_content(knowledge_bases):
    """Keep the rows that ``knowledge_base_has_indexed_content`` accepts."""
    active_files = Files.objects.filter(
        knowledge_base_files=OuterRef("pk"), deleted=False
    )
    return knowledge_bases.annotate(
        _has_files=Exists(active_files),
        _has_indexed_file=Exists(
            active_files.filter(status=StatusType.COMPLETED.value)
        ),
    ).filter(
        Q(_has_indexed_file=True)
        | Q(
            _has_files=False,
            status__in=[
                StatusType.COMPLETED.value,
                StatusType.PARTIAL_COMPLETED.value,
            ],
        )
    )


def resolve_request_knowledge_base(kb_id, request):
    """Return knowledge base ``kb_id`` if the request's workspace can use it.

    The workspace must be an active workspace of the request's organization.
    A request without a workspace falls back to the organization's default
    workspace, matching ``scope_workspace`` for stored records. Raises
    ``KnowledgeBaseUnavailable`` otherwise.
    """
    organization = getattr(request, "organization", None) or getattr(
        getattr(request, "user", None), "organization", None
    )
    if organization is None:
        raise KnowledgeBaseUnavailable()
    workspace = getattr(request, "workspace", None)
    return resolve_scoped_knowledge_base(
        kb_id,
        organization_id=organization.pk,
        workspace_id=workspace.pk if workspace is not None else None,
    )


_KB_SINGLE_KEYS = ("kb_id", "knowledge_base_id")
_KB_LIST_KEYS = ("knowledge_bases",)
_KB_NESTED_KEYS = ("params", "run_config", "config")


def _entity_id(value: object) -> object:
    pk: object = getattr(value, "pk", None)
    if pk is not None:
        return pk
    return getattr(value, "id", value)


def _extract_kb_list_entries(value: object) -> list[object]:
    if value is None or value == "" or value == [] or value == {}:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        dict_entries: list[object] = []
        for key, enabled in value.items():
            if enabled:
                dict_entries.append(key)
        return dict_entries
    if isinstance(value, list | tuple | set):
        entries: list[object] = []
        for item in value:
            if item is None or item == "":
                continue
            if isinstance(item, dict):
                candidate = item.get("id") or item.get("kb_id")
                if candidate is None:
                    candidate = item.get("knowledge_base_id")
                entries.append(candidate if candidate is not None else item)
            else:
                entries.append(item)
        return entries
    return [value]


def _input_uuid(value: object) -> UUID | None:
    if isinstance(value, UUID):
        return value
    if not isinstance(value, str):
        return None
    if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
        value = value[1:-1]
    try:
        return UUID(value)
    except ValueError:
        return None


def _uuid_input_refs(value: object) -> list[UUID]:
    """The ids the deterministic evaluator reads as knowledge bases in one input.

    The same rule as ``detect_input_type``: an id on its own, or a list (native
    or JSON) of nothing but ids. An id inside other data, such as a message or
    a retrieved document, is part of the text to judge.
    """
    ref = _input_uuid(value)
    if ref is not None:
        return [ref]
    if isinstance(value, str) and value.strip().startswith("["):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return []
    if not isinstance(value, list):
        return []
    refs = [item_ref for item in value if (item_ref := _input_uuid(item)) is not None]
    return refs if len(refs) == len(value) else []


def extract_requested_knowledge_base_ids(
    config: object = None,
    *,
    kb_id: object = None,
    inputs: object = None,
    input_data_types: object = None,
    detect_uuid_inputs: bool = False,
    batched_inputs: bool = False,
) -> list[object]:
    """Collect every knowledge base identifier referenced in a run payload.

    With ``batched_inputs``, each element of a list input is one run's value.
    """
    refs: list[object] = []
    if kb_id is not None and kb_id != "":
        refs.append(kb_id)

    seen_containers: set[int] = set()

    def _walk_config(container: object, depth: int = 0) -> None:
        if not isinstance(container, dict) or depth > 4:
            return
        container_id = id(container)
        if container_id in seen_containers:
            return
        seen_containers.add(container_id)

        for key in _KB_SINGLE_KEYS:
            if key in container:
                val = container[key]
                if val is not None and val != "":
                    refs.append(val)

        for key in _KB_LIST_KEYS:
            if key in container:
                refs.extend(_extract_kb_list_entries(container[key]))

        for nested_key in _KB_NESTED_KEYS:
            nested = container.get(nested_key)
            if isinstance(nested, dict):
                _walk_config(nested, depth + 1)

    _walk_config(config)

    if isinstance(input_data_types, dict) and isinstance(inputs, dict):
        for field_name, modality in input_data_types.items():
            if not isinstance(modality, str):
                continue
            if modality.strip().lower() != "knowledge_base":
                continue
            val = inputs.get(field_name)
            if val is None or val == "":
                continue
            if isinstance(val, list | tuple | set):
                for item in val:
                    if item is not None and item != "":
                        refs.append(item)
            else:
                refs.append(val)

    if detect_uuid_inputs and isinstance(inputs, dict):
        for value in inputs.values():
            batched = batched_inputs and isinstance(value, list)
            for item in value if batched else [value]:
                refs.extend(_uuid_input_refs(item))

    return refs


def validate_scoped_knowledge_bases(
    config: object = None,
    *,
    organization_id: object,
    workspace_id: object,
    kb_id: object = None,
    inputs: object = None,
    input_data_types: object = None,
    detect_uuid_inputs: bool = False,
    batched_inputs: bool = False,
    require_workspace: bool = False,
) -> list[KnowledgeBaseFile]:
    """Verify every requested KB is live and usable from the given scope.

    Raises ``KnowledgeBaseUnavailable`` if any referenced KB is missing,
    deleted, invalid, or outside the organization/workspace scope. When
    ``require_workspace`` is True, a missing workspace rejects any KB reference.
    """
    refs = extract_requested_knowledge_base_ids(
        config,
        kb_id=kb_id,
        inputs=inputs,
        input_data_types=input_data_types,
        detect_uuid_inputs=detect_uuid_inputs,
        batched_inputs=batched_inputs,
    )
    if not refs:
        return []

    org_id = _entity_id(organization_id)
    ws_id = _entity_id(workspace_id)
    if not org_id or (require_workspace and not ws_id):
        raise KnowledgeBaseUnavailable()

    resolved: list[KnowledgeBaseFile] = []
    for ref in refs:
        resolved.append(
            resolve_scoped_knowledge_base(
                ref,
                organization_id=org_id,
                workspace_id=ws_id,
            )
        )
    return resolved
