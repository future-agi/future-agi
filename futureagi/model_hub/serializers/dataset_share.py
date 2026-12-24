from rest_framework import serializers

PERMS = ["view", "download", "edit", "run"]
LEVELS = ["none", "view", "view_download", "edit", "edit_run", "manage"]
LABELS = ["No access", "View", "View and download", "Edit", "Edit and run", "Manage"]
WORKSPACE_CHOICES = "Choose one of: " + ", ".join(LABELS[-2::-1]) + "."
GRANT_CHOICES = "Choose one of: " + ", ".join(LABELS[::-1]) + "."


class DatasetShareGrantInputSerializer(serializers.Serializer):
    def to_internal_value(self, data):
        if isinstance(data, dict) and set(data) - {"user_id", "level"}:
            raise serializers.ValidationError("Unknown field.")
        return super().to_internal_value(data)

    user_id = serializers.UUIDField(
        error_messages=dict.fromkeys(
            ["invalid", "null", "required"],
            "Only members of this workspace can be given access.",
        )
    )
    level = serializers.ChoiceField(
        choices=LEVELS,
        allow_null=True,
        error_messages=dict.fromkeys(
            ["invalid_choice", "required"],
            GRANT_CHOICES,
        ),
    )


class DatasetAccessUpdateSerializer(serializers.Serializer):
    workspace_level = serializers.ChoiceField(
        choices=LEVELS[:-1],
        required=False,
        error_messages=dict.fromkeys(
            ["invalid_choice", "null"],
            WORKSPACE_CHOICES,
        ),
    )
    grants = DatasetShareGrantInputSerializer(  # type: ignore[call-arg]
        many=True,
        required=False,
        max_length=1000,
    )
    dismiss_requests = serializers.ListField(
        child=serializers.CharField(max_length=100),
        required=False,
        max_length=1000,
    )


class DatasetAccessRequestSerializer(serializers.Serializer):
    request = serializers.ChoiceField(
        choices=PERMS,
        error_messages={
            "invalid_choice": "Ask for one of: view, download, edit, run.",
            "required": "Ask for one of: view, download, edit, run.",
            "null": "Ask for one of: view, download, edit, run.",
        },
    )


class SharingPolicyUpdateSerializer(serializers.Serializer):
    public_links = serializers.BooleanField(required=False)
    max_days = serializers.IntegerField(
        min_value=1,
        max_value=30,
        required=False,
        error_messages=dict.fromkeys(
            ["invalid", "null", "min_value", "max_value"],
            "Links can last 1 to 30 days.",
        ),
    )

    def to_internal_value(self, data):
        if isinstance(data, dict) and "public_links" in data:
            if type(data["public_links"]) is not bool:
                raise serializers.ValidationError("public_links is true or false.")
        return super().to_internal_value(data)


class DatasetSharePersonSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField(allow_null=True, allow_blank=True)


class DatasetShareMemberSerializer(DatasetSharePersonSerializer):
    email = serializers.EmailField(allow_null=True, allow_blank=True)


class DatasetShareLevelSerializer(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField()  # type: ignore[assignment]
    perms = serializers.ListField(child=serializers.CharField())


class DatasetShareGrantSerializer(serializers.Serializer):
    user = DatasetShareMemberSerializer()
    level = serializers.CharField()
    granted_by = DatasetSharePersonSerializer()
    granted_at = serializers.DateTimeField()


class DatasetSharePendingRequestSerializer(serializers.Serializer):
    id = serializers.CharField()
    user = DatasetShareMemberSerializer()
    perm = serializers.CharField()
    at = serializers.DateTimeField()


class DatasetSharePermissionsSerializer(serializers.Serializer):
    view = serializers.BooleanField()
    download = serializers.BooleanField()
    edit = serializers.BooleanField()
    run = serializers.BooleanField()
    manage = serializers.BooleanField()


class DatasetShareMeSerializer(serializers.Serializer):
    user_id = serializers.UUIDField()
    name = serializers.CharField(allow_null=True, allow_blank=True)
    role = serializers.CharField()
    level = serializers.CharField()
    via = serializers.CharField()
    perms = DatasetSharePermissionsSerializer()
    requestable = serializers.ListField(child=serializers.CharField())


class DatasetAccessResponseSerializer(serializers.Serializer):
    dataset_id = serializers.UUIDField()
    dataset_name = serializers.CharField(allow_null=True, allow_blank=True)
    workspace = DatasetSharePersonSerializer()
    workspace_level = serializers.CharField()
    levels = DatasetShareLevelSerializer(many=True)
    grant_levels = DatasetShareLevelSerializer(many=True)
    grants = DatasetShareGrantSerializer(many=True)
    requests = DatasetSharePendingRequestSerializer(many=True)
    me = DatasetShareMeSerializer()
    can_manage = serializers.BooleanField()
    ask = DatasetSharePersonSerializer(many=True)


class AccessRequestedResponseSerializer(serializers.Serializer):
    requested = serializers.BooleanField()
    request_id = serializers.CharField()


class SharingPolicyResponseSerializer(serializers.Serializer):
    workspace_id = serializers.UUIDField()
    workspace_name = serializers.CharField()
    public_links = serializers.BooleanField()
    max_days = serializers.IntegerField()
    max_days_limit = serializers.IntegerField()
    expiry_choices = serializers.ListField(child=serializers.IntegerField())
    default_expiry_days = serializers.IntegerField()
    active_links = serializers.IntegerField(required=False)
    can_edit = serializers.BooleanField()
    updated_by = DatasetSharePersonSerializer(allow_null=True)
    updated_at = serializers.DateTimeField(allow_null=True)


def _refuse_unknown_fields(serializer, data):
    if isinstance(data, dict) and (unknown := set(data) - set(serializer.fields)):
        raise serializers.ValidationError(
            {str(key): ["Unknown field."] for key in unknown}
        )


class DatasetPublicIncludeSerializer(serializers.Serializer):
    rows = serializers.BooleanField(default=True)
    experiments = serializers.BooleanField(default=False)
    feedback = serializers.BooleanField(default=False)

    def to_internal_value(self, data):
        _refuse_unknown_fields(self, data)
        return super().to_internal_value(data)

    def validate_rows(self, value):
        if not value:
            raise serializers.ValidationError("Dataset links always include rows.")
        return value

    def validate(self, attrs):
        # Refused, never dropped: the link would show less than was asked for.
        if attrs.get("experiments") or attrs.get("feedback"):
            raise serializers.ValidationError(
                "Dataset links show rows only, not experiments or feedback."
            )
        return attrs


class DatasetPublicLinkInputSerializer(serializers.Serializer):
    resource_type = serializers.ChoiceField(choices=["dataset"])
    resource_id = serializers.UUIDField()
    access_type = serializers.ChoiceField(choices=["public"])
    expires_in_days = serializers.IntegerField(min_value=1, max_value=30)
    # Named one by one: a column is never published by default.
    column_ids = serializers.ListField(
        child=serializers.UUIDField(), min_length=1, max_length=1000
    )
    # A link shows the dataset's rows as they are when it is opened.
    version = serializers.ChoiceField(
        choices=["latest"],
        default="latest",
        error_messages={
            "invalid_choice": "Dataset links always show the latest rows.",
        },
    )
    include = DatasetPublicIncludeSerializer(required=False)

    def to_internal_value(self, data):
        _refuse_unknown_fields(self, data)
        return super().to_internal_value(data)


class DatasetPublicLinkSerializer(serializers.Serializer):
    """What a dataset link has besides the fields of every shared link."""

    url_path = serializers.CharField(allow_null=True)
    expires_at = serializers.DateTimeField()
    expires_at_requested = serializers.DateTimeField(required=False)
    expires_in_days = serializers.IntegerField(allow_null=True)
    version = serializers.ChoiceField(choices=["latest"])
    include = DatasetPublicIncludeSerializer()
    column_names = serializers.ListField(child=serializers.CharField())
    revoked_at = serializers.DateTimeField(allow_null=True)
    views = serializers.IntegerField()
    last_opened_at = serializers.DateTimeField(allow_null=True)
    state = serializers.ChoiceField(choices=["active", "expired", "revoked"])
    opens = serializers.BooleanField()


class DatasetPublicPageQuerySerializer(serializers.Serializer):
    page = serializers.IntegerField(min_value=1, required=False)
    search = serializers.CharField(max_length=200, required=False, allow_blank=True)


class DatasetPublicColumnSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField(allow_blank=True)
    data_type = serializers.CharField(allow_null=True)


class DatasetPublicRowSerializer(serializers.Serializer):
    row_id = serializers.UUIDField()
    n = serializers.IntegerField()
    values = serializers.DictField(child=serializers.CharField(allow_null=True))


class DatasetPublicRowsSerializer(serializers.Serializer):
    total = serializers.IntegerField()
    page = serializers.IntegerField()
    page_size = serializers.IntegerField()
    items = DatasetPublicRowSerializer(many=True)
