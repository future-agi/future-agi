"""Strict, bounded wire contracts for rubric result review and capability links."""

from rest_framework import serializers

from model_hub.serializers.annotation_queues import StrictInputSerializer
from model_hub.serializers.dataset_versions import SnapshotInputField
from tfc.utils.serializer_fields import JsonValueField


class EmptyReviewSerializer(StrictInputSerializer):
    pass


class ResultReviewSerializer(StrictInputSerializer):
    name = serializers.CharField(max_length=255)
    instructions = serializers.CharField(max_length=10000, allow_blank=True, default="")
    mode = serializers.ChoiceField(choices=["rubric", "pairwise"])
    # Rubric: the run judged. Pairwise: side A (``run_b_id`` is side B).
    run_id = serializers.UUIDField()
    run_b_id = serializers.UUIDField(required=False)
    blind = serializers.BooleanField(required=False, default=True)
    example_ids = serializers.ListField(
        child=serializers.UUIDField(), min_length=1, max_length=500
    )
    label_ids = serializers.ListField(
        child=serializers.UUIDField(), min_length=1, max_length=20
    )
    queue_id = serializers.UUIDField(required=False)

    def validate(self, attrs):
        for field in ("example_ids", "label_ids"):
            if len(attrs[field]) != len(set(attrs[field])):
                raise serializers.ValidationError(
                    {field: "Duplicate identities are not allowed."}
                )
        if attrs["mode"] == "pairwise":
            if "run_b_id" not in attrs:
                raise serializers.ValidationError(
                    {"run_b_id": "A pairwise review needs a second run."}
                )
            if attrs["run_b_id"] == attrs["run_id"]:
                raise serializers.ValidationError(
                    {"run_b_id": "Pick two different runs."}
                )
            if len(attrs["label_ids"]) != 1:
                raise serializers.ValidationError(
                    {"label_ids": "A pairwise review uses one preference label."}
                )
        elif "run_b_id" in attrs:
            raise serializers.ValidationError(
                {"run_b_id": "Only a pairwise review has a second run."}
            )
        return attrs


class InviteFilterSerializer(StrictInputSerializer):
    key = serializers.ChoiceField(choices=["all"], default="all")
    metric = serializers.CharField(allow_null=True, required=False)


class InviteSampleSerializer(StrictInputSerializer):
    mode = serializers.ChoiceField(choices=["all", "count", "percent"], default="all")
    value = serializers.IntegerField(
        min_value=1, max_value=500, allow_null=True, default=None
    )
    seed = serializers.IntegerField(default=0)
    filter = InviteFilterSerializer(required=False)
    split = serializers.ChoiceField(choices=["same", "split"], default="same")

    def validate(self, attrs):
        mode, value = attrs["mode"], attrs["value"]
        if mode != "all" and value is None:
            raise serializers.ValidationError({"value": "Choose a sample size."})
        if mode == "percent" and value > 100:
            raise serializers.ValidationError(
                {"value": "Percentage must not exceed 100."}
            )
        return attrs


class InviteCreateSerializer(StrictInputSerializer):
    class Meta:
        # accounts.serializers.rbac has an InviteCreateSerializer too.
        ref_name = "ResultReviewInviteCreate"

    emails = serializers.ListField(
        child=serializers.EmailField(max_length=254), min_length=1, max_length=20
    )
    sample = InviteSampleSerializer()
    expires_in_days = serializers.IntegerField(min_value=1, max_value=30)

    def validate_emails(self, value):
        normalized = [email.lower() for email in value]
        if len(normalized) != len(set(normalized)):
            raise serializers.ValidationError("Duplicate emails are not allowed.")
        return normalized


class InviteQuerySerializer(StrictInputSerializer):
    limit = serializers.IntegerField(min_value=1, max_value=100, default=100)
    offset = serializers.IntegerField(min_value=0, max_value=10000, default=0)


class InviteApproveSerializer(StrictInputSerializer):
    approve = serializers.BooleanField()

    def validate_approve(self, value):
        if value is not True:
            raise serializers.ValidationError("Expected true.")
        return value


class ReviewValueSerializer(StrictInputSerializer):
    label_id = serializers.UUIDField()
    value = serializers.JSONField()
    notes = serializers.CharField(max_length=2000, allow_blank=True, required=False)


class ReviewSubmitSerializer(StrictInputSerializer):
    values = ReviewValueSerializer(many=True, min_length=1, max_length=20)  # type: ignore[call-arg]


class ResultReviewCapabilitiesSerializer(serializers.Serializer):
    modes = serializers.ListField(
        child=serializers.ChoiceField(choices=["rubric", "pairwise"])
    )
    max_items = serializers.IntegerField()
    outside_reviews = serializers.BooleanField()
    corrections = serializers.BooleanField()


class ResultReviewCapabilitiesResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ResultReviewCapabilitiesSerializer()


class ResultReviewCreatedSerializer(serializers.Serializer):
    queue_id = serializers.UUIDField()
    name = serializers.CharField()
    added = serializers.IntegerField()
    item_ids = serializers.ListField(child=serializers.UUIDField())


class ResultReviewCreatedResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ResultReviewCreatedSerializer()


class ResultReviewProgressSerializer(serializers.Serializer):
    done = serializers.IntegerField()
    total = serializers.IntegerField()


class ResultReviewInviteSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    email = serializers.EmailField()
    status = serializers.ChoiceField(choices=["active", "done", "expired", "revoked"])
    progress = ResultReviewProgressSerializer()
    expires_at = serializers.DateTimeField()
    last_seen_at = serializers.DateTimeField(allow_null=True)
    url_path = serializers.CharField(allow_null=True)


class ReviewInviteDefaultsSerializer(serializers.Serializer):
    expires_in_days = serializers.IntegerField()
    seed = serializers.IntegerField()
    percent = serializers.IntegerField()


class ReviewInvitePolicySerializer(serializers.Serializer):
    org_name = serializers.CharField()
    expiry_days = serializers.ListField(child=serializers.IntegerField())
    defaults = ReviewInviteDefaultsSerializer()
    requires_approval = serializers.BooleanField()


class ReviewInviteSamplingFilterSerializer(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField()  # type: ignore[assignment]
    count = serializers.IntegerField()


class ReviewInviteSamplingSerializer(serializers.Serializer):
    filters = ReviewInviteSamplingFilterSerializer(many=True)


class ReviewInvitesCreatedSerializer(serializers.Serializer):
    invites = ResultReviewInviteSerializer(many=True)
    pending_approval = serializers.BooleanField()


class ReviewInvitesCreatedResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ReviewInvitesCreatedSerializer()


class ReviewInvitesPageSerializer(serializers.Serializer):
    invites = ResultReviewInviteSerializer(many=True)
    total = serializers.IntegerField()
    offset = serializers.IntegerField()
    limit = serializers.IntegerField()
    pending_approval = serializers.BooleanField()
    policy = ReviewInvitePolicySerializer()
    sampling = ReviewInviteSamplingSerializer()
    can_invite = serializers.BooleanField()
    can_approve = serializers.BooleanField()


class ReviewInvitesPageResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ReviewInvitesPageSerializer()


class ReviewInviteDetailSerializer(serializers.Serializer):
    invite = ResultReviewInviteSerializer()


class ReviewInviteDetailResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ReviewInviteDetailSerializer()


class ReviewInviteRevokedSerializer(serializers.Serializer):
    revoked = serializers.BooleanField()


class ReviewInviteRevokedResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ReviewInviteRevokedSerializer()


class PublicReviewLabelSettingsSerializer(serializers.Serializer):
    # Only settings projected for the label's type are present. Categorical
    # options carry user-defined metadata in addition to their display label.
    kind = serializers.CharField(required=False)
    options = serializers.ListField(
        child=serializers.DictField(child=JsonValueField(allow_null=True)),
        required=False,
    )
    multi_choice = serializers.BooleanField(required=False)
    min = serializers.FloatField(required=False)
    max = serializers.FloatField(required=False)
    step_size = serializers.FloatField(required=False)
    display_type = serializers.CharField(required=False)
    no_of_stars = serializers.IntegerField(required=False)
    min_length = serializers.IntegerField(required=False)
    max_length = serializers.IntegerField(required=False)
    placeholder = serializers.CharField(required=False, allow_blank=True)


class PublicReviewLabelSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    type = serializers.CharField()
    allow_notes = serializers.BooleanField()
    settings = PublicReviewLabelSettingsSerializer()


class PublicReviewQueueSerializer(serializers.Serializer):
    instructions = serializers.CharField(allow_blank=True, allow_null=True)
    labels = PublicReviewLabelSerializer(many=True)


class PublicReviewPageSerializer(serializers.Serializer):
    org_name = serializers.CharField()
    dataset_name = serializers.CharField()
    expires_at = serializers.DateTimeField()
    progress = ResultReviewProgressSerializer()
    item_ids = serializers.ListField(child=serializers.UUIDField())
    next_item_id = serializers.UUIDField(allow_null=True)
    queue = PublicReviewQueueSerializer()


class PublicReviewPageResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = PublicReviewPageSerializer()


class PublicReviewCandidateSerializer(serializers.Serializer):
    slot = serializers.IntegerField()
    # Pairwise only: which side of the preference label this response is.
    side = serializers.ChoiceField(choices=["A", "B"], required=False)
    status = serializers.ChoiceField(choices=["completed"])
    output = JsonValueField(allow_null=True)


class PublicReviewContentSerializer(serializers.Serializer):
    # Snapshot values preserve the dataset's original JSON types.
    input = SnapshotInputField()
    expected = JsonValueField(allow_null=True)
    output = JsonValueField(allow_null=True, required=False)
    mode = serializers.ChoiceField(choices=["rubric", "pairwise"])
    candidates = PublicReviewCandidateSerializer(many=True)


class PublicReviewAnswerSerializer(ReviewSubmitSerializer):
    class Meta:
        # Inline so the unanswered (null) case survives Swagger 2 reference handling.
        ref_name = None


class PublicReviewItemSerializer(serializers.Serializer):
    item_id = serializers.UUIDField()
    index = serializers.IntegerField()
    total = serializers.IntegerField()
    content = PublicReviewContentSerializer()
    labels = PublicReviewLabelSerializer(many=True)
    my_answer = PublicReviewAnswerSerializer(allow_null=True)


class PublicReviewItemResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = PublicReviewItemSerializer()


class PublicReviewSavedSerializer(serializers.Serializer):
    saved = serializers.BooleanField()
    progress = ResultReviewProgressSerializer()
    next_item_id = serializers.UUIDField(allow_null=True)


class PublicReviewSavedResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = PublicReviewSavedSerializer()
