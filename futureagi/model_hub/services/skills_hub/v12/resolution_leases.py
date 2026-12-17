"""Credential-bound immutable continuation; label movement never retargets pages."""

from __future__ import annotations

from datetime import timedelta
from uuid import UUID

from django.db import transaction
from django.db.models import Exists, F, OuterRef, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone

from model_hub.models.skills_hub import HubSkillVersion
from model_hub.models.skills_hub_v12 import (
    HubSkillContextDependency,
    HubSkillContextQuarantine,
    HubSkillContextResolution,
)
from model_hub.selectors.skills_hub_v12 import version_in_scope
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.v11.types import SkillScope
from model_hub.services.skills_hub.v12.credentials import require_active_credential
from model_hub.services.skills_hub.v12.limits import RESOLUTION_SECONDS
from model_hub.services.skills_hub.v12.types import (
    ContextCredentialPrincipal,
    ResourceKind,
)


def distribution_status(scope: SkillScope):
    """Retirement is not quarantine. Inspect all retained children, including retired."""

    def quarantined(ref):
        latest = HubSkillContextQuarantine.objects.filter(version_id=OuterRef(ref))
        return Coalesce(
            Subquery(latest.order_by("-revision").values("active")[:1]), False
        )

    dependencies = HubSkillContextDependency.objects.filter(
        parent_version=OuterRef("pk")
    )
    unavailable = dependencies.exclude(
        organization_id=scope.organization_id,
        workspace_id=scope.workspace_id,
        child_version__skill__organization_id=scope.organization_id,
        child_version__skill__workspace_id=scope.workspace_id,
        child_version__skill__kind="skill",
        child_skill_id=F("child_version__skill_id"),
    )
    return HubSkillVersion.objects.filter(
        skill__organization_id=scope.organization_id,
        skill__workspace_id=scope.workspace_id,
    ).annotate(
        unavailable=Exists(unavailable),
        quarantined=quarantined("pk"),
        child_quarantined=Exists(dependencies.filter(quarantined("child_version_id"))),
    )


def check_quarantine_closure(*, scope: SkillScope, version: HubSkillVersion) -> None:
    status = (
        distribution_status(scope)
        .filter(pk=version.pk)
        .values_list("unavailable", "quarantined", "child_quarantined")
        .first()
    )
    if status is None:
        raise SkillsHubError("resource_not_found", "Resource not found.", status=404)
    unavailable, quarantined, child_quarantined = status
    if unavailable:
        raise SkillsHubError(
            "dependency_unavailable",
            "A retained dependency is unavailable.",
            status=404,
        )
    if quarantined or child_quarantined:
        raise SkillsHubError(
            "context_quarantined",
            "This release or a retained dependency is quarantined.",
            status=422,
        )


def require_distribution_eligibility(version: HubSkillVersion) -> None:
    """Security check for an already scope-authorized legacy or context version."""
    check_quarantine_closure(
        scope=SkillScope(version.skill.organization_id, version.skill.workspace_id),
        version=version,
    )


def check_snapshot_distribution(*, scope: SkillScope, snapshot: dict) -> None:
    """Reauthorize frozen published arms without following current labels.

    Called at every worker file-delivery and paid-call boundary. Draft bytes are
    private input, while every published arm retains its exact version identity.
    Context versions additionally recheck their complete retained child closure.
    """
    bundles = [
        snapshot.get("candidate"),
        snapshot.get("production"),
        snapshot.get("reference"),
        *snapshot.get("competitors", []),
    ]
    for bundle in bundles:
        if not bundle or bundle.get("version_id") is None:
            continue
        version = (
            HubSkillVersion.objects.select_related("skill")
            .filter(
                pk=bundle["version_id"],
                skill_id=bundle["skill_id"],
                skill__organization_id=scope.organization_id,
                skill__workspace_id=scope.workspace_id,
                number=bundle["version"],
                digest=bundle["digest"],
            )
            .first()
        )
        if version is None:
            raise SkillsHubError(
                "access_revoked", "A frozen release is no longer available.", status=403
            )
        check_quarantine_closure(scope=scope, version=version)


def authorize_grant(
    *, principal: ContextCredentialPrincipal, version: HubSkillVersion, requested: dict
) -> dict:
    credential = require_active_credential(principal=principal, purpose="consume")
    skill = version.skill
    if (
        skill.organization_id != principal.scope.organization_id
        or skill.workspace_id != principal.scope.workspace_id
        or skill.deleted
    ):
        raise SkillsHubError("resource_not_found", "Resource not found.", status=404)
    for grant in credential.grants:
        if grant["kind"] != skill.kind or grant["resource_id"] != str(skill.pk):
            continue
        if (
            set(requested) == {"version"}
            and type(requested["version"]) is int
            and requested["version"] == version.number
            and str(version.pk) in grant["version_ids"]
        ):
            return dict(grant)
        if set(requested) == {"label"} and requested["label"] in grant["labels"]:
            label = requested["label"]
            current = (
                skill.latest_version_number == version.number
                if label == "latest"
                else skill.labels.filter(name=label, version=version).exists()
            )
            if current:
                return dict(grant)
    raise SkillsHubError(
        "credential_operation_forbidden",
        "The credential does not grant this selector.",
        status=403,
    )


@transaction.atomic
def issue_resolution(
    *, principal: ContextCredentialPrincipal, version: HubSkillVersion, requested: dict
) -> HubSkillContextResolution:
    credential = require_active_credential(principal=principal, purpose="consume")
    # Serialize against revocation. Selectors are checked again in this transaction.
    type(credential).objects.select_for_update().get(pk=credential.pk)
    credential = require_active_credential(principal=principal, purpose="consume")
    grant = authorize_grant(principal=principal, version=version, requested=requested)
    check_quarantine_closure(scope=principal.scope, version=version)
    return HubSkillContextResolution.objects.create(
        organization_id=principal.scope.organization_id,
        workspace_id=principal.scope.workspace_id,
        credential=credential,
        version=version,
        resource_kind=version.skill.kind,
        digest=version.digest,
        requested=requested,
        grant=grant,
        expires_at=min(
            timezone.now() + timedelta(seconds=RESOLUTION_SECONDS),
            credential.expires_at,
        ),
    )


def validate_resolution(
    *,
    principal: ContextCredentialPrincipal,
    resolution_id: UUID | None,
    resource_id: UUID,
    kind: ResourceKind,
    number: int,
) -> HubSkillVersion:
    credential = require_active_credential(principal=principal, purpose="consume")
    if resolution_id is None:
        raise SkillsHubError(
            "context_precondition_required",
            "X-Context-Resolution is required for immutable reads.",
            status=428,
        )
    resolution = HubSkillContextResolution.objects.filter(
        pk=resolution_id,
        credential=credential,
        organization_id=principal.scope.organization_id,
        workspace_id=principal.scope.workspace_id,
        resource_kind=kind,
        version__skill_id=resource_id,
        version__number=number,
    ).first()
    if resolution is None:
        raise SkillsHubError("resource_not_found", "Resolution not found.", status=404)
    if resolution.expires_at <= timezone.now():
        raise SkillsHubError(
            "resolution_expired",
            "Resolve again and replan; this resolution expired.",
            status=410,
        )
    if resolution.grant not in credential.grants:
        raise SkillsHubError(
            "credential_operation_forbidden",
            "The original grant is no longer available.",
            status=403,
        )
    version = version_in_scope(
        scope=principal.scope, kind=kind, version_id=resolution.version_id
    )
    if version.digest != resolution.digest:
        raise SkillsHubError(
            "candidate_changed", "The immutable identity no longer matches.", status=409
        )
    check_quarantine_closure(scope=principal.scope, version=version)
    return version
