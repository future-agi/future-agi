"""Task comparison and per-user review wire contracts."""

from uuid import UUID

from rest_framework import serializers

from model_hub.serializers.results_runs import StrictQuerySerializer, identifier
from tfc.utils.api_serializers import StrictInputSerializer


def lane_id(value):
    value = str(value).strip()
    if value.startswith("session:"):
        if not value[8:] or len(value) > 263 or "," in value:
            raise serializers.ValidationError("Invalid session lane.")
        return value
    if value.startswith("legacy:"):
        try:
            UUID(value[7:])
        except ValueError:
            raise serializers.ValidationError("Invalid experiment lane.") from None
        return value
    return identifier(value)


class LaneField(serializers.CharField):
    def to_internal_value(self, value):
        return lane_id(super().to_internal_value(value))


def run_ids(values, maximum=8, sessions=True):
    ids = [(lane_id if sessions else identifier)(value) for value in values]
    if not 1 <= len(ids) <= maximum or len(set(ids)) != len(ids):
        raise serializers.ValidationError(f"Select 1-{maximum} distinct runs.")
    return ids


class ReviewQuerySerializer(StrictQuerySerializer):
    row = serializers.UUIDField()
    runs = serializers.CharField(max_length=2111)

    def validate_runs(self, value):
        return run_ids(value.split(","))


class TaskQuerySerializer(ReviewQuerySerializer):
    trials = serializers.CharField(required=False, max_length=2167)

    def validate(self, attrs):
        trials = {}
        for pair in attrs.get("trials", "").split(","):
            if not pair:
                continue
            rid, separator, number = pair.rpartition(":")
            if (
                not separator
                or rid not in attrs["runs"]
                or rid in trials
                or not number.isdecimal()
                or not 1 <= int(number) <= 10000
            ):
                raise serializers.ValidationError("Invalid trial selection.")
            trials[rid] = int(number)
        return {**attrs, "trials": trials}


class VerdictSerializer(StrictInputSerializer):
    left_run_id = LaneField(required=False, max_length=263)
    right_run_id = LaneField(required=False, max_length=263)
    choice = serializers.ChoiceField(
        choices=["left", "right", "tie", "both_bad"],
        required=False,
    )
    reason = serializers.CharField(required=False, max_length=4000)
    blind = serializers.BooleanField(required=False)


class ReviewNoteSerializer(StrictInputSerializer):
    text = serializers.CharField(max_length=8000)
    run_id = LaneField(required=False, max_length=263)
    step_n = serializers.IntegerField(required=False, min_value=1)


class ReviewWriteSerializer(StrictInputSerializer):
    row_id = serializers.UUIDField()
    run_ids = serializers.ListField(
        child=LaneField(max_length=263),
        min_length=1,
        max_length=8,
    )
    viewed = serializers.BooleanField(required=False)
    flagged = serializers.BooleanField(required=False)
    verdict = VerdictSerializer(required=False)
    note = ReviewNoteSerializer(required=False)
    undo = serializers.CharField(required=False, max_length=41)

    def to_internal_value(self, data):
        if isinstance(data, dict) and not {"row_id", "run_ids"} <= data.keys():
            raise serializers.ValidationError("row_id and run_ids are required")
        return super().to_internal_value(data)

    def validate_run_ids(self, values):
        return run_ids(values)

    def validate(self, attrs):
        ids = attrs["run_ids"]
        verdict = attrs.get("verdict", {})
        if "choice" in verdict:
            left, right = (
                str(verdict.get(k))
                for k in (
                    "left_run_id",
                    "right_run_id",
                )
            )
            if left == right or left not in ids or right not in ids:
                raise serializers.ValidationError("Pick two selected runs.")
        elif "verdict" in attrs and set(verdict) != {"reason"}:
            raise serializers.ValidationError("A choice or reason is required.")
        note = attrs.get("note", {})
        if (
            "run_id" in note
            and str(note["run_id"]) not in ids
            or "step_n" in note
            and "run_id" not in note
        ):
            raise serializers.ValidationError("Note must name a selected run.")
        undo = attrs.get("undo")
        if undo and undo != "verdict":
            if not undo.startswith("note:"):
                raise serializers.ValidationError("Invalid undo operation.")
            identifier(undo[5:])
        if undo and ("note" in attrs or "verdict" in attrs):
            raise serializers.ValidationError("Undo cannot include a new review.")
        return attrs


class MatchQuerySerializer(StrictQuerySerializer):
    runs = serializers.CharField(
        max_length=73,
        error_messages={"required": "Pass runs=<a>,<b>."},
    )
    match_by = serializers.CharField(required=False, max_length=255)

    def validate_runs(self, value):
        return run_ids(value.split(","), 2, sessions=False)

    def validate(self, attrs):
        if "match_by" in attrs and len(attrs["runs"]) != 2:
            raise serializers.ValidationError("Pick two runs.")
        return attrs


class TaskResultSerializer(serializers.Serializer):
    row = serializers.DictField()
    lanes = serializers.ListField(child=serializers.DictField())


class ReviewResultSerializer(serializers.Serializer):
    viewed = serializers.BooleanField()
    flagged = serializers.BooleanField()
    verdicts = serializers.ListField(child=serializers.DictField())
    notes = serializers.ListField(child=serializers.DictField())
    progress = serializers.DictField(child=serializers.IntegerField())
    rows = serializers.DictField(child=serializers.DictField())


class MatchResultSerializer(serializers.Serializer):
    targets = serializers.ListField(child=serializers.DictField(), required=False)
    options = serializers.DictField(allow_null=True, required=False)
    match_by = serializers.CharField(required=False)
    a = serializers.DictField(required=False)
    b = serializers.DictField(required=False)
    matched = serializers.IntegerField(required=False)
    only_a = serializers.IntegerField(required=False)
    only_b = serializers.IntegerField(required=False)
    duplicates_a = serializers.IntegerField(required=False)
    duplicates_b = serializers.IntegerField(required=False)
    no_key_a = serializers.IntegerField(required=False)
    no_key_b = serializers.IntegerField(required=False)
    metrics = serializers.ListField(child=serializers.DictField(), required=False)
    rows = serializers.ListField(child=serializers.DictField(), required=False)


class TaskResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = TaskResultSerializer()


class ReviewResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ReviewResultSerializer()


class MatchResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = MatchResultSerializer()
