from rest_framework import serializers

from model_hub.serializers.dataset_share import (
    DatasetPublicColumnSerializer,
    DatasetPublicRowsSerializer,
)
from tfc.utils.api_serializers import ApiTextErrorResponseSerializer
from tfc.utils.email_fields import IDNAEmailField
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
    (ResourceType.TRACE.value, ResourceType.TRACE.label),
    (ResourceType.DASHBOARD.value, ResourceType.DASHBOARD.label),
    (ResourceType.PROJECT.value, ResourceType.PROJECT.label),
    (ResourceType.CALL_EXECUTION.value, ResourceType.CALL_EXECUTION.label),
    (ResourceType.ERROR_FEED_ISSUE.value, ResourceType.ERROR_FEED_ISSUE.label),
    (ResourceType.DATASET.value, ResourceType.DATASET.label),
]


def _access_user_in_organization(access):
    """True when the linked user is an active member of the link's organization."""
    user = getattr(access, "user", None)
    link = getattr(access, "shared_link", None)
    organization = getattr(link, "organization", None)
    if user is None or organization is None or not user.is_active:
        return False
    return user.get_membership_level(organization) is not None


class SharedLinkAccessSerializer(serializers.ModelSerializer):
    class Meta:
        model = SharedLinkAccess
        fields = ["id", "email", "user", "granted_by", "created_at"]
        read_only_fields = ["id", "user", "granted_by", "created_at"]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if data.get("user") is not None and not _access_user_in_organization(instance):
            data["user"] = None
        return data


class SharedLinkListSerializer(serializers.ModelSerializer):
    access_count = serializers.SerializerMethodField()
    share_url = serializers.SerializerMethodField()

    class Meta:
        model = SharedLink
        fields = [
            "id",
            "resource_type",
            "resource_id",
            "token",
            "access_type",
            "is_active",
            "expires_at",
            "created_by",
            "created_at",
            "access_count",
            "share_url",
        ]
        read_only_fields = fields

    def get_access_count(self, obj):
        return obj.access_list.filter(deleted=False).count()

    def get_share_url(self, obj):
        # A stored trace or session link holds no token, so it has no URL.
        if not obj.token:
            return None
        request = self.context.get("request")
        if request:
            return request.build_absolute_uri(f"/shared/{obj.token}")
        return f"/shared/{obj.token}"


class SharedLinkCreateSerializer(serializers.Serializer):
    resource_type = serializers.ChoiceField(
        choices=SUPPORTED_SHARED_RESOURCE_TYPE_CHOICES
    )
    resource_id = serializers.CharField(max_length=255)
    access_type = serializers.ChoiceField(
        choices=AccessType.choices, default=AccessType.RESTRICTED
    )
    expires_at = serializers.DateTimeField(required=False, allow_null=True)
    emails = serializers.ListField(
        child=IDNAEmailField(),
        required=False,
        default=list,
        help_text="Emails to grant access to (for restricted links).",
    )
    project_id = serializers.UUIDField(required=False, allow_null=True)
    # Dataset links only: they are public, close after a number of days that the
    # workspace sharing policy allows, and always show the latest rows.
    expires_in_days = serializers.IntegerField(
        required=False,
        help_text="Dataset links only, and required there: 1 to 30 days.",
    )
    column_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        help_text="Dataset links only, and required there: the columns to show.",
    )
    version = serializers.CharField(
        required=False, help_text='Dataset links only: "latest".'
    )
    include = serializers.DictField(
        required=False,
        help_text='Dataset links only: {"rows": true}.',
    )

    def validate(self, attrs):
        if (
            attrs.get("project_id")
            and attrs["resource_type"] != ResourceType.TRACE.value
        ):
            raise serializers.ValidationError(
                {"project_id": "Only trace links take a project."}
            )
        return attrs


class SharedLinkUpdateSerializer(serializers.Serializer):
    access_type = serializers.ChoiceField(choices=AccessType.choices, required=False)
    is_active = serializers.BooleanField(required=False)
    expires_at = serializers.DateTimeField(required=False, allow_null=True)


class AddAccessSerializer(serializers.Serializer):
    emails = serializers.ListField(child=IDNAEmailField(), min_length=1)


class SharedLinkDetailSerializer(serializers.ModelSerializer):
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
            "access_type",
            "is_active",
            "expires_at",
            "created_by",
            "created_at",
            "access_list",
            "share_url",
        ]
        read_only_fields = fields

    def get_share_url(self, obj):
        # A trace or session link has a URL only in the response that issues
        # its token; once stored it holds no token, so it has none.
        if not obj.token:
            return None
        request = self.context.get("request")
        if request:
            return request.build_absolute_uri(f"/shared/{obj.token}")
        return f"/shared/{obj.token}"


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
    trace = SharedLinkResolvedTraceSerializer(required=False)
    observation_spans = serializers.ListField(
        child=serializers.JSONField(), required=False
    )
    summary = SharedLinkResolvedSummarySerializer(required=False)
    spans_truncated = serializers.BooleanField(
        required=False,
        help_text="True when the trace holds more spans than are served here; "
        "the earliest ones are.",
    )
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
    # A dataset link: one page of its visible columns and rows.
    expires_at = serializers.DateTimeField(required=False)
    shared_by = serializers.DictField(child=serializers.CharField(), required=False)
    columns = DatasetPublicColumnSerializer(many=True, required=False)
    rows = DatasetPublicRowsSerializer(required=False)


class SharedLinkResolveResponseSerializer(serializers.Serializer):
    resource_type = serializers.ChoiceField(choices=ResourceType.choices)
    resource_id = serializers.CharField(
        required=False,
        help_text="Identifier of the resolved resource; omitted for dashboard and "
        "dataset links.",
    )
    access_type = serializers.ChoiceField(choices=AccessType.choices)
    data = SharedLinkResolvedDataSerializer()


class SharedLinkResolveErrorSerializer(ApiTextErrorResponseSerializer):
    pass


class SharedIssueTraceQuerySerializer(serializers.Serializer):
    cluster_id = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Optional Error Feed cluster ID; responses remain restricted to the shared issue.",
    )
