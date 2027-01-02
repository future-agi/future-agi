from django.db import transaction
from django.db.models import Q
from django.utils.text import slugify
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from ee.falcon_ai._permissions import FalconAILicenseRequired
from ee.falcon_ai.models import Skill
from ee.falcon_ai.serializers_contracts import (
    FalconErrorResponseSerializer,
    SkillDetailResponseSerializer,
    SkillListResponseSerializer,
    SkillUpdateRequestSerializer,
)
from ee.falcon_ai.serializers_skills import (
    SkillCreateSerializer,
    SkillDetailSerializer,
    SkillListSerializer,
)
from ee.falcon_ai.workspace_scope import scoped_workspace
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.utils.api_contracts import validated_request
from tfc.utils.base_viewset import reads_every_workspace
from tfc.utils.general_methods import GeneralMethods

_gm = GeneralMethods()

SKILL_MANAGE_DENIED = (
    "Only the skill creator or an organization admin can update or delete it."
)

# Organization roles that count as organization admin when a membership has
# no numeric level. Workspace role names stored there never count as
# organization admin.
_ORG_ADMIN_ROLES = (OrganizationRoles.OWNER, OrganizationRoles.ADMIN)


def _is_org_admin(user, organization) -> bool:
    """Whether ``user`` is an active admin or owner of ``organization``."""
    if user is None or not user.is_authenticated or organization is None:
        return False
    membership = user.get_membership(organization)
    if membership is not None and membership.level is not None:
        return bool(membership.level >= Level.ADMIN)
    return user.get_organization_role(organization) in _ORG_ADMIN_ROLES


def _can_manage_skill(request, skill) -> bool:
    """Whether the requester may update or delete a custom ``skill``.

    Allowed only for the skill's creator (with active access to the skill's
    organization and workspace) or an organization Admin/Owner.
    """
    user = getattr(request, "user", None)
    organization = skill.organization or getattr(request, "organization", None)
    if user is None or not user.is_authenticated or organization is None:
        return False
    if _is_org_admin(user, organization):
        return True
    if not user.can_access_organization(organization):
        return False
    if skill.created_by_id is None or skill.created_by_id != user.id:
        return False
    if skill.workspace_id is None:
        return True
    return bool(user.can_access_workspace(skill.workspace))


def visible_skills_q(organization):
    """Skills visible to an org: its own custom skills plus all global builtins."""
    return Q(organization=organization) | Q(organization__isnull=True, is_builtin=True)


def _foreign_workspace(request, workspace):
    """True when the request names a workspace outside its organization."""
    return workspace is None and getattr(request, "workspace", None) is not None


@transaction.atomic
def _create_custom_skill(organization, workspace, slug, data, user):
    # Retired (inactive) built-ins are hidden from lists and slash lookup, so
    # they must not reserve their slug.
    if Skill.no_workspace_objects.filter(
        organization__isnull=True, is_builtin=True, is_active=True, slug=slug
    ).exists():
        return None

    fields = {**data, "created_by": user}
    # The slug is reserved across the organization. Only read the conflicting
    # ID here; replacement is limited to a deleted custom skill in this workspace.
    skill, created = Skill._base_manager.only("id").get_or_create(
        organization=organization,
        slug=slug,
        defaults={"workspace": workspace, **fields},
    )
    if created:
        return skill

    local = Skill.all_objects.filter(
        id=skill.id, organization=organization, workspace=workspace, is_builtin=False
    )
    # Keep references to the deleted skill on its old ID. A leading hyphen
    # keeps the archived slug outside the names produced by slugify().
    if local.filter(slug=slug, deleted=True).update(slug=f"-deleted-{skill.id}"):
        return Skill.objects.create(
            organization=organization, workspace=workspace, slug=slug, **fields
        )
    return None


class SkillListView(FalconAILicenseRequired, APIView):
    """List and create skills."""

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: SkillListResponseSerializer,
            403: FalconErrorResponseSerializer,
        }
    )
    def get(self, request):
        organization = getattr(request, "organization", None)
        workspace = scoped_workspace(request)

        if not organization or _foreign_workspace(request, workspace):
            return _gm.forbidden_response("Organization and workspace context required")

        # Visible skills = this org's custom skills + global builtins (org IS NULL).
        # Bypass BaseModelManager's auto-workspace scoping — it excludes rows
        # where organization_id IS NULL, which would hide every global skill.
        skills = Skill.no_workspace_objects.select_related("created_by").filter(
            visible_skills_q(organization),
            is_active=True,
        )

        if workspace:
            skills = skills.filter(models_workspace_filter(workspace))
        elif not reads_every_workspace(request):
            # Without a workspace: builtins and organization-level skills only.
            skills = skills.filter(workspace__isnull=True)

        serializer = SkillListSerializer(skills, many=True)
        return Response({"status": True, "results": serializer.data})

    @swagger_auto_schema(
        request_body=SkillCreateSerializer,
        responses={
            201: SkillDetailResponseSerializer,
            403: FalconErrorResponseSerializer,
            409: FalconErrorResponseSerializer,
        },
    )
    def post(self, request):
        organization = getattr(request, "organization", None)
        workspace = scoped_workspace(request)

        if not workspace:
            return _gm.forbidden_response("Organization and workspace context required")

        serializer = SkillCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        data = serializer.validated_data
        slug = slugify(data["name"])
        if not slug:
            raise ValidationError(
                {"name": ["Add an ASCII letter or digit to form a slash command."]}
            )

        skill = _create_custom_skill(organization, workspace, slug, data, request.user)
        if skill is None:
            return _gm.custom_error_response(
                status.HTTP_409_CONFLICT,
                f"Skill with slug '{slug}' already exists",
            )

        result_serializer = SkillDetailSerializer(skill)
        return Response(
            {"status": True, "result": result_serializer.data},
            status=status.HTTP_201_CREATED,
        )


class SkillDetailView(FalconAILicenseRequired, APIView):
    """Get, update, or delete a skill."""

    permission_classes = [IsAuthenticated]

    def _get_skill(self, request, skill_id, *, write=False):
        organization = getattr(request, "organization", None)
        workspace = scoped_workspace(request)
        # Changing a skill needs a workspace in the organization; reading one
        # without a workspace stays in the workspaces the caller may read.
        if (
            not organization
            or _foreign_workspace(request, workspace)
            or (write and not workspace)
        ):
            return None, _gm.forbidden_response(
                "Organization and workspace context required"
            )

        filters = visible_skills_q(organization) & Q(id=skill_id)
        if workspace:
            filters &= models_workspace_filter(workspace)
        elif not reads_every_workspace(request):
            filters &= Q(workspace__isnull=True)

        try:
            skill = Skill.no_workspace_objects.select_related(
                "created_by", "organization", "workspace"
            ).get(
                filters,
            )
            return skill, None
        except Skill.DoesNotExist:
            return None, _gm.not_found("Skill not found")

    @swagger_auto_schema(
        responses={
            200: SkillDetailResponseSerializer,
            403: FalconErrorResponseSerializer,
            404: FalconErrorResponseSerializer,
        }
    )
    def get(self, request, skill_id):
        skill, error = self._get_skill(request, skill_id)
        if error:
            return error

        serializer = SkillDetailSerializer(skill)
        return Response({"status": True, "result": serializer.data})

    @validated_request(
        SkillUpdateRequestSerializer,
        responses={
            200: SkillDetailResponseSerializer,
            403: FalconErrorResponseSerializer,
            404: FalconErrorResponseSerializer,
        },
    )
    def patch(self, request, skill_id):
        skill, error = self._get_skill(request, skill_id, write=True)
        if error:
            return error

        # Prevent editing builtin skills
        if skill.is_builtin:
            return _gm.forbidden_response(
                "Cannot edit builtin skills",
            )
        if not _can_manage_skill(request, skill):
            return _gm.forbidden_response(SKILL_MANAGE_DENIED)

        updatable_fields = [
            "name",
            "description",
            "icon",
            "instructions",
            "tool_names",
            "trigger_phrases",
            "is_active",
        ]
        update_fields = []
        for field in updatable_fields:
            if field in request.validated_data:
                setattr(skill, field, request.validated_data[field])
                update_fields.append(field)

        if update_fields:
            update_fields.append("updated_at")
            skill.save(update_fields=update_fields)

        serializer = SkillDetailSerializer(skill)
        return Response({"status": True, "result": serializer.data})

    @swagger_auto_schema(
        responses={
            204: "Skill deleted",
            403: FalconErrorResponseSerializer,
            404: FalconErrorResponseSerializer,
        }
    )
    def delete(self, request, skill_id):
        skill, error = self._get_skill(request, skill_id, write=True)
        if error:
            return error

        if skill.is_builtin:
            return _gm.forbidden_response(
                "Cannot delete builtin skills",
            )
        if not _can_manage_skill(request, skill):
            return _gm.forbidden_response(SKILL_MANAGE_DENIED)

        skill.delete()
        return Response({"status": True}, status=status.HTTP_204_NO_CONTENT)


def models_workspace_filter(workspace):
    """Return a Q filter for skills visible in a workspace.

    Includes builtin (workspace=NULL) and workspace-scoped skills.
    """
    from django.db.models import Q

    return Q(workspace=workspace) | Q(workspace__isnull=True)


def usable_skill(organization, workspace, skill_id):
    """The active skill a chat in this workspace may run, or None.

    Same workspace scope as the skills REST endpoints.
    """
    from django.db.models import Q

    skills = Skill.no_workspace_objects.filter(
        Q(organization=organization) | Q(organization__isnull=True, is_builtin=True),
        id=skill_id,
        is_active=True,
    )
    if workspace:
        skills = skills.filter(models_workspace_filter(workspace))
    return skills.first()
