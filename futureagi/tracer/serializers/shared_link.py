from drf_yasg import openapi
from drf_yasg.inspectors import FieldInspector, NotHandled
from rest_framework import serializers

from model_hub.serializers.dataset_share import (
    DatasetPublicIncludeSerializer,
    DatasetPublicLinkSerializer,
)
from tfc.utils.api_serializers import ApiTextErrorResponseSerializer
from tracer.models.shared_link import (
    AccessType,
    ResourceType,
    SharedLink,
    SharedLinkAccess,
)
from tracer.serializers.feed import (
    FeedDetailCoreSerializer,
    FeedSidebarSerializer,
    OverviewResponseSerializer,
    TracesTabResponseSerializer,
    TrendsTabResponseSerializer,
)

SUPPORTED_SHARED_RESOURCE_TYPE_CHOICES = [
    (ResourceType.DATASET.value, ResourceType.DATASET.label),
    (ResourceType.TRACE.value, ResourceType.TRACE.label),
    (ResourceType.DASHBOARD.value, ResourceType.DASHBOARD.label),
    (ResourceType.PROJECT.value, ResourceType.PROJECT.label),
    (ResourceType.CALL_EXECUTION.value, ResourceType.CALL_EXECUTION.label),
    (ResourceType.ERROR_FEED_ISSUE.value, ResourceType.ERROR_FEED_ISSUE.label),
    (ResourceType.SESSION.value, ResourceType.SESSION.label),
]


class SharedLinkAccessSerializer(serializers.ModelSerializer):
    class Meta:
        model = SharedLinkAccess
        fields = ["id", "email", "user", "granted_by", "created_at"]
        read_only_fields = ["id", "user", "granted_by", "created_at"]


class SharedLinkTokenSerializer(serializers.ModelSerializer):
    token = serializers.SerializerMethodField()
    share_url = serializers.SerializerMethodField()

    def get_token(self, obj):
        if obj.resource_type in (ResourceType.TRACE, "session"):
            # Only create/rotate explicitly supply the freshly issued bearer.
            return self.context.get("issued_token")
        return obj.token

    def get_share_url(self, obj):
        token = self.get_token(obj)
        if not token:
            return None
        path = f"/shared/{token}"
        request = self.context.get("request")
        return request.build_absolute_uri(path) if request else path


class SharedLinkListSerializer(SharedLinkTokenSerializer):
    access_count = serializers.SerializerMethodField()

    class Meta:
        model = SharedLink
        fields = [
            "id",
            "resource_type",
            "resource_id",
            "token",
            "token_revision",
            "access_type",
            "is_active",
            "revoked_at",
            "expires_at",
            "created_by",
            "created_at",
            "access_count",
            "share_url",
        ]
        read_only_fields = fields

    def get_access_count(self, obj):
        return obj.access_list.filter(deleted=False).count()


class SharedLinkCreateSerializer(serializers.Serializer):
    expires_in_days = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=30,
    )
    version = serializers.ChoiceField(choices=["frozen", "latest"], required=False)
    include = DatasetPublicIncludeSerializer(required=False)
    resource_type = serializers.ChoiceField(
        choices=SUPPORTED_SHARED_RESOURCE_TYPE_CHOICES
    )
    resource_id = serializers.CharField(max_length=255)
    access_type = serializers.ChoiceField(
        choices=AccessType.choices, default=AccessType.RESTRICTED
    )
    expires_at = serializers.DateTimeField(required=False, allow_null=True)
    emails = serializers.ListField(
        child=serializers.EmailField(),
        required=False,
        default=list,
        help_text="Emails to grant access to (for restricted links).",
    )


class SharedLinkUpdateSerializer(serializers.Serializer):
    access_type = serializers.ChoiceField(choices=AccessType.choices, required=False)
    is_active = serializers.BooleanField(required=False)
    expires_at = serializers.DateTimeField(required=False, allow_null=True)


class AddAccessSerializer(serializers.Serializer):
    emails = serializers.ListField(child=serializers.EmailField(), min_length=1)


class SharedLinkDetailSerializer(SharedLinkTokenSerializer):
    """Full detail including ACL list."""

    access_list = SharedLinkAccessSerializer(many=True, read_only=True)
    share_url = serializers.SerializerMethodField()

    class Meta:
        model = SharedLink
        fields = [
            "id",
            "resource_type",
            "resource_id",
            "token",
            "token_revision",
            "access_type",
            "is_active",
            "revoked_at",
            "expires_at",
            "created_by",
            "created_at",
            "access_list",
            "share_url",
        ]
        read_only_fields = fields


class SharedLinkResolvedTraceSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    project_id = serializers.CharField()
    input = serializers.JSONField(required=False, allow_null=True)
    output = serializers.JSONField(required=False, allow_null=True)
    metadata = serializers.JSONField(required=False, allow_null=True)
    tags = serializers.JSONField(required=False, allow_null=True)
    created_at = serializers.CharField(required=False, allow_null=True)


class SharedLinkResolvedSummarySerializer(serializers.Serializer):
    total_spans = serializers.IntegerField(required=False)


class SharedLinkResolvedDataSerializer(serializers.Serializer):
    version = serializers.JSONField(required=False)
    shared_by = serializers.JSONField(required=False)
    expires_at = serializers.DateTimeField(required=False)
    columns = serializers.ListField(child=serializers.JSONField(), required=False)
    rows = serializers.JSONField(required=False)
    experiments = serializers.JSONField(required=False)
    feedback = serializers.JSONField(required=False)
    trace = SharedLinkResolvedTraceSerializer(required=False)
    observation_spans = serializers.ListField(
        child=serializers.JSONField(), required=False
    )
    summary = SharedLinkResolvedSummarySerializer(required=False)
    id = serializers.CharField(required=False)
    name = serializers.CharField(required=False)
    trace_type = serializers.CharField(required=False)
    model_type = serializers.CharField(required=False)
    metadata = serializers.JSONField(required=False, allow_null=True)
    config = serializers.JSONField(required=False, allow_null=True)
    session_config = serializers.JSONField(required=False, allow_null=True)
    tags = serializers.JSONField(required=False, allow_null=True)
    organization = serializers.CharField(required=False)
    url_path = serializers.CharField(required=False)
    description = serializers.CharField(required=False, allow_blank=True)
    workspace = serializers.CharField(required=False)
    created_by = serializers.JSONField(required=False, allow_null=True)
    updated_by = serializers.JSONField(required=False, allow_null=True)
    created_at = serializers.CharField(required=False, allow_null=True)
    updated_at = serializers.CharField(required=False, allow_null=True)
    widgets = serializers.ListField(child=serializers.JSONField(), required=False)
    widget_count = serializers.IntegerField(required=False)
    issue = FeedDetailCoreSerializer(required=False)
    overview = OverviewResponseSerializer(required=False, allow_null=True)
    traces = TracesTabResponseSerializer(required=False, allow_null=True)
    trends = TrendsTabResponseSerializer(required=False, allow_null=True)
    sidebar = FeedSidebarSerializer(required=False, allow_null=True)


class SharedLinkResolveResponseSerializer(serializers.Serializer):
    resource_type = serializers.ChoiceField(choices=ResourceType.choices)
    resource_id = serializers.CharField()
    access_type = serializers.ChoiceField(choices=AccessType.choices)
    data = SharedLinkResolvedDataSerializer()


class SharedLinkResolveErrorSerializer(ApiTextErrorResponseSerializer):
    pass


class SharedLinkCreatorField(serializers.JSONField):
    """A dataset person object or the legacy user UUID, never object-only."""


class SharedLinkCreatorInspector(FieldInspector):
    def field_to_swagger_object(
        self, field, swagger_object_type, use_references, **kwargs
    ):
        if not isinstance(field, SharedLinkCreatorField):
            return NotHandled
        schema = openapi.Schema(
            type=openapi.TYPE_OBJECT,
            description=(
                "Dataset: {id: UUID, name: string|null}; other resources: UUID."
            ),
        )
        # Swagger 2 has no union type. An unconstrained schema preserves both
        # existing wire types instead of incorrectly declaring object-only.
        del schema["type"]
        return schema


class SharedLinkWireSerializer(DatasetPublicLinkSerializer):
    """Swagger 2 union: dataset fields or the unchanged generic link fields.

    created_by is a person for datasets and a user UUID for other resources.
    DatasetPublicLink is the exact dataset variant; generic detail/list keep
    their existing serializers. Optional variant fields are never fabricated.
    """

    resource_type = serializers.ChoiceField(choices=ResourceType.choices)
    resource_id = serializers.CharField()
    access_type = serializers.ChoiceField(choices=AccessType.choices)
    created_by = SharedLinkCreatorField(allow_null=True)
    expires_at = serializers.DateTimeField(allow_null=True)
    is_active = serializers.BooleanField(required=False)
    access_count = serializers.IntegerField(required=False)
    access_list = SharedLinkAccessSerializer(many=True, required=False)
    share_url = serializers.CharField(required=False)

    def get_fields(self):
        fields = super().get_fields()
        common = {
            "id",
            "resource_type",
            "resource_id",
            "access_type",
            "created_by",
            "created_at",
            "expires_at",
        }
        for name, field in fields.items():
            if name not in common:
                field.required = False
        return fields


class SharedLinkMutationResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = SharedLinkWireSerializer()


class SharedLinkListingResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = SharedLinkWireSerializer(many=True)


class SharedLinkRevokeResultSerializer(SharedLinkWireSerializer):
    message = serializers.CharField(required=False)

    def get_fields(self):
        fields = super().get_fields()
        for field in fields.values():
            field.required = False
        return fields


class SharedLinkRevokeResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = SharedLinkRevokeResultSerializer()
