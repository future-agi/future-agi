from django.contrib.auth.password_validation import (
    validate_password as django_validate_password,
)
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import models
from rest_framework import serializers

from accounts.models import User
from accounts.models.waitlist import WaitlistNeededBy, WaitlistStage
from accounts.serializers.organization import OrganizationSerializer
from tfc.constants.roles import OrganizationRoles
from tfc.utils.email_fields import IDNAEmailField


class UpdateUserSerializer(serializers.Serializer):
    user_id = serializers.UUIDField()
    email = IDNAEmailField(required=False)
    name = serializers.CharField(required=False)
    organization_role = serializers.ChoiceField(
        choices=OrganizationRoles.choices, required=False
    )


class UserSignupSerializer(serializers.ModelSerializer):
    serializer_field_mapping = {
        **serializers.ModelSerializer.serializer_field_mapping,
        models.EmailField: IDNAEmailField,
    }
    company_name = serializers.CharField(write_only=True, allow_blank=True)
    # Stored as User.name, so it has that column's length.
    full_name = serializers.CharField(write_only=True, max_length=255)

    class Meta:
        model = User
        fields = ["email", "full_name", "password", "company_name"]
        # Omitted when the person signs up without one (Cloud form, SSO): the
        # account then gets an unusable password and the welcome email a
        # link to set one.
        extra_kwargs = {"password": {"required": False}}

    def validate(self, attrs):
        password = attrs.get("password")
        if password:
            candidate = User(email=attrs["email"], name=attrs["full_name"])
            try:
                django_validate_password(password, user=candidate)
            except DjangoValidationError as exc:
                raise serializers.ValidationError({"password": exc.messages}) from exc
        return attrs

    def create(self, validated_data):
        validated_data.pop("company_name")
        name = validated_data.pop("full_name")
        password = validated_data.get("password")
        user = User.objects.create_user(
            email=validated_data["email"],
            name=name,
            password=password,
            organization_role=OrganizationRoles.OWNER,
        )
        if not password:
            user.set_unusable_password()
            user.save(update_fields=["password"])
        return user

    def update(self, instance, validated_data):
        raise NotImplementedError("UserSignupSerializer does not support updates.")


class SignupValuesSerializer(UserSignupSerializer):
    """The field and password checks of UserSignupSerializer, without the one
    that requires the address to be unused."""

    email = IDNAEmailField(max_length=254)


class UserSerializer(serializers.ModelSerializer):
    organization = OrganizationSerializer(read_only=True)
    status = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            "id",
            "email",
            "name",
            "organization_role",
            "organization",
            "created_at",
            "status",
            "role",
            "goals",
        ]

    def get_status(self, obj):
        """Get user status with proper invitation state handling"""
        # Check if user is active
        if not obj.is_active:
            return "Inactive"

        # Check if user has been invited but not yet activated
        if obj.invited_by and not obj.is_active:
            return "Request Pending"

        # Check if user is a primary member (has organization)
        if obj.organization:
            return "Active"

        # Check if user is an invited member
        if obj.invited_organizations.exists():
            # Check if any invitation is still active
            try:
                from accounts.models.organization_membership import (
                    OrganizationMembership,
                )

                active_invitations = OrganizationMembership.objects.filter(
                    user=obj, is_active=True
                )
                if active_invitations.exists():
                    return "Request Pending"
                else:
                    return "Request Expired"
            except Exception:
                return "Request Expired"

        return "Active"


class CreateMemberSerializer(serializers.Serializer):
    email = IDNAEmailField(max_length=255, required=True)

    # Support both 'role' (new format) and 'organization_role' (old format) for backward compatibility
    role = serializers.ChoiceField(
        choices=OrganizationRoles.choices,
        required=False,
        allow_null=True,
    )

    organization_role = serializers.ChoiceField(
        choices=[
            OrganizationRoles.OWNER,
            OrganizationRoles.ADMIN,
            OrganizationRoles.MEMBER,
            OrganizationRoles.MEMBER_VIEW_ONLY,
        ],
        required=False,
        allow_null=True,
    )

    name = serializers.CharField(max_length=255, required=True)

    def validate(self, data):
        """Validate that at least one role is provided and it's valid"""
        role = data.get("role") or data.get("organization_role")

        if not role:
            raise serializers.ValidationError(
                "Either 'role' or 'organization_role' must be provided. "
                "Role must be either an organization-level role (owner, admin, member, member_view_only) "
                "or a workspace-level role (workspace_admin, workspace_member, workspace_viewer)"
            )

        # Define valid roles
        organization_level_roles = [
            OrganizationRoles.OWNER,
            OrganizationRoles.ADMIN,
            OrganizationRoles.MEMBER,
            OrganizationRoles.MEMBER_VIEW_ONLY,
        ]
        workspace_level_roles = [
            OrganizationRoles.WORKSPACE_ADMIN,
            OrganizationRoles.WORKSPACE_MEMBER,
            OrganizationRoles.WORKSPACE_VIEWER,
        ]

        # Validate that the role is either organization-level or workspace-level
        if role not in organization_level_roles and role not in workspace_level_roles:
            raise serializers.ValidationError(
                f"Invalid role '{role}'. Must be either an organization-level role "
                f"({', '.join([r.value for r in organization_level_roles])}) "
                f"or a workspace-level role ({', '.join([r.value for r in workspace_level_roles])})"
            )

        # Store the validated role in both fields for consistency
        data["role"] = role
        if role in organization_level_roles:
            data["organization_role"] = role
        else:
            data["organization_role"] = None

        return data


class TeamWorkspaceInputSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255, required=False, allow_blank=True)
    display_name = serializers.CharField(
        max_length=255,
        required=False,
        allow_blank=True,
    )
    description = serializers.CharField(required=False, allow_blank=True)


class TeamCreateRequestSerializer(serializers.Serializer):
    org_name = serializers.CharField(max_length=255, required=False, allow_blank=True)
    workspace = TeamWorkspaceInputSerializer(required=False)
    members = CreateMemberSerializer(many=True, required=False, default=list)


WAITLIST_BUILD_FIELDS = ("building", "stage", "needed_by")


class UserOnboardingSerializer(serializers.Serializer):
    """Serializer for user onboarding data (role and goals).

    Context ``waitlist_profiling`` picks the mode. False: today's contract exactly
    (``goals`` required, build fields unknown). True: ``goals`` optional (role-only
    save) and the build fields, all three or none. No context (schema): every field.
    """

    ROLE_CHOICES = [
        ("Data Scientist", "Data Scientist"),
        ("ML Engineer", "ML Engineer"),
        ("Subject matter expert", "Subject matter expert"),
        ("Product Manager", "Product Manager"),
        ("Business Manager", "Business Manager"),
    ]

    GOAL_CHOICES = [
        ("Uptime monitoring", "Uptime monitoring"),
        ("LLM Observability", "LLM Observability"),
        ("Evaluations", "Evaluations"),
        ("Agent Simulation", "Agent Simulation"),
        ("Prompt Management", "Prompt Management"),
        ("Data Annotation", "Data Annotation"),
    ]

    role = serializers.CharField(max_length=255, required=True)
    goals = serializers.ListField(
        child=serializers.CharField(max_length=255), required=False, allow_empty=True
    )
    building = serializers.CharField(max_length=200, min_length=1, required=False)
    stage = serializers.ChoiceField(choices=WaitlistStage.choices, required=False)
    needed_by = serializers.ChoiceField(
        choices=WaitlistNeededBy.choices, required=False
    )

    def get_fields(self):
        fields = super().get_fields()
        if self.context.get("waitlist_profiling") is False:
            fields["goals"].required = True
            for name in WAITLIST_BUILD_FIELDS:
                fields.pop(name)
        return fields

    def validate(self, attrs):
        present = [name for name in WAITLIST_BUILD_FIELDS if name in attrs]
        if present and len(present) < len(WAITLIST_BUILD_FIELDS):
            raise serializers.ValidationError(
                {
                    name: ["This field is required."]
                    for name in WAITLIST_BUILD_FIELDS
                    if name not in attrs
                }
            )
        return attrs

    def validate_role(self, value):
        """Validate that role is provided and not empty"""
        if not value or not value.strip():
            raise serializers.ValidationError("Role is required")
        return value.strip()

    def validate_goals(self, value):
        """Validate and clean goals list"""
        # Allow empty list
        if not value:
            return []
        # Remove duplicates and strip whitespace
        return list({goal.strip() for goal in value if goal.strip()})
