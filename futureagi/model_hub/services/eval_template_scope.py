"""Which eval templates an organisation can use."""

from __future__ import annotations

from typing import Any

from django.db.models import Q

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate


def scoped_eval_template(
    organization: Any, template_id: Any, workspace: Any = None
) -> EvalTemplate | None:
    """The template if it is a system template with no organisation, or one of
    the organisation's own (in `workspace` or in no workspace, when given).

    "System" needs no organisation too: `owner` defaults to "system", so an
    organisation-bound row that kept the default is never shared.
    """
    scope = Q(owner=OwnerChoices.SYSTEM.value, organization__isnull=True)
    if organization is not None:
        own = Q(organization=organization)
        if workspace is not None:
            own &= Q(workspace=workspace) | Q(workspace__isnull=True)
        scope |= own
    return EvalTemplate.no_workspace_objects.filter(scope, id=template_id).first()
