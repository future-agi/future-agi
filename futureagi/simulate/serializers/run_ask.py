"""Request and response shapes for asking questions about a run's calls."""

from copy import copy

from drf_yasg import openapi
from drf_yasg.inspectors import NotHandled, ReferencingSerializerInspector
from rest_framework import serializers

from simulate.services.ask_engine import (
    MAX_CATEGORIES,
    MAX_DEFINITION_LENGTH,
    MAX_LABEL_LENGTH,
    MAX_QUESTION_LENGTH,
    SENDABLE_KINDS,
    AnswerType,
)
from simulate.services.ask_selection import MAX_CALLS, MAX_QUESTIONS
from simulate.services.call_evidence import Kind

# The run page offers the whole run or the calls a person ticked; a scenario group
# and a saved filter are the selection service's too, not offered here yet.
SELECTION_KINDS = ("runs", "calls")


class NullableAskRefInspector(ReferencingSerializerInspector):
    """Show a nested serializer these shapes allow to be null as a nullable reference,
    on the property rather than on the shared definition (a bare reference cannot
    carry the null)."""

    def field_to_swagger_object(
        self, field, swagger_object_type, use_references, **kwargs
    ):
        if not (
            use_references
            and swagger_object_type is openapi.Schema
            and isinstance(field, serializers.Serializer)
            and field.allow_null
            and type(field.parent).__module__ == __name__
            and self.get_serializer_ref_name(field)
        ):
            return NotHandled
        # The definition is built from its non-null form, then this use is annotated.
        non_null = copy(field)
        non_null.allow_null = False
        ref = super().field_to_swagger_object(
            non_null, swagger_object_type, use_references, **kwargs
        )
        return {"allOf": [ref], "x-nullable": True}


class AskSelectionSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=SELECTION_KINDS)
    call_ids = serializers.ListField(
        child=serializers.UUIDField(), required=False, max_length=MAX_CALLS
    )
    note = serializers.CharField(
        required=False, allow_blank=True, default="", max_length=500
    )

    def validate(self, attrs):
        if attrs["kind"] == "calls" and not attrs.get("call_ids"):
            raise serializers.ValidationError({"call_ids": "Pick at least one call."})
        return attrs


# What a request may name about one configured eval's mapping: its own inputs are few.
MAX_MAPPING_KEYS = 50
MAX_MAPPING_TEXT = 255


class AskConfiguredEvalRefSerializer(serializers.Serializer):
    """The eval a question runs: its name, and the run's own config of it when the
    person chose it from the run's evals. Only an eval the run offers can be named."""

    name = serializers.CharField(max_length=255, trim_whitespace=True)
    eval_config_id = serializers.UUIDField(required=False)


class AskQuestionSerializer(serializers.Serializer):
    """A typed question (``question``, its answer and ``kinds``), or a configured eval
    (``configured_eval`` and a ``mapping`` of each of its inputs to the one kind it
    reads), never both. The mapping is the one source of an eval's kinds."""

    # The engine's own limits, so a question too long is refused before Check
    # reads anything.
    question = serializers.CharField(
        max_length=MAX_QUESTION_LENGTH, trim_whitespace=True, required=False
    )
    answer_type = serializers.ChoiceField(
        choices=[one.value for one in AnswerType], default=AnswerType.YES_NO.value
    )
    labels = serializers.ListField(
        child=serializers.CharField(max_length=MAX_LABEL_LENGTH),
        required=False,
        default=list,
        max_length=MAX_CATEGORIES,
    )
    descriptions = serializers.DictField(
        child=serializers.CharField(allow_blank=True, max_length=MAX_DEFINITION_LENGTH),
        required=False,
        default=dict,
    )
    # No default: a list sent with a configured eval is then told apart, and refused.
    kinds = serializers.ListField(
        child=serializers.ChoiceField(choices=[one.value for one in Kind]),
        min_length=1,
        required=False,
    )
    configured_eval = AskConfiguredEvalRefSerializer(required=False)
    # Free text on purpose: what is not an input of the eval, or not a kind the step
    # can send, is refused by the one validator with its own code, not here.
    mapping = serializers.DictField(
        child=serializers.CharField(max_length=MAX_MAPPING_TEXT, allow_blank=True),
        required=False,
    )

    _TYPED_ONLY = ("question", "answer_type", "labels", "descriptions")

    def to_internal_value(self, data):
        attrs = super().to_internal_value(data)
        # Read from what was sent, not from attrs: the typed fields have defaults.
        return self._one_kind_of_question(attrs, data if isinstance(data, dict) else {})

    def _one_kind_of_question(self, attrs, sent):
        if "configured_eval" in attrs:
            clash = [name for name in self._TYPED_ONLY if name in sent]
            if clash:
                raise serializers.ValidationError(
                    dict.fromkeys(
                        clash, "A configured eval has no typed question fields."
                    )
                )
            if "mapping" not in attrs:
                raise serializers.ValidationError(
                    {"mapping": "Say what each input of the eval reads."}
                )
            if len(attrs["mapping"]) > MAX_MAPPING_KEYS:
                raise serializers.ValidationError(
                    {"mapping": f"At most {MAX_MAPPING_KEYS} inputs."}
                )
            # ``kinds`` is kept, to be refused with its own code by the engine's step.
            return attrs
        if "mapping" in attrs:
            raise serializers.ValidationError(
                {"mapping": "A typed question has no mapping."}
            )
        missing = {
            name: "This field is required."
            for name in ("question", "kinds")
            if name not in attrs
        }
        if missing:
            raise serializers.ValidationError(missing)
        return attrs


class AskCheckRequestSerializer(serializers.Serializer):
    selection = AskSelectionSerializer()
    questions = serializers.ListField(
        child=AskQuestionSerializer(), min_length=1, max_length=MAX_QUESTIONS
    )


class AskAcceptedSerializer(serializers.Serializer):
    """What the person saw on the check and accepted."""

    requested = serializers.IntegerField(min_value=1)
    credits_estimate = serializers.FloatField(allow_null=True)
    # The check's ``answers``. Required when a question is priced by use (a
    # configured eval): it has no estimate, so this number is what the launch is
    # held to. A launch of typed questions only may leave it out.
    answers = serializers.IntegerField(min_value=0, required=False)
    # Per-question check digests. Required when any question uses a run's eval_config_id
    # so an edit between check and launch is refused as question_changed.
    fingerprints = serializers.ListField(
        child=serializers.CharField(allow_blank=False),
        required=False,
        max_length=MAX_QUESTIONS,
    )


class AskLaunchRequestSerializer(AskCheckRequestSerializer):
    accepted = AskAcceptedSerializer()
    # Made once per check by the page. The same launch sent again (a retry after
    # a lost response) returns the ask it started, instead of a second one.
    launch_key = serializers.UUIDField()


# --- responses ------------------------------------------------------------------------


class AskRefusalSerializer(serializers.Serializer):
    code = serializers.CharField()
    message = serializers.CharField()


class AskEvaluationInputSerializer(serializers.Serializer):
    key = serializers.CharField()
    # The server's name for the key, or the key itself.
    label = serializers.CharField()  # type: ignore[assignment]  # a serializer field, not Field.label
    # What the input starts on, or null where nothing is a sure suggestion.
    kind = serializers.ChoiceField(
        choices=[kind.value for kind in SENDABLE_KINDS], allow_null=True
    )


class AskEvaluationSerializer(serializers.Serializer):
    name = serializers.CharField()
    # Empty when the evaluation has none.
    description = serializers.CharField(allow_blank=True)
    # Set when the evaluation is applied to this run's environment.
    eval_config_id = serializers.UUIDField(allow_null=True)
    inputs = AskEvaluationInputSerializer(many=True)


class AskEvaluationsResponseSerializer(serializers.Serializer):
    evaluations = AskEvaluationSerializer(many=True)
    # Why nothing can be asked with an evaluation (the check's own refusal), or null.
    unavailable = AskRefusalSerializer(allow_null=True)


class AskKindCountsSerializer(serializers.Serializer):
    """How many calls have one kind of evidence, and why the rest are missing."""

    present = serializers.IntegerField()
    not_applicable = serializers.IntegerField()
    # Missing calls by cause (call_evidence.Cause): never uploaded, too large...
    not_captured = serializers.DictField(child=serializers.IntegerField())
    trials_by_cause = serializers.DictField(
        child=serializers.ListField(child=serializers.CharField()),
        required=False,
    )
    not_applicable_trials = serializers.ListField(
        child=serializers.CharField(),
        required=False,
    )


class AskCheckedQuestionSerializer(serializers.Serializer):
    name = serializers.CharField()
    kinds = serializers.ListField(child=serializers.CharField())
    ready = serializers.IntegerField()
    unmeasured = serializers.IntegerField()
    not_applicable = serializers.IntegerField()
    by_kind = serializers.DictField(child=AskKindCountsSerializer())
    fingerprint = serializers.CharField()


class AskCheckResponseSerializer(serializers.Serializer):
    requested = serializers.IntegerField()
    questions = AskCheckedQuestionSerializer(many=True)
    answers = serializers.IntegerField()
    credits_estimate = serializers.FloatField(allow_null=True)
    # Questions billed on what they use, with no price before they run.
    priced_by_use = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    # Why the launch would be refused now (no key, no capability, no credits,
    # nothing ready), or null when it would launch.
    refusal = AskRefusalSerializer(allow_null=True)


class AskLaunchResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    status = serializers.CharField()


class AskRateSerializer(serializers.Serializer):
    answered = serializers.IntegerField()
    labels = serializers.DictField(child=serializers.IntegerField())


class AskCountsSerializer(serializers.Serializer):
    requested = serializers.IntegerField()
    answered = serializers.IntegerField()
    unmeasured = serializers.IntegerField()
    not_applicable = serializers.IntegerField()
    grading_error = serializers.IntegerField()
    infrastructure_error = serializers.IntegerField()
    cancelled = serializers.IntegerField()
    pending = serializers.IntegerField()
    # Calls deleted since the ask (a call, its run or run test): their rows are
    # left out of the other counts.
    calls_gone = serializers.IntegerField()
    rate = AskRateSerializer()


class AskConfiguredEvalSummarySerializer(serializers.Serializer):
    """The eval a question ran, what each of its inputs read, and the run config
    settings that were applied."""

    name = serializers.CharField()
    eval_config_id = serializers.UUIDField(allow_null=True)
    mapping = serializers.DictField(child=serializers.CharField())
    # JSONField (not untyped DictField, which OpenAPI renders as a string map)
    # because applied settings carry booleans, lists, and nested objects.
    applied_settings = serializers.JSONField(allow_null=True)


class AskQuestionSummarySerializer(serializers.Serializer):
    key = serializers.CharField()
    name = serializers.CharField()
    answer_type = serializers.CharField()
    labels = serializers.ListField(child=serializers.CharField())
    kinds = serializers.ListField(child=serializers.CharField())
    # Null for a typed question.
    configured_eval = AskConfiguredEvalSummarySerializer(allow_null=True)
    counts = AskCountsSerializer()


class AskSummarySerializer(serializers.Serializer):
    id = serializers.UUIDField()
    status = serializers.CharField()
    stop_cause = serializers.CharField(allow_blank=True)
    created_at = serializers.DateTimeField()
    asked_by = serializers.CharField(allow_null=True)
    selection_kind = serializers.CharField()
    note = serializers.CharField(allow_blank=True)
    requested = serializers.IntegerField()
    # Rows not yet closed, over every question: read again until it is 0.
    pending = serializers.IntegerField()
    credits_estimate = serializers.FloatField(allow_null=True)
    questions = AskQuestionSummarySerializer(many=True)


class AskListQuerySerializer(serializers.Serializer):
    # Named as ExtendedPageNumberPagination reads it; a page holds 20 asks.
    page = serializers.IntegerField(required=False, min_value=1)


class AskListResponseSerializer(serializers.Serializer):
    """One page of the run's asks, newest first."""

    count = serializers.IntegerField()
    next = serializers.CharField(allow_null=True)
    previous = serializers.CharField(allow_null=True)
    total_pages = serializers.IntegerField()
    current_page = serializers.IntegerField()
    results = AskSummarySerializer(many=True)


class AskResultRowSerializer(serializers.Serializer):
    call_execution_id = serializers.UUIDField()
    # The run the call belongs to, so the row links to its call on that run's page.
    test_execution_id = serializers.UUIDField()
    # The call as the run's table names it: its scenario, and its trial.
    call_name = serializers.CharField()
    question_key = serializers.CharField()
    state = serializers.CharField()
    cause = serializers.CharField(allow_blank=True)
    # The answer given (Yes, No or one of the person's answers), or null.
    answer = serializers.CharField(source="label", allow_null=True, allow_blank=True)
    score = serializers.FloatField(allow_null=True)
    confidence = serializers.FloatField(allow_null=True)
    reason = serializers.CharField(allow_null=True, allow_blank=True)
    finished_at = serializers.DateTimeField(allow_null=True)


class AskDetailResponseSerializer(AskSummarySerializer):
    results = AskResultRowSerializer(many=True)
