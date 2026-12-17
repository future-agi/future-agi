"""Browser request shapes for hosted HTTP evaluators."""

from rest_framework import serializers


class RemoteAuthSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(
        choices=("none", "hmac", "bearer", "oauth", "header"), default="hmac"
    )
    token = serializers.CharField(
        required=False, min_length=16, max_length=8192, write_only=True
    )
    header_name = serializers.RegexField(
        r"^[A-Za-z0-9-]+$", required=False, max_length=100
    )
    oauth = serializers.DictField(required=False)


class RemoteOutputSerializer(serializers.Serializer):
    type = serializers.ChoiceField(
        choices=("score", "pass_fail", "choice"), default="score"
    )
    score_field = serializers.CharField(default="score", max_length=200)
    reason_field = serializers.CharField(
        default="reason", allow_blank=True, max_length=200
    )
    choices = serializers.ListField(
        child=serializers.DictField(), required=False, max_length=100
    )


class RemoteDefinitionSerializer(serializers.Serializer):
    url = serializers.CharField(max_length=2048)
    auth = RemoteAuthSerializer(required=False, default=dict)
    mapping = serializers.DictField(
        child=serializers.CharField(max_length=200), default=dict
    )
    output = RemoteOutputSerializer(required=False, default=dict)
    timeout_ms = serializers.IntegerField(
        min_value=5000, max_value=30000, default=15000
    )
    retries = serializers.IntegerField(min_value=0, max_value=3, default=0)
    retry_on = serializers.ListField(
        child=serializers.ChoiceField(choices=("429", "5xx", "timeout")),
        default=list,
    )
    calls_at_a_time = serializers.IntegerField(min_value=1, max_value=8, default=1)
    send = serializers.ChoiceField(choices=("row", "trace"), default="row")


class RemoteSaveSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255, required=False)
    description = serializers.CharField(
        max_length=1000, allow_blank=True, required=False
    )
    remote = RemoteDefinitionSerializer(required=False)
    pass_threshold = serializers.FloatField(min_value=0, max_value=1, required=False)
    rotate_secret = serializers.BooleanField(required=False, default=False)


class RemoteTestSerializer(RemoteSaveSerializer):
    template_id = serializers.UUIDField(required=False)
    dataset_id = serializers.UUIDField(required=False)
    row_id = serializers.UUIDField(required=False)
    inputs = serializers.DictField(required=False, default=dict)
    mapping = serializers.DictField(
        child=serializers.CharField(max_length=200), required=False
    )
    output = serializers.JSONField(required=False, default="")


class RemoteScoreRunSerializer(serializers.Serializer):
    run_id = serializers.UUIDField()
    row_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        allow_empty=False,
        max_length=1000,
    )


class RemoteDetailQuerySerializer(serializers.Serializer):
    """``?for=`` adds what one screen needs to the scorer's detail."""

    for_mode = serializers.ChoiceField(
        choices=("score-run", "score-run-calls", "test"),
        required=False,
        help_text=(
            "score-run: settled runs that can be scored; score-run-calls: the "
            "calls a run (or row_ids of it) would make; test: rows to test on."
        ),
    )
    run_id = serializers.UUIDField(required=False)
    row_ids = serializers.CharField(
        required=False,
        max_length=40000,
        help_text="Comma-separated row ids of the run (score-run-calls only).",
    )

    def get_fields(self):
        fields = super().get_fields()
        # ``for`` is a Python keyword, so the field is declared under another name.
        fields["for"] = fields.pop("for_mode")
        return fields


class RemotePublicAuthSerializer(serializers.Serializer):
    kind = serializers.CharField()
    header_name = serializers.CharField(required=False)
    token_last4 = serializers.CharField(required=False)
    client_secret_set = serializers.BooleanField(required=False)
    previous_valid_until = serializers.CharField(required=False)
    oauth = serializers.DictField(required=False)


class RemotePublicDefinitionSerializer(serializers.Serializer):
    url = serializers.CharField()
    auth = RemotePublicAuthSerializer()
    mapping = serializers.DictField(child=serializers.CharField())
    output = serializers.DictField()
    timeout_ms = serializers.IntegerField()
    retries = serializers.IntegerField()
    retry_on = serializers.ListField(child=serializers.CharField())
    calls_at_a_time = serializers.IntegerField()
    send = serializers.CharField()


class RemoteSigningSerializer(serializers.Serializer):
    previous_valid_until = serializers.CharField(allow_null=True)


class RemoteScoreRunCallsSerializer(serializers.Serializer):
    calls = serializers.IntegerField(min_value=0)
    cells = serializers.IntegerField(min_value=0)


class RemoteDetailSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    eval_type = serializers.CharField()
    pass_threshold = serializers.FloatField(allow_null=True)
    remote = RemotePublicDefinitionSerializer()
    version = serializers.CharField()
    host = serializers.CharField(allow_null=True)
    signing = RemoteSigningSerializer()
    signing_secret = serializers.CharField(
        required=False,
        help_text="Shown once, when a signed scorer is created or its secret rotated.",
    )
    score_run_options = serializers.ListField(
        child=serializers.DictField(), required=False
    )
    score_run_calls = RemoteScoreRunCallsSerializer(required=False)
    test_rows = serializers.ListField(child=serializers.DictField(), required=False)


class RemoteDetailResponseSerializer(serializers.Serializer):
    result = RemoteDetailSerializer()


class RemoteTestResultSerializer(serializers.Serializer):
    request = serializers.DictField()
    tries = serializers.ListField(child=serializers.DictField())
    verdict = serializers.DictField(required=False)
    response = serializers.DictField(required=False)


class RemoteTestResponseSerializer(serializers.Serializer):
    result = RemoteTestResultSerializer()


class RemoteJobQueuedSerializer(serializers.Serializer):
    job_id = serializers.UUIDField()
    status = serializers.CharField()


class RemoteScoreRunResponseSerializer(serializers.Serializer):
    result = RemoteJobQueuedSerializer()


class RemoteJobSerializer(serializers.Serializer):
    job_id = serializers.UUIDField()
    status = serializers.ChoiceField(
        choices=("queued", "calling", "scoring", "done", "failed")
    )
    sent = serializers.IntegerField(min_value=0)
    total = serializers.IntegerField(min_value=0)
    failed = serializers.IntegerField(min_value=0)
    result = serializers.DictField()
    error = serializers.CharField(allow_blank=True)


class RemoteJobResponseSerializer(serializers.Serializer):
    result = RemoteJobSerializer()
