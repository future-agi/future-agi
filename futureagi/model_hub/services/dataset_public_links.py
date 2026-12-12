"""Dataset payloads on the existing share-token transport; policy is always live."""

import re
import uuid
from copy import deepcopy
from datetime import timedelta
from functools import wraps

from django.db import transaction
from django.utils import timezone
from rest_framework.response import Response

from model_hub.models.dataset_share import DatasetPublicLink
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.serializers.dataset_share import (
    DatasetPublicLinkInputSerializer,
    DatasetPublicLinkSerializer,
)
from model_hub.services import dataset_share as sharing
from model_hub.utils.workspace_scope import legacy_dataset_filter
from tfc.utils.api_contracts import validated_api_request
from tracer.models.shared_link import SharedLink

try:
    from tracer.serializers.shared_link import SharedLinkMutationResponseSerializer
except ImportError:
    from model_hub._compat.ext_symbols import SharedLinkMutationResponseSerializer


def _scope(request, dataset_id):
    from rest_framework import serializers

    from model_hub.views.dataset_share import _dataset

    dataset_id = serializers.UUIDField().run_validation(dataset_id)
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
        .order_by(
            "-created_at",
            "-pk",
        )
        .first()
    )


def _reviewers():
    """Per-link pseudonyms: a public payload never names a workspace member."""
    seen = {}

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
    """Relabel feedback authors in a payload frozen before pseudonyms.

    A payload may already hold "Reviewer N" labels. Each keeps its number, so
    a relabel never renumbers them; a stored name takes the lowest number no
    label in the payload uses.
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
    """A frozen link's stored projection, minus what is no longer public.

    A frozen link stores its projection when it is made, so one made before
    the public-results checks may hold the rows of a capture version, the
    outputs of a legacy experiment not bound to the version, or a quick test.
    Every read re-checks the stored copy against the stored markers.
    """
    from django.db.models import Q

    from model_hub.models.experiments import ExperimentDatasetTable, ExperimentRun
    from model_hub.models.native_experiment_runs import NativeExperimentSnapshot
    from model_hub.services.dataset_quick_tests import (
        QUICK_TEST_KIND,
        without_quick_tests,
    )

    version_id = _uuid((data.get("version") or {}).get("id"))
    version = (
        DatasetVersion.no_workspace_objects.filter(pk=version_id).first()
        if version_id
        else None
    )
    if version is None or "capture" in (version.metadata or {}):
        sharing.fail(404, "This link was turned off or never existed.")
    experiments = data.get("experiments")
    if not experiments:
        return data
    legacy, native = {}, {}
    for run in experiments.get("runs") or []:
        key = str(run.get("run_id", ""))
        if key.startswith("legacy:"):
            legacy[key] = _uuid(key.split(":")[1] if key.count(":") == 2 else None)
        else:
            native[key] = _uuid(key.split(":trial:")[0])
    kept = set()
    if legacy:
        bound = without_quick_tests(
            NativeExperimentSnapshot.objects.filter(
                dataset_version=version, experiment__deleted=False
            ),
            prefix="experiment__",
        ).values("experiment_id")
        public = set(
            ExperimentDatasetTable.no_workspace_objects.filter(
                Q(experiment_id__in=bound) | Q(experiments_datasets_created__in=bound),
                pk__in=[v for v in legacy.values() if v],
            ).values_list("pk", flat=True)
        )
        kept |= {key for key, variant in legacy.items() if variant in public}
    if native:
        ids = [r for r in native.values() if r]
        quick = set(
            ExperimentRun.all_objects.filter(pk__in=ids)
            .filter(
                Q(metadata__kind=QUICK_TEST_KIND)
                | Q(experiment__run_metadata__kind=QUICK_TEST_KIND)
            )
            .values_list("pk", flat=True)
        )
        kept |= {key for key, run in native.items() if run and run not in quick}
    experiments["runs"] = [
        run for run in experiments.get("runs") or [] if str(run.get("run_id")) in kept
    ]
    results = {}
    for row_id, entries in (experiments.get("results") or {}).items():
        shown = [e for e in entries if str(e.get("run_id")) in kept]
        if shown:
            results[row_id] = shown
    experiments["results"] = results
    return data


def _snapshot(dataset, version, include):
    from model_hub.models.annotation_queues import ItemAnnotation
    from model_hub.models.score import Score
    from model_hub.services.dataset_public_results import project_experiments

    items = list(
        DatasetVersionItem.no_workspace_objects.filter(
            dataset_version=version,
        ).order_by("created_at", "pk")
    )
    rows, keys = [], []
    for i, item in enumerate(items, 1):
        values = item.input if isinstance(item.input, dict) else {"input": item.input}
        values = {**values, "expected": item.expected}
        keys.extend(k for k in values if k not in keys)
        rows.append({"row_id": str(item.example_id), "n": i, "values": values})
    number = DatasetVersion.no_workspace_objects.filter(
        dataset=dataset,
        created_at__lte=version.created_at,
    ).count()
    data = {
        "name": dataset.name,
        "version": {"id": str(version.pk), "number": number, "tags": version.tag_names},
        "columns": [{"id": k, "name": k, "data_type": "text"} for k in keys],
        "rows": {"items": rows},
    }
    if include["experiments"]:
        data["experiments"] = project_experiments(dataset, version, items)
    if include["feedback"]:
        legacy = {
            item.legacy_row_id: str(item.example_id)
            for item in items
            if item.legacy_row_id
        }
        by_row, seen = {}, set()
        reviewer = _reviewers()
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
            by_row.setdefault(legacy[entry.dataset_row_id], []).append(
                {
                    "label": entry.label.name,
                    "value": entry.value,
                    "notes": entry.notes,
                    "by": reviewer(entry.annotator_id if entry.annotator else None),
                }
            )
        feedback = ItemAnnotation.no_workspace_objects.filter(
            organization_id=dataset.organization_id,
            queue_item__dataset_row_id__in=legacy,
            queue_item__dataset_row__dataset=dataset,
            queue_item__deleted=False,
            score_source="human",
        ).select_related("queue_item", "annotator", "label")
        for entry in feedback:
            if (
                entry.queue_item.dataset_row_id,
                entry.label_id,
                entry.annotator_id,
                entry.queue_item_id,
            ) in seen:
                continue
            by_row.setdefault(legacy[entry.queue_item.dataset_row_id], []).append(
                {
                    "label": entry.label.name,
                    "value": entry.value,
                    "notes": entry.notes,
                    "by": reviewer(entry.annotator_id if entry.annotator else None),
                }
            )
        data["feedback"] = {"by_row": by_row}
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
        revoked_ts = (
            getattr(link, "revoked_at", None)
            or getattr(link, "updated_at", None)
            or link.created_at
        )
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
    """Keep dataset inputs on their strict schema before generic validation."""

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
    responses={201: SharedLinkMutationResponseSerializer},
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
        "dataset.share_link_created",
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
            )
            .exclude(pk__in=records)
            .select_related("created_by")
            .order_by("-is_active", "-created_at")
        ]
    return Response({"status": True, "result": result})


@sharing.respond_to_refusal
def reissue(request, link):
    """Replace a public dataset link made before versioning with a current one."""
    dataset, workspace = _scope(request, link.resource_id)
    if not sharing.admin(request, workspace):
        sharing.fail(403, "Only workspace admins can create public links.")
    if link.workspace_id != workspace.pk:
        sharing.fail(404, "Dataset link not found")
    if link.access_type != "public":
        sharing.fail(400, "Only public links made before versioning can be reissued.")
    if DatasetPublicLink.objects.filter(link_id=link.pk).exists():
        sharing.fail(400, "Only links made before versioning can be reissued.")
    if not link.is_active:
        sharing.fail(409, "This link was already turned off or reissued.")
    policy = sharing.policy_view(request, workspace)
    if not policy["public_links"]:
        sharing.fail(403, f"Public links are off for {workspace.name}.")
    data = {
        "version": "frozen",
        "include": {"rows": True, "experiments": False, "feedback": False},
        "expires_in_days": policy["default_expiry_days"],
    }
    with transaction.atomic():
        result = _issue(request, dataset, workspace, policy, data)
        link.is_active = False
        link.save(update_fields=["is_active"])
        sharing.audit(
            request,
            workspace,
            "dataset.share_link_revoked",
            dataset.pk,
            {"link_id": str(link.pk), "reissued_as": result["id"]},
        )
    return Response({"status": True, "result": result}, status=201)


@sharing.respond_to_refusal
@transaction.atomic
def revoke(request, link):
    dataset, workspace = _scope(request, link.resource_id)
    if not sharing.admin(request, workspace):
        sharing.fail(403, "Only workspace admins can turn public links off.")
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
            "dataset.share_link_revoked",
            dataset.pk,
            {"link_id": str(link.pk)},
        )
    return Response(
        {
            "status": True,
            "result": wire(
                link,
                record,
                sharing.policy_view(request, workspace),
            ),
        }
    )


@sharing.respond_to_refusal
@transaction.atomic
def resolve(request, link):
    from model_hub.models.dataset_share import WorkspaceSharingPolicy

    record = (
        DatasetPublicLink.objects.select_for_update()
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
        .filter(
            workspace=link.workspace,
        )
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
    rows = [r for r in data["rows"]["items"] if search in str(r["values"]).casefold()]
    data["rows"] = {
        "items": rows[(page - 1) * 50 : page * 50],
        "page": page,
        "page_size": 50,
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
