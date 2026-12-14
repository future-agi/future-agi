"""Tolerant visibility query helpers for ``EvalTemplate`` rows across upgrades.

Preserves access to legacy row shapes created before workspace stamping:
- Built-in templates (``owner=system`` with ``organization IS NULL``) remain
  visible even when a legacy row carries a stray ``workspace_id``.
- Callers with a known ``organization_id`` and ``workspace_id=None`` (for
  example SAML-scoped callers without an active workspace) still see their
  organization's null-workspace templates alongside built-ins.
- Tenant-private rows owned by another organization or another workspace are
  never exposed.
"""

from __future__ import annotations

from typing import Any

from django.db.models import Q

from model_hub.models.choices import OwnerChoices


def builtin_eval_template_q() -> Q:
    """Built-in system templates: ``owner=system`` and ``organization IS NULL``.

    Intentionally ignores ``workspace`` so legacy built-ins inserted with a
    stray workspace remain visible after upgrade.
    """
    return Q(owner=OwnerChoices.SYSTEM.value, organization__isnull=True)


def eval_template_workspace_q(workspace_id: Any | None) -> Q:
    """Workspace scope within an organization: matching workspace or org-wide NULL."""
    if workspace_id is None:
        return Q(workspace__isnull=True)
    return Q(workspace_id=workspace_id) | Q(workspace__isnull=True)


def visible_eval_template_q(
    organization_id: Any | None,
    workspace_id: Any | None = None,
) -> Q:
    """Single visibility rule for reading/running/editing ``EvalTemplate`` rows.

    - Always includes built-in system templates (including legacy ones with a
      stray workspace).
    - When ``organization_id`` is known and ``workspace_id`` is provided,
      includes organization rows scoped to ``workspace_id`` or ``workspace IS NULL``.
    - When ``organization_id`` is known and ``workspace_id`` is ``None``,
      includes organization rows with ``workspace IS NULL``.
    - Never exposes ``owner=user`` rows with ``organization IS NULL`` or rows
      belonging to another organization or sibling workspace.
    """
    query = builtin_eval_template_q()
    if organization_id is None:
        return query
    return query | (
        Q(organization_id=organization_id) & eval_template_workspace_q(workspace_id)
    )
