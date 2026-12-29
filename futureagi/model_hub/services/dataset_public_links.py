"""Public read-only dataset links on the existing share-token transport.

SharedLink owns the token, lifetime and tenancy; DatasetPublicLink owns the
dataset options and, for a frozen link, the rows as they were when it was
made. The workspace sharing policy is read live on every create and open.
"""

import json
import re
import uuid
from copy import deepcopy
from datetime import timedelta
from functools import wraps
from typing import Any

from django.db import transaction
from django.utils import timezone
from rest_framework.response import Response

from accounts.models.audit_log import AuditAction
from model_hub.models.dataset_share import DatasetPublicLink
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.serializers.dataset_share import (
    DatasetPublicLinkInputSerializer,
    DatasetPublicLinkSerializer,
)
from model_hub.services import dataset_share as sharing
from model_hub.services.dataset_version_save import FORMAT as SAVED_TABLE_FORMAT
from model_hub.utils.workspace_scope import legacy_dataset_filter
from tfc.utils.api_contracts import validated_api_request
from tracer.models.shared_link import SharedLink

PAGE_SIZE = 50


def _scope(request, dataset_id):
    from rest_framework import serializers

    from model_hub.views.dataset_share import _dataset

    try:
        dataset_id = serializers.UUIDField().run_validation(dataset_id)
    except serializers.ValidationError:
        sharing.fail(404, "Dataset not found")
    dataset = _dataset(request, dataset_id)
    access = sharing.access_view(request, dataset)
    sharing.require_permission(access, "view")
    return dataset, sharing.effective_workspace(request, dataset)


def _latest(dataset):
    """The newest version a person saved.

    Never a deleted version, nor a capture an experiment run made from the
    live rows (its stored metadata has a "capture" key).
    """
    return (
        DatasetVersion.no_workspace_objects.filter(dataset=dataset, deleted=False)
        .exclude(metadata__has_key="capture")
        .order_by("-created_at", "-pk")
        .first()
    )


def _reviewers():
    """Per-link pseudonyms: a public payload never names a workspace member."""
    seen: dict[str, str] = {}

    def label(key):
        if key is None:
            return None
        return seen.setdefault(str(key), f"Reviewer {len(seen) + 1}")

    return label


_REVIEWER_LABEL = re.compile(r"Reviewer ([1-9][0-9]*)")


def _reviewer_number(by):
    match = _REVIEWER_LABEL.fullmatch(by) if isinstance(by, str) else None
    return int(match.group(1)) if match else None


def _pseudonymize(data):
    """Relabel any stored feedback author that is not already "Reviewer N".

    Each existing label keeps its number; any other stored value takes the
    lowest number no label in the payload uses.
    """
    entries = [
        entry
        for rows in ((data.get("feedback") or {}).get("by_row") or {}).values()
        for entry in rows
        if isinstance(entry, dict) and "by" in entry
    ]
    taken = {_reviewer_number(entry["by"]) for entry in entries} - {None}
    names, number = {}, 1
    for entry in entries:
        by = entry["by"]
        if by is None or _reviewer_number(by) is not None:
            continue
        if str(by) not in names:
            while number in taken:
                number += 1
            taken.add(number)
            names[str(by)] = f"Reviewer {number}"
        entry["by"] = names[str(by)]
    return data


def _uuid(text):
    try:
        return uuid.UUID(str(text))
    except (TypeError, ValueError):
        return None


def _still_public(data):
    """A frozen link's stored rows, only while their version is still public.

    Every read re-checks the stored copy: a version that was deleted, or that
    is an experiment capture, is never served.
    """
    version_id = _uuid((data.get("version") or {}).get("id"))
    version = (
        DatasetVersion.no_workspace_objects.filter(pk=version_id, deleted=False)
        .exclude(metadata__has_key="capture")
        .first()
        if version_id
        else None
    )
    if version is None:
        sharing.fail(404, "This link was turned off or never existed.")
    # Experiment results are not shared by these links.
    data.pop("experiments", None)
    return data


def _feedback(dataset, items):
    from model_hub.models.annotation_queues import ItemAnnotation
    from model_hub.models.score import Score

    legacy = {
        item.legacy_row_id: str(item.example_id) for item in items if item.legacy_row_id
    }
    by_row: dict[str, list[dict[str, Any]]] = {}
    seen = set()
    reviewer = _reviewers()

    def entry_for(entry):
        return {
            "label": entry.label.name,
            "value": entry.value,
            "notes": entry.notes,
            "by": reviewer(entry.annotator_id if entry.annotator else None),
        }

    for entry in Score.no_workspace_objects.filter(
        organization_id=dataset.organization_id,
        dataset_row_id__in=legacy,
        dataset_row__dataset=dataset,
        score_source="human",
    ).select_related("annotator", "label"):
        seen.add(
            (
                entry.dataset_row_id,
                entry.label_id,
                entry.annotator_id,
                entry.queue_item_id,
            )
        )
        by_row.setdefault(legacy[entry.dataset_row_id], []).append(entry_for(entry))
    annotations = ItemAnnotation.no_workspace_objects.filter(
        organization_id=dataset.organization_id,
        queue_item__dataset_row_id__in=legacy,
        queue_item__dataset_row__dataset=dataset,
        queue_item__deleted=False,
        score_source="human",
    ).select_related("queue_item", "annotator", "label")
    for annotation in annotations:
        row_id = annotation.queue_item.dataset_row_id
        key = (
            row_id,
            annotation.label_id,
            annotation.annotator_id,
            annotation.queue_item_id,
        )
        if key in seen:
            continue
        by_row.setdefault(legacy[row_id], []).append(entry_for(annotation))
    return {"by_row": by_row}


def _search_text(value):
    if value is None:
        return ""
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False)
    return value.casefold()


def _saved_order(item):
    order = item.metadata.get("order")
    return (
        order if type(order) is int else 0,
        str(item.metadata.get("row_id") or item.example_id),
    )


def _saved_table(definitions, items):
    """Columns, items and row values of a version that froze the dataset's table.

    Values are stored under "values", keyed by column id; the names, types and
    order live in the version's metadata. Archived rows are left out, as they
    are in the dataset grid and the version table.
    """
    columns = [
        {
            "id": str(column["id"]),
            "name": str(column.get("name") or column["id"]),
            "data_type": str(column.get("data_type") or "text"),
        }
        for column in (definitions if isinstance(definitions, list) else [])
        if isinstance(column, dict) and column.get("id")
    ]
    kept = []
    for item in items:
        state = item.metadata.get("metadata") or {}
        # A row whose status cannot be read is not published either.
        if not isinstance(state, dict) or state.get("status") == "archived":
            continue
        kept.append(item)
    kept.sort(key=_saved_order)
    table = []
    for item in kept:
        saved = item.input.get("values") if isinstance(item.input, dict) else None
        saved = saved if isinstance(saved, dict) else {}
        table.append({c["id"]: saved[c["id"]] for c in columns if c["id"] in saved})
    return columns, kept, table


def _plain_table(dataset, items):
    """Columns, items and row values of a version made from a list of items.

    These items do not record a row's status, so a row that is archived in the
    dataset now is left out.
    """
    archived = set(
        Row.all_objects.filter(
            dataset=dataset,
            pk__in=[item.legacy_row_id for item in items if item.legacy_row_id],
            metadata__status="archived",
        ).values_list("pk", flat=True)
    )
    items = [item for item in items if item.legacy_row_id not in archived]
    keys: list[str] = []
    table = []
    for item in items:
        values = item.input if isinstance(item.input, dict) else {"input": item.input}
        values = {**values, "expected": item.expected}
        keys.extend(k for k in values if k not in keys)
        table.append(values)
    return [{"id": k, "name": k, "data_type": "text"} for k in keys], items, table


def _snapshot(dataset, version, include):
    items = list(
        DatasetVersionItem.no_workspace_objects.filter(
            dataset_version=version,
        ).order_by("created_at", "pk")
    )
    meta = version.metadata if isinstance(version.metadata, dict) else {}
    if meta.get("snapshot_format") == SAVED_TABLE_FORMAT:
        columns, items, table = _saved_table(meta.get("columns"), items)
    else:
        columns, items, table = _plain_table(dataset, items)
    rows = [
        {"row_id": str(item.example_id), "n": n, "values": values}
        for n, (item, values) in enumerate(zip(items, table, strict=True), 1)
    ]
    number = DatasetVersion.no_workspace_objects.filter(
        dataset=dataset,
        created_at__lte=version.created_at,
    ).count()
    data = {
        "name": dataset.name,
        "version": {"id": str(version.pk), "number": number, "tags": version.tag_names},
        "columns": columns,
        "rows": {"items": rows},
    }
    if include["feedback"]:
        data["feedback"] = _feedback(dataset, items)
    return data


def wire(link, record, policy, *, show_token=True):
    payload = record.payload
    expires = min(link.expires_at, link.created_at + timedelta(days=policy["max_days"]))
    state = (
        "revoked"
        if not link.is_active
        else "expired"
        if expires <= timezone.now()
        else "active"
    )
    result = {
        "id": str(link.pk),
        "resource_type": "dataset",
        "resource_id": link.resource_id,
        "dataset_name": record.dataset.name,
        "access_type": "public",
        "expires_at": expires.isoformat(),
        "expires_in_days": payload["expires_in_days"],
        "version": payload["version"],
        "version_id": payload["version_info"]["id"],
        "version_number": payload["version_info"]["number"],
        "version_tags": payload["version_info"]["tags"],
        "include": payload["include"],
        "created_by": sharing.person(link.created_by),
        "created_at": link.created_at.isoformat(),
        "revoked_at": payload.get("revoked_at"),
        "revoked_by": payload.get("revoked_by"),
        "views": payload.get("views", 0),
        "last_opened_at": payload.get("last_opened_at"),
        "state": state,
        "opens": state == "active" and policy["public_links"],
    }
    if expires != link.expires_at:
        result["expires_at_requested"] = link.expires_at.isoformat()
    if show_token:
        result.update(token=link.token, url_path=f"/shared/{link.token}")
    return DatasetPublicLinkSerializer(result).data


def legacy_wire(link, dataset, policy):
    """A public link created before versioning: never opens, reissuable once."""
    cap = link.created_at + timedelta(days=policy["max_days"])
    expires = cap if link.expires_at is None else min(link.expires_at, cap)
    expires_in_days = max(1, (expires - link.created_at).days or 1)
    state = (
        "revoked"
        if not link.is_active
        else "expired"
        if expires <= timezone.now()
        else "active"
    )
    revoked_at = None
    if not link.is_active:
        revoked_ts = getattr(link, "updated_at", None) or link.created_at
        revoked_at = revoked_ts.isoformat() if revoked_ts else None
    return {
        "id": str(link.pk),
        "resource_type": "dataset",
        "resource_id": link.resource_id,
        "dataset_name": dataset.name,
        "access_type": "public",
        "expires_at": expires.isoformat(),
        "expires_in_days": expires_in_days,
        "version": None,
        "version_id": None,
        "version_number": None,
        "version_tags": [],
        "include": {"rows": True, "experiments": False, "feedback": False},
        "created_by": sharing.person(link.created_by),
        "created_at": link.created_at.isoformat(),
        "revoked_at": revoked_at,
        "views": 0,
        "url_path": "",
        "state": state,
        "opens": False,
        "legacy": True,
        "reissuable": bool(link.is_active),
    }


def route_dataset_create(handler):
    """Send dataset link creation to its strict schema before generic validation."""

    @wraps(handler)
    def wrapped(self, request, *args, **kwargs):
        if isinstance(request.data, dict) and (
            request.data.get("resource_type") == "dataset"
        ):
            return create(request)
        return handler(self, request, *args, **kwargs)

    return wrapped


@sharing.respond_to_refusal
@validated_api_request(
    request_serializer=DatasetPublicLinkInputSerializer,
    validation_error_response=sharing.validation_error,
    document=False,
)
@transaction.atomic
def create(request):
    data = request.validated_data
    dataset, workspace = _scope(request, data["resource_id"])
    if not sharing.admin(request, workspace):
        sharing.fail(403, "Only workspace admins can create public links.")
    policy = sharing.policy_view(request, workspace)
    if not policy["public_links"]:
        sharing.fail(403, f"Public links are off for {workspace.name}.")
    if data["expires_in_days"] > policy["max_days"]:
        sharing.fail(
            400, f"Links can last 1 to {policy['max_days']} days in {workspace.name}."
        )
    if data["include"].get("experiments"):
        sharing.fail(400, "Experiment results cannot be shared in a public link yet.")
    return Response(
        {"status": True, "result": _issue(request, dataset, workspace, policy, data)},
        status=201,
    )


def _issue(request, dataset, workspace, policy, data):
    version = _latest(dataset)
    if version is None:
        sharing.fail(400, "Save a version before sharing this dataset.")
    snapshot = _snapshot(dataset, version, data["include"])
    link = SharedLink.no_workspace_objects.create(
        resource_type="dataset",
        resource_id=str(dataset.pk),
        access_type="public",
        organization=workspace.organization,
        workspace=workspace,
        created_by=request.user,
        expires_at=timezone.now() + timedelta(days=data["expires_in_days"]),
    )
    record = DatasetPublicLink.objects.create(
        link_id=link.pk,
        dataset=dataset,
        payload={
            "version": data["version"],
            "include": data["include"],
            "expires_in_days": data["expires_in_days"],
            "version_info": snapshot["version"],
            "snapshot": snapshot if data["version"] == "frozen" else None,
        },
    )
    sharing.audit(
        request,
        workspace,
        AuditAction.DATASET_SHARE_LINK_CREATED,
        dataset.pk,
        {"link_id": str(link.pk), "include": data["include"]},
    )
    return wire(link, record, policy)


@sharing.respond_to_refusal
def listing(request):
    dataset, workspace = _scope(request, request.query_params.get("resource_id"))
    policy = sharing.policy_view(request, workspace)
    records = {r.link_id: r for r in DatasetPublicLink.objects.filter(dataset=dataset)}
    links = (
        SharedLink.no_workspace_objects.filter(
            pk__in=records,
            organization=workspace.organization,
            workspace=workspace,
            resource_type="dataset",
            deleted=False,
        )
        .select_related("created_by")
        .order_by("-is_active", "-created_at")
    )
    result = [
        wire(link, records[link.pk], policy, show_token=policy["can_edit"])
        for link in links
    ]
    if policy["can_edit"]:
        result += [
            legacy_wire(link, dataset, policy)
            for link in SharedLink.no_workspace_objects.filter(
                organization=workspace.organization,
                workspace=workspace,
                resource_type="dataset",
                resource_id=str(dataset.pk),
                access_type="public",
                deleted=False,
            )
            .exclude(pk__in=records)
            .select_related("created_by")
            .order_by("-is_active", "-created_at")
        ]
    return Response({"status": True, "result": result})


@sharing.respond_to_refusal
def reissue(request, link):
    """Replace a public dataset link made before versioning with a current one."""
    from model_hub.services import dataset_public_link
    from tracer.models.shared_link import AccessType, ResourceType
    from tracer.serializers.shared_link import SharedLinkDetailSerializer

    dataset, workspace = _scope(request, link.resource_id)
    if not sharing.admin(request, workspace) or not request.user.can_write_to_workspace(
        workspace
    ):
        sharing.fail(403, "Only workspace admins can create public links.")
    if link.workspace_id != workspace.pk:
        sharing.fail(404, "Dataset link not found")
    if link.access_type != AccessType.PUBLIC:
        sharing.fail(400, "Only public links made before versioning can be reissued.")
    existing_payload = (
        DatasetPublicLink.objects.filter(link_id=link.pk)
        .values_list("payload", flat=True)
        .first()
    )
    if dataset_public_link.has_chosen_columns(existing_payload):
        sharing.fail(400, "Only links made before versioning can be reissued.")
    if link.deleted or not link.is_active or link.revoked_at is not None:
        sharing.fail(409, "This link was already turned off or reissued.")
    policy = sharing.policy_view(request, workspace)
    if not policy["public_links"]:
        sharing.fail(403, f"Public links are off for {workspace.name}.")
    chosen = [
        str(column.pk) for column in dataset_public_link._visible_columns(dataset)
    ]
    if len(chosen) > dataset_public_link.MAX_COLUMNS:
        sharing.fail(
            400,
            f"A public link shows at most {dataset_public_link.MAX_COLUMNS} columns. "
            "Choose fewer.",
        )
    days = policy["default_expiry_days"]
    now = timezone.now()
    with transaction.atomic():
        # Lock the dataset first (matching create's lock order) so concurrent
        # create/reissue requests cannot both create an active public link.
        locked_dataset = (
            Dataset.no_workspace_objects.select_for_update(of=("self",), no_key=True)
            .filter(pk=dataset.pk, deleted=False)
            .first()
        )
        if locked_dataset is None:
            sharing.fail(404, "Dataset not found")
        link = (
            SharedLink.no_workspace_objects.select_for_update(of=("self",))
            .filter(pk=link.pk)
            .first()
        )
        if link is None:
            sharing.fail(404, "Dataset link not found")
        locked_payload = (
            DatasetPublicLink.objects.filter(link_id=link.pk)
            .values_list("payload", flat=True)
            .first()
        )
        if dataset_public_link.has_chosen_columns(locked_payload):
            sharing.fail(400, "Only links made before versioning can be reissued.")
        if link.deleted or not link.is_active or link.revoked_at is not None:
            sharing.fail(409, "This link was already turned off or reissued.")
        policy_obj = dataset_public_link._policy(workspace.pk)
        if dataset_public_link._has_open_current_link(locked_dataset, policy_obj, now):
            sharing.fail(
                409, "This dataset already has a public link. Turn it off first."
            )
        new_link = SharedLink.no_workspace_objects.create(
            resource_type=ResourceType.DATASET.value,
            resource_id=str(dataset.pk),
            access_type=AccessType.PUBLIC,
            expires_at=now + timedelta(days=days),
            created_by=request.user,
            organization=workspace.organization,
            workspace=workspace,
        )
        DatasetPublicLink.objects.create(
            link_id=new_link.pk,
            dataset=dataset,
            payload={
                "expires_in_days": days,
                "column_ids": chosen,
                "views": 0,
                "last_opened_at": None,
            },
        )
        link.is_active = False
        link.revoked_at = now
        link.save(update_fields=["is_active", "revoked_at"])
        sharing.audit(
            request,
            workspace,
            AuditAction.DATASET_PUBLIC_LINK_CREATED,
            dataset.pk,
            {
                "link_id": str(new_link.pk),
                "expires_at": new_link.expires_at.isoformat(),  # type: ignore[union-attr]
                "column_ids": chosen,
            },
        )
        sharing.audit(
            request,
            workspace,
            AuditAction.DATASET_PUBLIC_LINK_REVOKED,
            dataset.pk,
            {"link_id": str(link.pk), "reissued_as": str(new_link.pk)},
        )
    data = SharedLinkDetailSerializer(new_link, context={"request": request}).data
    result = {
        **data,
        **dataset_public_link.describe([new_link]).get(str(new_link.pk), {}),
    }
    return Response({"status": True, "result": result}, status=201)


@sharing.respond_to_refusal
@transaction.atomic
def revoke(request, link):
    dataset, workspace = _scope(request, link.resource_id)
    if not sharing.admin(request, workspace):
        sharing.fail(403, "Only workspace admins can turn public links off.")
    if link.workspace_id != workspace.pk:
        sharing.fail(404, "Dataset link not found")
    record = (
        DatasetPublicLink.objects.select_for_update().filter(link_id=link.pk).first()
    )
    if record is None:
        sharing.fail(404, "Dataset link not found")
    if not record.payload.get("revoked_at"):
        record.payload.update(
            revoked_at=timezone.now().isoformat(),
            revoked_by=sharing.person(request.user),
        )
        record.payload.pop("snapshot", None)
        record.save(update_fields=["payload"])
        link.is_active = False
        link.save(update_fields=["is_active"])
        sharing.audit(
            request,
            workspace,
            AuditAction.DATASET_SHARE_LINK_REVOKED,
            dataset.pk,
            {"link_id": str(link.pk)},
        )
    return Response(
        {
            "status": True,
            "result": wire(link, record, sharing.policy_view(request, workspace)),
        }
    )


@sharing.respond_to_refusal
@transaction.atomic
def resolve(request, link):
    """The read-only public view of a dataset link; no account needed."""
    from model_hub.models.dataset_share import WorkspaceSharingPolicy

    # Lock only the link record: the workspace filter can join the dataset's
    # workspace as the nullable side of an outer join.
    record = (
        DatasetPublicLink.objects.select_for_update(of=("self",))
        .filter(
            link_id=link.pk,
            dataset_id=link.resource_id,
            dataset__deleted=False,
            dataset__organization_id=link.organization_id,
        )
        .filter(legacy_dataset_filter(link.workspace, "dataset__workspace"))
        .first()
    )
    if (
        not record
        or link.access_type != "public"
        or not link.is_active
        or record.payload.get("revoked_at")
        or not link.workspace
        or link.workspace.deleted
        or not link.workspace.is_active
        or link.workspace.organization_id != link.organization_id
    ):
        sharing.fail(404, "This link was turned off or never existed.")
    policy = (
        WorkspaceSharingPolicy.objects.using("default")
        .filter(workspace=link.workspace)
        .first()
    )
    if not policy or not policy.public_links:
        sharing.fail(
            403, "Public links are turned off for the workspace that shared this."
        )
    until = min(link.expires_at, link.created_at + timedelta(days=policy.max_days))
    if until <= timezone.now():
        sharing.fail(410, "This link has expired.")
    if record.payload["version"] == "latest":
        version = _latest(record.dataset)
        if version is None:
            sharing.fail(404, "This link was turned off or never existed.")
        data = _snapshot(record.dataset, version, record.payload["include"])
    else:
        data = _still_public(_pseudonymize(deepcopy(record.payload["snapshot"])))
    try:
        page = max(1, int(request.query_params.get("page", 1)))
    except (ValueError, TypeError):
        sharing.fail(400, "Invalid page.")
    search = request.query_params.get("search", "").casefold()
    # Search the cell values only: the keys are column ids, not shown to a reader.
    rows = [
        r
        for r in data["rows"]["items"]
        if not search
        or any(search in _search_text(value) for value in r["values"].values())
    ]
    data["rows"] = {
        "items": rows[(page - 1) * PAGE_SIZE : page * PAGE_SIZE],
        "page": page,
        "page_size": PAGE_SIZE,
        "total": len(rows),
    }
    data.update(shared_by=sharing.person(link.created_by), expires_at=until.isoformat())
    if "page" not in request.query_params:
        record.payload["views"] = record.payload.get("views", 0) + 1
        record.payload["last_opened_at"] = timezone.now().isoformat()
        record.save(update_fields=["payload"])
    return Response(
        {
            "resource_type": "dataset",
            "resource_id": link.resource_id,
            "access_type": "public",
            "data": data,
        }
    )
