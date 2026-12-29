"""Audit rows for user eval template creates, updates and deletes.

Before this, a custom eval template change left no record of who made it: the
template row has no actor column, a draft gets no version row, and an update
or delete writes nothing beyond the new state. Code templates run in the code
executor, so "who added or changed this code, and when" has to be answerable
from the audit log alone.

A row records the actor, the organization, the workspace, any organization API
key used, the template's type and a sha256 of its graded content (criteria and
config) before and after. It never stores the code, prompt, name or any config
value, so the audit log does not become a second copy of customer content.
"""

from __future__ import annotations

import hashlib
import json

from accounts.models.audit_log import AuditAction, AuditLog, AuditScope

CREATED = "created"
UPDATED = "updated"
DELETED = "deleted"


def content_sha256(template) -> str:
    """A sha256 over the template's graded content: criteria plus config.

    Two templates with the same code or prompt and settings hash the same,
    so an investigator can match a template to a version, or tell whether an
    update changed what runs, without reading the content.
    """
    payload = json.dumps(
        {"criteria": template.criteria or "", "config": template.config or {}},
        sort_keys=True,
        default=str,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _api_key_id(request):
    key = getattr(request, "org_api_key", None)
    return str(key.pk) if key is not None else None


def _actor(request):
    user = getattr(request, "user", None)
    if user is not None and getattr(user, "is_authenticated", False):
        return user
    return None


def audit_eval_template_change(
    request,
    template,
    change,
    *,
    organization,
    route,
    content_before=None,
    changed_fields=None,
    related_ids=None,
):
    """Write one audit row for a user eval template change.

    Call it inside the change's transaction: a failed write raises and undoes
    the change, so a template change is never left without its row (the same
    rule as the export schedule audit; ``log_audit`` would swallow it).

    ``organization`` is the caller's resolved organization, which every
    caller has already matched against the template's own organization.
    ``content_before`` is the template's ``content_sha256`` before an update;
    ``changed_fields`` are the model field names the update wrote (names
    only, never values). ``related_ids`` adds ids that place the change, such
    as the source template of a copy or the version made default; it must
    hold ids only, never content.
    """
    action = {
        CREATED: AuditAction.EVAL_TEMPLATE_CREATED,
        UPDATED: AuditAction.EVAL_TEMPLATE_UPDATED,
        DELETED: AuditAction.EVAL_TEMPLATE_DELETED,
    }[change]
    config = template.config or {}
    content_now = content_sha256(template)
    metadata = {
        "route": route,
        "workspace_id": (str(template.workspace_id) if template.workspace_id else None),
        "api_key_id": _api_key_id(request),
        "eval_type": template.eval_type,
        "eval_type_id": config.get("eval_type_id"),
        "template_type": template.template_type,
        "visible_ui": bool(template.visible_ui),
        "content_sha256": content_now,
    }
    if related_ids:
        metadata.update(
            {k: (str(v) if v is not None else None) for k, v in related_ids.items()}
        )
    changes: dict[str, object] = {}
    if change == UPDATED:
        changes["content_sha256"] = {"old": content_before, "new": content_now}
        if changed_fields is not None:
            changes["changed_fields"] = sorted(
                f for f in changed_fields if f != "updated_at"
            )
    return AuditLog.objects.create(
        organization=organization,
        actor=_actor(request),
        action=action,
        scope=(
            AuditScope.WORKSPACE if template.workspace_id else AuditScope.ORGANIZATION
        ),
        target_id=template.id,
        changes=changes,
        metadata=metadata,
    )
