"""Sharing-form state; callers lock the parent before changing a record."""

from datetime import timedelta
from functools import wraps
from typing import Any, NoReturn
from uuid import uuid4

from django.db import transaction
from django.db.models import CharField
from django.db.models.functions import Cast
from django.utils import timezone
from rest_framework.exceptions import APIException
from rest_framework.response import Response
from rest_framework.views import set_rollback

from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from model_hub.models.dataset_share import DatasetAccessRecord, WorkspaceSharingPolicy
from model_hub.models.develop_dataset import Dataset
from model_hub.serializers.dataset_share import LABELS, LEVELS, PERMS
from tfc.constants.levels import Level
from tfc.permissions.utils import get_effective_workspace_level


class SharingRefusal(APIException):
    """The prototype sharing envelope, preserved by SharingView."""


def fail(status: int, message: str, **extra: Any) -> NoReturn:
    error = SharingRefusal()
    error.status_code = status
    detail: dict[str, Any] = {
        "status": False,
        "error": message,
        "result": message,
        **extra,
    }
    if status == 403:
        detail["code"] = "permission_denied"
    error.detail = detail
    raise error


def respond_to_refusal(handler):
    """Keep sharing details intact at non-SharingView HTTP boundaries."""

    @wraps(handler)
    def wrapped(*args, **kwargs):
        try:
            return handler(*args, **kwargs)
        except SharingRefusal as exc:
            set_rollback()
            return Response(exc.detail, status=exc.status_code)

    return wrapped


def validation_error(errors):
    def first(value):
        if isinstance(value, dict):
            value = list(value.values())
        if isinstance(value, (list, tuple)):
            return next((message for item in value if (message := first(item))), None)
        return str(value) if value is not None else None

    message = first(errors) or "Invalid request."
    return Response({"status": False, "error": message, "result": message}, status=400)


def person(user, email=False):
    result = {"id": str(user.pk), "name": user.name}
    return {**result, "email": user.email} if email else result


def signed_member(request):
    return not getattr(request, "org_api_key", None)


def members(workspace):
    """Active organization members with workspace membership or org-admin access."""
    workspace_ids = set(
        WorkspaceMembership.no_workspace_objects.filter(
            workspace=workspace,
            deleted=False,
            is_active=True,
        ).values_list("user_id", flat=True)
    )
    return {
        str(m.user_id): m.user
        for m in OrganizationMembership.no_workspace_objects.filter(
            organization=workspace.organization,
            deleted=False,
            is_active=True,
            user__is_active=True,
        )
        .select_related("user")
        .order_by("user_id")
        if m.user_id in workspace_ids or m.level_or_legacy >= Level.ADMIN
    }


def admin(request, workspace):
    level = get_effective_workspace_level(request.user, workspace.pk)
    return signed_member(request) and level is not None and level >= Level.ADMIN


def effective_workspace(request, dataset):
    from model_hub.utils.workspace_scope import request_workspace

    workspace = getattr(dataset, "_sharing_workspace", None) or (
        dataset.workspace or request_workspace(request)
    )
    if workspace is None:
        fail(404, "Dataset not found")
    return workspace


def effective_access(request, dataset, rec=None):
    workspace = effective_workspace(request, dataset)
    rec = (
        rec
        or DatasetAccessRecord.objects.using("default")
        .filter(
            dataset=dataset,
        )
        .first()
    )
    uid = str(request.user.pk)
    level = get_effective_workspace_level(request.user, workspace.pk) or 0
    grants = rec.grants if rec else []
    grant = next((g for g in grants if g["user_id"] == uid), None)
    workspace_level = rec.workspace_level if rec else "edit_run"
    wanted = grant["level"] if grant else workspace_level
    via = "grant" if grant else "workspace"
    role = (
        "admin"
        if level >= Level.ADMIN
        else "viewer"
        if level < Level.MEMBER
        else "member"
    )
    if level >= Level.ADMIN:
        wanted, via = "edit_run", "admin"
    elif role != "viewer" and dataset.user_id == request.user.pk:
        wanted, via = "manage", "owner"
    elif role == "viewer":
        # Viewers keep the download they had before per-dataset sharing; an
        # admin narrows it with a "view" workspace level or grant.
        ceiling = "view_download"
        if LEVELS.index(wanted) > LEVELS.index(ceiling):
            wanted, via = ceiling, "ceiling"
    permissions = dict.fromkeys(PERMS + ["manage"], False)
    permissions.update(
        dict.fromkeys((PERMS + ["manage"])[: LEVELS.index(wanted)], True)
    )
    permissions["manage"] = wanted == "manage" or via == "admin"
    if not signed_member(request):
        permissions["manage"] = False
    return wanted, via, role, permissions


def access_view(request, dataset):
    rec = (
        DatasetAccessRecord.objects.using("default")
        .filter(
            dataset=dataset,
        )
        .first()
    )
    workspace = effective_workspace(request, dataset)
    people = members(workspace)
    uid = str(request.user.pk)
    grants = rec.grants if rec else []
    workspace_level = rec.workspace_level if rec else "edit_run"
    wanted, via, role, permissions = effective_access(request, dataset, rec)
    ask = [
        person(u)
        for key, u in people.items()
        if key != uid
        and (get_effective_workspace_level(u, workspace.pk) or 0) >= Level.ADMIN
    ][:3]
    pending = [r for r in (rec.requests if rec else []) if r["status"] == "open"]
    if not permissions["manage"]:
        pending = [r for r in pending if r["user"]["id"] == uid]
    levels = [
        {"key": key, "label": LABELS[i], "perms": (PERMS + ["manage"])[:i]}
        for i, key in reversed(list(enumerate(LEVELS)))
    ]
    requestable = (
        []
        if permissions["manage"] or not signed_member(request)
        else [
            p for p in (PERMS[:2] if role == "viewer" else PERMS) if not permissions[p]
        ]
    )
    return {
        "dataset_id": str(dataset.pk),
        "dataset_name": dataset.name,
        "workspace": {
            "id": str(workspace.pk),
            # A rename changes display_name only.
            "name": workspace.display_name or workspace.name,
        },
        "workspace_level": workspace_level,
        "levels": levels[1:],
        "grant_levels": levels,
        "grants": [
            {
                "user": person(people[g["user_id"]], True),
                **{key: g[key] for key in ("level", "granted_by", "granted_at")},
            }
            for g in grants
            if g["user_id"] in people
        ],
        "requests": [
            {key: r[key] for key in ("id", "user", "perm", "at")} for r in pending
        ],
        "can_manage": permissions["manage"],
        "ask": ask,
        "me": {
            "user_id": uid,
            "name": request.user.name,
            "role": role,
            "level": wanted,
            "via": via,
            "perms": permissions,
            "requestable": requestable,
        },
    }


def ask_names(view):
    names = [p["name"] for p in view["ask"] if p["name"]]
    return (
        ", ".join(names[:-1]) + " or " + names[-1]
        if len(names) > 1
        else names[0]
        if names
        else ""
    )


def require_permission(view, permission):
    if not view["me"]["perms"][permission]:
        message = f"You need {permission} access to this dataset."
        names = ask_names(view)
        fail(
            403,
            message,
            result=message + (f" Ask {names}." if names else ""),
            missing_permission=permission,
            dataset_id=view["dataset_id"],
            dataset_name=view["dataset_name"],
            ask=view["ask"],
            requested=any(r["perm"] == permission for r in view["requests"]),
        )


def require_saved_edit(request, dataset):
    """Refuse a person whose saved access to this dataset is below Edit.

    Without a saved record the workspace role decides, and every write checks
    that role before its handler runs.
    """
    records = DatasetAccessRecord.objects.using("default").filter(dataset=dataset)
    if records.exists():
        require_permission(access_view(request, dataset), "edit")


def update_access(request, dataset, data):
    """Save the level everyone in the workspace has, take back a person's own
    level, or close requests. No other level can be set in this version."""
    view = access_view(request, dataset)
    require_permission(view, "manage")
    workspace = effective_workspace(request, dataset)
    if not request.user.can_write_to_workspace(workspace):
        fail(403, "You need manage access to this dataset.")
    people = members(workspace)
    for grant in data.get("grants", []):
        if str(grant["user_id"]) not in people:
            fail(
                400,
                "Only members of this workspace can be given access.",
                user_id=str(grant["user_id"]),
            )
    if data.get("workspace_level", "edit_run") != "edit_run" or any(
        grant["level"] is not None for grant in data.get("grants", [])
    ):
        fail(
            409,
            "Access levels for a single dataset can't be set in this version. "
            f"Everyone in {workspace.display_name or workspace.name} has access to this dataset, "
            "as their workspace role allows.",
        )
    rec, _ = DatasetAccessRecord.objects.get_or_create(dataset=dataset)
    now, by = timezone.now().isoformat(), person(request.user)
    rec.workspace_level = data.get("workspace_level", rec.workspace_level)
    for grant in data.get("grants", []):
        uid, level = str(grant["user_id"]), grant["level"]
        previous = next((g for g in rec.grants if g["user_id"] == uid), None)
        if previous and previous["level"] == level:
            continue
        rec.grants = [g for g in rec.grants if g["user_id"] != uid]
        if level is not None:
            rec.grants.append(
                {"user_id": uid, "level": level, "granted_by": by, "granted_at": now}
            )
    rec.save()
    for r in rec.requests:
        user = people.get(r["user"]["id"])
        g = next((g for g in rec.grants if g["user_id"] == r["user"]["id"]), None)
        allowed = LEVELS.index(g["level"] if g else rec.workspace_level)
        member_level = (
            get_effective_workspace_level(user, workspace.pk) if user else 0
        ) or 0
        if member_level < Level.MEMBER:
            allowed = min(allowed, LEVELS.index("view_download"))
        if r["status"] == "open":
            if user and r["perm"] in PERMS[:allowed]:
                r.update(status="granted", resolved_by=by, resolved_at=now)
            elif r["id"] in data.get("dismiss_requests", []):
                r.update(status="dismissed", resolved_by=by, resolved_at=now)
    rec.save(update_fields=["requests"])
    after = access_view(request, dataset)
    changed = ("workspace_level", "grants", "requests")
    if any(view[key] != after[key] for key in changed):
        audit(
            request,
            workspace,
            AuditAction.DATASET_ACCESS_CHANGED,
            dataset.pk,
            {
                "before": {
                    k: view[k] for k in ("workspace_level", "grants", "requests")
                },
                "after": {
                    k: after[k] for k in ("workspace_level", "grants", "requests")
                },
            },
        )
    return after


def request_access(request, dataset, permission):
    if not signed_member(request):
        fail(403, "Only a signed-in member can ask for access.")
    view = access_view(request, dataset)
    if view["me"]["perms"][permission]:
        fail(409, f"You already have {permission} access to this dataset.")
    if permission not in view["me"]["requestable"]:
        names = ask_names(view)
        fail(
            400,
            "Workspace viewers can view and download at most. "
            f"Ask {names or 'a workspace admin'} to make you a member.",
        )
    rec, _ = DatasetAccessRecord.objects.get_or_create(dataset=dataset)
    for r in rec.requests:
        if (
            r["status"] == "open"
            and r["user"]["id"] == str(request.user.pk)
            and r["perm"] == permission
        ):
            return {"requested": True, "request_id": r["id"]}, 200
    r = {
        "id": str(uuid4()),
        "user": person(request.user, True),
        "perm": permission,
        "at": timezone.now().isoformat(),
        "status": "open",
    }
    rec.requests.append(r)
    rec.save(update_fields=["requests"])
    workspace = effective_workspace(request, dataset)
    audit(
        request,
        workspace,
        AuditAction.DATASET_ACCESS_REQUESTED,
        dataset.pk,
        {
            "request_id": r["id"],
            "permission": permission,
        },
    )
    recipients = [
        u.email
        for u in members(workspace).values()
        if u.pk != request.user.pk
        and (get_effective_workspace_level(u, workspace.pk) or 0) >= Level.ADMIN
    ]
    if recipients:
        from tfc.utils.email import email_helper

        context = {
            "actor": request.user.name,
            "dataset": dataset.name,
            "permission": permission,
            "workspace": workspace.display_name or workspace.name,
        }
        transaction.on_commit(
            lambda: email_helper(
                "Dataset access requested",
                "dataset_access_requested.html",
                context,
                recipients,
            ),
            robust=True,
        )
    return {"requested": True, "request_id": r["id"]}, 201


def policy_view(request, workspace):
    from tracer.models.shared_link import SharedLink

    policy = (
        WorkspaceSharingPolicy.objects.using("default")
        .filter(
            workspace=workspace,
        )
        .first()
    )
    max_days = policy.max_days if policy else 30
    editable = admin(request, workspace)
    choices = sorted({1, max_days} | ({7} if max_days >= 7 else set()))
    result = {
        "workspace_id": str(workspace.pk),
        "workspace_name": workspace.display_name or workspace.name,
        "public_links": policy.public_links if policy else False,
        "max_days": max_days,
        "max_days_limit": 30,
        "expiry_choices": choices,
        "default_expiry_days": 7 if 7 in choices else max_days,
        "can_edit": editable,
        "updated_by": policy.updated_by if policy else None,
        "updated_at": policy.updated_at.isoformat()
        if policy and policy.updated_at
        else None,
    }
    if editable:
        now = timezone.now()
        result["active_links"] = SharedLink.no_workspace_objects.filter(
            organization=workspace.organization,
            workspace=workspace,
            resource_type="dataset",
            access_type="public",
            deleted=False,
            is_active=True,
            revoked_at__isnull=True,
            expires_at__gt=now,
            created_at__gt=now - timedelta(days=max_days),
            # A link to a deleted dataset opens nothing, whatever the policy.
            resource_id__in=Dataset.no_workspace_objects.filter(
                organization=workspace.organization, deleted=False
            )
            .annotate(text_id=Cast("pk", CharField()))
            .values("text_id"),
        ).count()
    return result


def update_policy(request, workspace, data):
    if not admin(request, workspace) or not request.user.can_write_to_workspace(
        workspace
    ):
        fail(403, "Only workspace admins can change the sharing policy.")
    before = policy_view(request, workspace)
    if any(data[key] != before[key] for key in data):
        WorkspaceSharingPolicy.objects.update_or_create(
            workspace=workspace,
            defaults={
                **{
                    key: data.get(key, before[key])
                    for key in ("public_links", "max_days")
                },
                "updated_by": person(request.user),
                "updated_at": timezone.now(),
            },
        )
        audit(
            request,
            workspace,
            AuditAction.WORKSPACE_SHARING_POLICY_CHANGED,
            workspace.pk,
            {
                "before": {k: before[k] for k in ("public_links", "max_days")},
                "after": {
                    k: data.get(k, before[k]) for k in ("public_links", "max_days")
                },
            },
        )
    return policy_view(request, workspace)


def audit(request, workspace, action, target_id, changes):
    # Part of the mutation's transaction: neither record survives a rollback.
    AuditLog.no_workspace_objects.create(
        organization=workspace.organization,
        actor=request.user,
        action=action,
        scope=AuditScope.WORKSPACE,
        target_id=target_id,
        changes=changes,
        metadata={"workspace_id": str(workspace.pk)},
    )
