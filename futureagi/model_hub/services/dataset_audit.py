"""Bounded audit projections from existing durable records; no invented history."""

from django.core import signing
from django.db.models import CharField, F, OuterRef, Q, Subquery, Value
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Cast, Coalesce, Concat, NullIf
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.experiments import ExperimentRun
from model_hub.models.row_activity import RowActivity
from model_hub.services.run_metadata_public import RUN_WRITE_METADATA_KEY
from tfc.constants.levels import Level

CURSOR_ERROR = "This audit cursor is invalid or expired."
_CURSOR_SALT = "model-hub.dataset-audit.v1"
ACCOUNT_LABELS = {
    AuditAction.MEMBER_INVITED: "invited a member",
    AuditAction.MEMBER_REMOVED: "removed a member",
    AuditAction.MEMBER_ROLE_UPDATED: "changed a member's role",
    AuditAction.MEMBER_REACTIVATED: "reactivated a member",
    AuditAction.MEMBER_DEACTIVATED: "deactivated a member",
    AuditAction.INVITE_RESENT: "resent an invitation",
    AuditAction.INVITE_CANCELLED: "cancelled an invitation",
    AuditAction.WS_MEMBER_ADDED: "added a workspace member",
    AuditAction.WS_MEMBER_REMOVED: "removed a workspace member",
    AuditAction.WS_MEMBER_ROLE_UPDATED: "changed a workspace member's role",
}
# The gateway key actions agentcc records under the organization scope.
ORG_GATEWAY_ACTIONS = (
    AuditAction.GATEWAY_KEY_CREATED,
    AuditAction.GATEWAY_KEY_UPDATED,
    AuditAction.GATEWAY_KEY_REVOKED,
)
GATEWAY_LABELS = {
    AuditAction.GATEWAY_KEY_CREATED: "created a gateway key",
    AuditAction.GATEWAY_KEY_UPDATED: "updated a gateway key",
    AuditAction.GATEWAY_KEY_REVOKED: "revoked a gateway key",
}
GROUPS = (
    ("versions", "Versions", ["dataset.version_saved"]),
    ("labels", "Labels", ["dataset.label_moved"]),
    ("rows", "Rows", ["dataset.rows_deleted"]),
    ("access", "Access", ["dataset.access_changed", "dataset.access_requested"]),
    (
        "sharing",
        "Sharing",
        [
            "workspace.sharing_policy_changed",
            "dataset.share_link_created",
            "dataset.share_link_revoked",
        ],
    ),
    (
        "reviews",
        "Reviews",
        [
            "review.invite_created",
            "review.invite_approved",
            "review.invite_revoked",
            "review.corrections_applied",
        ],
    ),
    (
        "runs",
        "Runs",
        [
            "experiment.run_started",
            "experiment.run_rerun",
            "experiment.run_stopped",
            "experiment.run_resumed",
            "experiment.rows_rerun",
            "experiment.run_deleted",
        ],
    ),
    ("evaluators", "Evaluators", ["evaluator.attached", "evaluator.edited"]),
)

COVERAGE = {
    "complete": False,
    "unrecorded_actions": [
        action
        for _, _, actions in GROUPS
        for action in actions
        if action
        not in (
            "dataset.version_saved",
            "dataset.label_moved",
            "dataset.rows_deleted",
            "experiment.run_started",
        )
    ],
    "notice": (
        "Incomplete history: access, sharing, reviews, evaluator changes and run "
        "controls are not recorded. Row deletions and run starts retain snapshots; "
        "previously purged history cannot be recovered. Older versions use surviving "
        "records; membership history is best-effort. "
        "Zero matches do not establish that no action occurred."
    ),
}


def _normalized(queryset, prefix, at, actor_id=None, actor_name=None):
    return queryset.annotate(
        audit_id=Concat(Value(f"{prefix}:"), Cast("pk", CharField())),
        audit_at=F(at),
        audit_actor_id=(
            Cast(actor_id, CharField()) if actor_id else Value(None, CharField())
        ),
        audit_actor_name=(F(actor_name) if actor_name else Value(None, CharField())),
    )


def _sources(datasets, experiment, tenant, scope):
    if scope["kind"] == "organization":
        gateway = AuditLog.objects.filter(
            organization_id=tenant[0],
            scope=AuditScope.ORGANIZATION,
            action__in=ORG_GATEWAY_ACTIONS,
        ).select_related("actor")
        return [
            (
                action,
                _normalized(
                    gateway.filter(action=action),
                    "log",
                    "created_at",
                    "actor_id",
                    "actor__name",
                ),
            )
            for action in ORG_GATEWAY_ACTIONS
        ]
    retained_actions = (
        AuditAction.DATASET_VERSION_SAVED,
        AuditAction.DATASET_LABEL_MOVED,
        AuditAction.DATASET_ROWS_DELETED,
        AuditAction.EXPERIMENT_RUN_STARTED,
    )
    logs = AuditLog.objects.annotate(
        audit_dataset_id=KeyTextTransform("dataset_id", "metadata"),
    ).filter(
        Q(metadata__workspace_id=tenant[1]) | Q(metadata__workspace_id=None),
        organization_id=tenant[0],
        scope=AuditScope.WORKSPACE,
        action__in=retained_actions,
    )
    visible = Q(
        audit_dataset_id__in=datasets.annotate(text_id=Cast("pk", CharField())).values(
            "text_id"
        )
    )
    if scope["kind"] == "workspace":
        retained = Q(pk__in=[])
        if Workspace.no_workspace_objects.filter(
            pk=tenant[1],
            organization_id=tenant[0],
            is_default=True,
            is_active=True,
            deleted=False,
        ).exists():
            retained = Q(
                metadata__workspace_id=None,
                metadata__legacy_workspace_organization_id=tenant[0],
            )
        # Unmarked legacy events still require a visible dataset. New retained
        # ownership must match BOTH the log organization and its default workspace.
        logs = logs.filter(Q(metadata__workspace_id=tenant[1]) | visible | retained)
    else:
        logs = logs.filter(visible)
    versions = (
        DatasetVersion.all_objects.filter(dataset__in=datasets)
        .exclude(
            pk__in=logs.filter(action=AuditAction.DATASET_VERSION_SAVED).values(
                "target_id"
            )
        )
        .select_related("dataset", "created_by")
    )
    rows = (
        RowActivity.objects.filter(
            row__dataset__in=datasets, subject="row", action="delete"
        )
        .annotate(
            record_id=Concat(Value("row:"), Cast("pk", CharField())),
        )
        .exclude(
            record_id__in=logs.filter(
                action=AuditAction.DATASET_ROWS_DELETED,
            )
            .annotate(record_id=KeyTextTransform("record_id", "metadata"))
            .values("record_id")
        )
        .select_related("row__dataset")
    )
    runs = (
        ExperimentRun.all_objects.filter(
            Q(experiment__isnull=True)
            | Q(
                experiment__deleted=False,
                experiment__dataset_id=F("dataset_version__dataset_id"),
            ),
            dataset_version__dataset__in=datasets,
            started_at__isnull=False,
        )
        .exclude(
            pk__in=logs.filter(
                action=AuditAction.EXPERIMENT_RUN_STARTED,
            ).values("target_id")
        )
        .select_related("experiment", "dataset_version__dataset")
    )
    if experiment is not None:
        versions, rows = versions.none(), rows.none()
        logs = logs.filter(metadata__experiment_id=str(experiment.pk))
        runs = runs.filter(experiment=experiment)
    logged_sources = [
        (
            action,
            _normalized(logs.filter(action=action), "log", "created_at").annotate(
                # Preserve existing cursor identity when a projection is retained.
                audit_id=Coalesce(
                    KeyTextTransform("record_id", "metadata"),
                    F("audit_id"),
                    output_field=CharField(),
                ),
                audit_actor_id=KeyTextTransform("actor_id", "metadata"),
                audit_actor_name=KeyTextTransform("actor_name", "metadata"),
            ),
        )
        for action in retained_actions
    ]
    # The database writes a run's start itself and knows no person.
    logged_sources = [
        (
            action,
            _with_starter(source, "target_id", tenant[0])
            if action == AuditAction.EXPERIMENT_RUN_STARTED
            else source,
        )
        for action, source in logged_sources
    ]
    if scope["kind"] == "workspace":
        accounts = AuditLog.objects.filter(
            Q(changes__workspace_id=tenant[1]) | Q(metadata__workspace_id=tenant[1]),
            organization_id=tenant[0],
            scope=AuditScope.WORKSPACE,
            action__in=ACCOUNT_LABELS,
        ).select_related("actor")
        logged_sources.extend(
            (
                action,
                _normalized(
                    accounts.filter(action=action),
                    "log",
                    "created_at",
                    "actor_id",
                    "actor__name",
                ),
            )
            for action in ACCOUNT_LABELS
        )
    return logged_sources + [
        (
            "dataset.version_saved",
            _normalized(
                versions, "version", "created_at", "created_by_id", "created_by__name"
            ),
        ),
        ("dataset.rows_deleted", _normalized(rows, "row", "at", "actor_id", "actor")),
        (
            "experiment.run_started",
            _with_starter(_normalized(runs, "run", "started_at"), "pk", tenant[0]),
        ),
    ]


def _with_starter(queryset, run_id, organization_id):
    """Name who started each run: the person the server wrote into the run.

    A scheduled run starts in the name of the experiment's creator (see
    experiment_schedules). Only an active member of the organization is named; a
    run whose record has nobody (scores of a saved version) or somebody else's
    name (a remote rescore copies its source's record) stays without a name.
    """
    creator = (
        ExperimentRun.all_objects.filter(pk=OuterRef(run_id))
        .exclude(metadata__has_key="remote_job_id")
        .annotate(
            creator=KeyTextTransform(
                "created_by_id",
                KeyTransform(
                    "creation", KeyTransform(RUN_WRITE_METADATA_KEY, "metadata")
                ),
            )
        )
    )
    member = (
        OrganizationMembership.no_workspace_objects.filter(
            organization_id=organization_id, is_active=True, deleted=False
        )
        .annotate(
            member_id=Cast("user_id", CharField()),
            member_name=Coalesce(
                NullIf("user__name", Value("")),
                "user__email",
                output_field=CharField(),
            ),
        )
        .filter(member_id=OuterRef("run_creator"))
    )
    return queryset.annotate(
        run_creator=Subquery(creator.values("creator")[:1], output_field=CharField()),
        audit_actor_id=Subquery(member.values("member_id")[:1]),
        audit_actor_name=Subquery(
            member.values("member_name")[:1], output_field=CharField()
        ),
    )


def _scope(kind, obj):
    return {"kind": kind, "id": str(obj.pk), "name": obj.name}


def _display(value, key=None):
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "true" if value else "false"
    if key == "level":
        # Only membership entries have a level; it is stored as a number.
        return Level.LEVEL_TO_ORG_STRING.get(value, str(value))
    return str(value)


def _membership_changes(raw, flat_side="before"):
    raw = raw if isinstance(raw, dict) else {}
    changed = {
        name: raw[key]
        for key, name in (("role", "role"), ("level", "level"), ("ws_level", "level"))
        if isinstance(raw.get(key), dict)
    }
    if "before" in raw or "after" in raw:
        sides = raw
    elif changed:
        # A changed role or level is stored as {"old": ..., "new": ...}.
        sides = {
            side: {name: pair.get(key) for name, pair in changed.items()}
            for side, key in (("before", "old"), ("after", "new"))
        }
    else:
        # A removal stores the access that was taken, an addition the one given.
        sides = {flat_side: raw}
    types = {"role": str, "level": int, "is_active": bool}
    return {
        side: {
            key: value
            for key, value in values.items()
            if key in types and type(value) is types[key]
        }
        for side, values in sides.items()
        if side in ("before", "after") and isinstance(values, dict)
    }


def _entry(action, obj, requested_scope):
    note, source = None, "record"
    changes: dict
    if action in ORG_GATEWAY_ACTIONS:
        scope, source = requested_scope, "log"
        label = summary = GATEWAY_LABELS[action]
        target = {"kind": "gateway_key", "id": str(obj.target_id), "label": None}
        raw = obj.changes if isinstance(obj.changes, dict) else {}
        after = {key: str(raw[key]) for key in ("name", "status") if key in raw}
        if isinstance(raw.get("updated_fields"), list):
            after["updated_fields"] = ", ".join(map(str, raw["updated_fields"]))
        changes = {"after": after} if after else {}
    elif action in ACCOUNT_LABELS:
        scope, source = requested_scope, "log"
        label = summary = ACCOUNT_LABELS[action]
        target = {"kind": "user", "id": str(obj.target_id), "label": None}
        added = action == AuditAction.WS_MEMBER_ADDED
        changes = _membership_changes(obj.changes, "after" if added else "before")
    elif isinstance(obj, AuditLog):
        meta = obj.metadata
        scope = {
            "kind": "dataset",
            "id": meta["dataset_id"],
            "name": meta.get("dataset_name"),
        }
        source = "log"
        if action == AuditAction.DATASET_VERSION_SAVED:
            summary = obj.changes.get("after", {}).get("description", "")
            label = "saved a version"
            target = {"kind": "version", "id": str(obj.target_id), "label": None}
            changes = {"after": {"description": summary}}
        elif action == AuditAction.DATASET_ROWS_DELETED:
            label, summary = "deleted rows", "1 row"
            target = {"kind": "row", "id": str(obj.target_id), "label": None}
            changes = {"before": {"deleted": False}, "after": {"deleted": True}}
        elif action == AuditAction.EXPERIMENT_RUN_STARTED:
            if meta.get("experiment_id") is not None:
                scope = {
                    "kind": "experiment",
                    "id": meta["experiment_id"],
                    "name": meta.get("experiment_name"),
                }
            label, summary = "started a run", obj.changes["after"]["run"]
            target = {"kind": "run", "id": str(obj.target_id), "label": summary}
            changes = {"after": {"run": summary}}
        else:
            label, summary = "moved a label", meta["label"]
            target = {
                "kind": "label",
                "id": f"{meta['dataset_id']}:{summary}",
                "label": summary,
            }
            changes = {
                side: {"version": obj.changes.get(side, {}).get("version")}
                for side in ("before", "after")
            }
            note = meta.get("note")
    elif action == "dataset.version_saved":
        scope = _scope("dataset", obj.dataset)
        target = {"kind": "version", "id": str(obj.pk), "label": None}
        label, summary = "saved a version", obj.description
        changes = {"after": {"description": obj.description}}
    elif action == "dataset.rows_deleted":
        scope = _scope("dataset", obj.row.dataset)
        target = {"kind": "row", "id": str(obj.row_id), "label": None}
        label, summary = "deleted rows", "1 row"
        changes = {"before": {"deleted": False}, "after": {"deleted": True}}
    else:
        scope = (
            _scope("experiment", obj.experiment)
            if obj.experiment_id is not None
            else _scope("dataset", obj.dataset_version.dataset)
        )
        name = f"#{obj.ordinal}" if obj.ordinal is not None else str(obj.pk)
        target = {"kind": "run", "id": str(obj.pk), "label": name}
        label, summary = "started a run", name
        changes = {"after": {"run": name}}
    before, after = changes.get("before", {}), changes.get("after", {})
    actor = None
    if obj.audit_actor_id or obj.audit_actor_name:
        actor = {
            "id": obj.audit_actor_id,
            "name": obj.audit_actor_name,
            "kind": "user" if obj.audit_actor_id else "system",
        }
    return {
        "id": obj.audit_id,
        "at": obj.audit_at,
        "action": action,
        "action_label": label,
        "actor": actor,
        "scope": scope,
        "target": target,
        "summary": summary,
        "changes": changes,
        "diff": [
            {
                "field": key.replace("_", " "),
                "before": _display(before.get(key), key),
                "after": _display(after.get(key), key),
            }
            for key in sorted(before.keys() | after.keys())
        ],
        "note": note,
        "source": source,
    }


def _position(params, binding):
    if not params.get("cursor"):
        return timezone.now(), None
    try:
        data = signing.loads(params["cursor"], salt=_CURSOR_SALT, max_age=86400)
        if data["binding"] != binding:
            raise ValueError(CURSOR_ERROR)
        ceiling, at = (parse_datetime(data[k]) for k in ("ceiling", "at"))
        if not ceiling or not at or not all(map(timezone.is_aware, (ceiling, at))):
            raise ValueError(CURSOR_ERROR)
        if not isinstance(data["id"], str) or at > ceiling:
            raise ValueError(CURSOR_ERROR)
        return ceiling, (at, data["id"])
    except (signing.BadSignature, KeyError, TypeError, ValueError) as exc:
        raise ValueError(CURSOR_ERROR) from exc


def audit_page(*, datasets, experiment, scope, params, tenant):
    binding = {
        "tenant": tenant,
        "filters": {
            key: value.isoformat() if hasattr(value, "isoformat") else value
            for key, value in params.items()
            if key not in ("cursor", "page_size")
        },
    }
    ceiling, position = _position(params, binding)
    size = params["page_size"]
    actions = {a for a in params.get("action", "").split(",") if a}
    counts: dict[str, int] = {}
    actors: dict = {}
    candidates: list[dict] = []
    total = 0
    for action, source in _sources(datasets, experiment, tenant, scope):
        source = source.filter(audit_at__lte=ceiling)
        for key, lookup in (("since", "gte"), ("until", "lte")):
            if key in params:
                source = source.filter(**{f"audit_at__{lookup}": params[key]})
        counts[action] = counts.get(action, 0) + source.count()
        for identifier, name in (
            source.order_by()
            .values_list("audit_actor_id", "audit_actor_name")
            .distinct()
            .iterator()
        ):
            if identifier:
                actors[identifier] = {"id": identifier, "name": name}
        if actions and action not in actions:
            continue
        if params.get("actor"):
            source = source.filter(audit_actor_id=params["actor"])
        total += source.count()
        if position:
            at, identifier = position
            source = source.filter(
                Q(audit_at__lt=at) | Q(audit_at=at, audit_id__lt=identifier)
            )
        candidates.extend(
            _entry(action, obj, scope)
            for obj in source.order_by("-audit_at", "-audit_id")[: size + 1]
        )
    candidates.sort(key=lambda entry: (entry["at"], entry["id"]), reverse=True)
    page = candidates[:size]
    cursor = None
    if len(candidates) > size:
        cursor = signing.dumps(
            {
                "binding": binding,
                "ceiling": ceiling.isoformat(),
                "at": page[-1]["at"].isoformat(),
                "id": page[-1]["id"],
            },
            salt=_CURSOR_SALT,
            compress=True,
        )
    groups: tuple[tuple[str, str, list[str]], ...] = GROUPS
    if scope["kind"] == "organization":
        groups = (("gateway", "Gateway keys", list(ORG_GATEWAY_ACTIONS)),)
    elif scope["kind"] == "workspace":
        groups += (("members", "Members", list(ACCOUNT_LABELS)),)
    return {
        "entries": page,
        "next_cursor": cursor,
        "total": total,
        "page_size": size,
        "scope": scope,
        "coverage": COVERAGE,
        "groups": [
            {
                "key": key,
                "label": label,
                "actions": names,
                "count": sum(counts.get(name, 0) for name in names),
            }
            for key, label, names in groups
        ],
        "actors": sorted(actors.values(), key=lambda actor: actor["id"]),
    }
