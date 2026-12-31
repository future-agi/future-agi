"""Strict retained-column and preview contracts."""

import json
import re

from rest_framework import serializers

from model_hub.serializers.dataset_results import DatasetResultsQuerySerializer
from model_hub.serializers.results_runs import StrictQuerySerializer
from model_hub.services.result_columns import path_parts


class ResultColumnSerializer(StrictQuerySerializer):
    id = serializers.CharField(required=False, allow_null=True, max_length=64)
    name = serializers.CharField(max_length=64)
    kind = serializers.ChoiceField(choices=["path", "expression"], default="expression")
    path = serializers.CharField(required=False, allow_blank=True, max_length=2048)
    expr = serializers.CharField(required=False, allow_blank=True, max_length=2048)
    applies_to = serializers.ChoiceField(choices=["row", "run"], required=False)
    type = serializers.ChoiceField(
        choices=["number", "text", "boolean"],
        default="text",
    )
    created_by = serializers.CharField(required=False, allow_null=True)
    created_at = serializers.CharField(required=False, allow_null=True)

    def validate(self, attrs):
        if self.context.get("preview"):
            attrs.setdefault(
                "applies_to",
                "run"
                if attrs["kind"] != "path" or attrs.get("path", "").startswith("output")
                else "row",
            )
            return attrs
        if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", attrs["name"]):
            raise serializers.ValidationError(
                "Name it with letters, digits and _ (starting with a letter or _)."
            )
        name = attrs["name"]
        if attrs["kind"] == "path":
            if not attrs.get("path"):
                raise serializers.ValidationError(f"Column “{name}”: pick a path.")
            parts = path_parts(attrs["path"])
            attrs.setdefault("applies_to", "run" if parts[0] == "output" else "row")
            attrs.pop("expr", None)
        else:
            if not attrs.get("expr"):
                raise serializers.ValidationError(
                    f"Column “{name}”: type an expression."
                )
            attrs.setdefault("applies_to", "run")
            attrs.pop("path", None)
        return attrs


class ResultColumnsRequestSerializer(StrictQuerySerializer):
    columns = ResultColumnSerializer(many=True, max_length=100)

    def validate_columns(self, columns):
        seen, ids = set(), set()
        for column in columns:
            name, cid = column["name"], column.get("id")
            if name.casefold() in seen:
                raise serializers.ValidationError(f"Two columns are named “{name}”.")
            if cid and cid in ids:
                raise serializers.ValidationError("Column IDs must be distinct.")
            seen.add(name.casefold())
            ids.add(cid)
        return columns


class ResultColumnsValuesQuerySerializer(DatasetResultsQuerySerializer):
    shape = measure = page = page_size = example_id = full = ids_only = reasons = None

    def validate(self, attrs):
        return attrs

    columns = serializers.CharField(default="", allow_blank=True, max_length=6500)
    draft = serializers.CharField(required=False, max_length=8192)

    def validate_draft(self, value):
        try:
            parsed = json.loads(value)
        except ValueError as exc:
            raise serializers.ValidationError("The draft column is not JSON.") from exc
        serializer = ResultColumnSerializer(data=parsed, context={"preview": True})
        serializer.is_valid(raise_exception=True)
        return {**serializer.validated_data, "id": "draft"}


class ResultColumnsResultSerializer(serializers.Serializer):
    columns = ResultColumnSerializer(many=True)


class ResultColumnsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ResultColumnsResultSerializer()


class ResultColumnValuesResultSerializer(ResultColumnsResultSerializer):
    example_ids = serializers.ListField(child=serializers.UUIDField())
    row_orders = serializers.DictField(child=serializers.IntegerField())
    values = serializers.DictField()
    cell_errors = serializers.DictField()
    errors = serializers.DictField(child=serializers.CharField())


class ResultColumnValuesResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ResultColumnValuesResultSerializer()
