"""Shared documentation for the operation objects validated by the save service."""

from rest_framework import serializers

from tfc.utils.serializer_fields import JsonValueField

# Preserve the enriched operation contract, including imported context and selection.
OPERATION_SCHEMA = {
    "type": "object",
    "required": [
        "op",
    ],
    "properties": {
        "op": {
            "type": "string",
            "enum": [
                "add_row",
                "update_cell",
                "delete_rows",
                "restore_rows",
                "set_row_metadata",
                "set_splits",
                "set_tags",
                "set_status",
                "set_environment",
            ],
        },
        "temp_id": {
            "type": "string",
        },
        "row_id": {
            "type": "string",
        },
        "row_ids": {
            "type": "array",
            "items": {
                "type": "string",
            },
        },
        "column_id": {
            "type": "string",
            "format": "uuid",
        },
        "value": {
            "x-json-value": True,
            "x-nullable": True,
            "description": "Any valid JSON value.",
        },
        "cells": {
            "type": "object",
            "additionalProperties": {
                "x-json-value": True,
                "x-nullable": True,
                "description": "Any valid JSON value.",
            },
        },
        "cells_by_column_id": {
            "type": "object",
            "additionalProperties": {
                "x-json-value": True,
                "x-nullable": True,
                "description": "Any valid JSON value.",
            },
        },
        "metadata": {
            "type": "object",
            "additionalProperties": {
                "x-json-value": True,
                "x-nullable": True,
                "description": "Any valid JSON value.",
            },
        },
        "split_ids": {
            "type": "array",
            "items": {
                "type": "string",
                "format": "uuid",
            },
        },
        "split_names": {
            "type": "array",
            "items": {
                "type": "string",
            },
        },
        "from_version": {
            "x-json-value": True,
            "x-nullable": True,
            "description": "Any valid JSON value.",
        },
        "add": {
            "type": "array",
            "items": {
                "type": "string",
            },
        },
        "remove": {
            "type": "array",
            "items": {
                "type": "string",
            },
        },
        "status": {
            "type": "string",
            "enum": [
                "draft",
                "needs_review",
                "approved",
                "archived",
            ],
        },
        "reason": {
            "type": "string",
            "x-nullable": True,
        },
        "selection": {
            "type": "object",
            "properties": {
                "filters": {
                    "type": "array",
                    "items": {
                        "type": "object",
                    },
                },
                "exclude_row_ids": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "format": "uuid",
                    },
                },
                "search": {
                    "type": "object",
                },
                "selected_all_rows": {
                    "type": "boolean",
                    "enum": [
                        True,
                    ],
                    "default": True,
                    "description": (
                        "Select every persisted live row matching "
                        "filters/search, minus exclude_row_ids. Must "
                        "be literal true when present. Omitted remains "
                        "supported for legacy selection payloads; "
                        "false requires explicit row_ids instead of "
                        "selection."
                    ),
                },
                "mode": {
                    "x-json-value": True,
                    "x-nullable": True,
                    "description": (
                        "Legacy UI selection hint; does not change the "
                        "matching-row semantics."
                    ),
                },
            },
            "additionalProperties": False,
            "description": (
                "Use selection OR row_ids. Resolve filters against the "
                "tenant-scoped live readable columns, including "
                "evaluation columns, system:row_failed and "
                "system:row_failed_in. Hidden/deleted/foreign columns "
                "are refused as in live reads. Search uses only "
                "readable cells. Predicates resolve persisted rows at "
                "the checked base, not newly staged additions or "
                "edits. Exclusions are applied after filtering. "
                "Evaluation cells are never added to the writable "
                "snapshot."
            ),
        },
        "source": {
            "x-json-value": True,
            "x-nullable": True,
            "description": "Any valid JSON value.",
        },
        "kind": {
            "type": "string",
            "maxLength": 64,
            "minLength": 1,
            "x-nullable": True,
        },
        "status_reason": {
            "x-json-value": True,
            "x-nullable": True,
            "description": "Any valid JSON value.",
        },
        "expected_source": {
            "x-json-value": True,
            "x-nullable": True,
            "description": (
                "For add_row only: null, a nonempty string kind (at "
                "most 64 characters), or an object with that kind and "
                "arbitrary JSON context keys. String input is "
                "normalized to {kind: value}; live reads return the "
                "object at row.expected_source."
            ),
        },
        "production": {
            "type": "object",
            "additionalProperties": {
                "x-json-value": True,
                "x-nullable": True,
                "description": "Any valid JSON value.",
            },
            "x-nullable": True,
            "description": (
                "Imported failure context, not trusted provenance. "
                "When present, outcome, criterion, reason, reply and "
                "template_id are text or null; failing_turn is a "
                "positive integer or null. Other context keys are "
                "preserved."
            ),
        },
        "content": {
            "type": "object",
            "additionalProperties": {
                "x-json-value": True,
                "x-nullable": True,
                "description": "Any valid JSON value.",
            },
            "x-nullable": True,
            "description": (
                "Imported row content, preserved independently of column values."
            ),
        },
        "image": {
            "x-json-value": True,
            "x-nullable": True,
            "description": "Any valid JSON value.",
        },
        "resources": {
            "x-json-value": True,
            "x-nullable": True,
            "description": "Any valid JSON value.",
        },
        "mcp": {
            "x-json-value": True,
            "x-nullable": True,
            "description": "Any valid JSON value.",
        },
        "reset_command": {
            "x-json-value": True,
            "x-nullable": True,
            "description": "Any valid JSON value.",
        },
        "suite_checks": {
            "x-json-value": True,
            "x-nullable": True,
            "description": "Any valid JSON value.",
        },
        "env_vars": {
            "x-json-value": True,
            "x-nullable": True,
            "description": "Any valid JSON value.",
        },
        "setup_commands": {
            "x-json-value": True,
            "x-nullable": True,
            "description": "Any valid JSON value.",
        },
        "timeout_seconds": {
            "x-json-value": True,
            "x-nullable": True,
            "description": "Any valid JSON value.",
        },
        "network": {
            "x-json-value": True,
            "x-nullable": True,
            "description": "Any valid JSON value.",
        },
        "description": {
            "x-json-value": True,
            "x-nullable": True,
            "description": "Any valid JSON value.",
        },
        "description_hint": {
            "type": "string",
            "description": (
                "Optional UI description suggestion on any operation. "
                "Validated as text, then discarded; only the top-level "
                "description is stored."
            ),
        },
    },
    "additionalProperties": False,
    "description": (
        "Each op accepts only its operation-specific fields plus op "
        "and optional description_hint. Hints may be mixed with "
        "operations without hints."
    ),
}


class DatasetVersionOperationSerializer(serializers.Serializer):
    """Register one referenced schema without moving service-level validation.

    Operations are validated together against the locked dataset by the save
    service. Keep the previous DictField conversion here, including JSON values;
    the schema documents its typed, closed operation vocabulary.
    """

    def to_internal_value(self, data):
        return serializers.DictField(
            child=JsonValueField(allow_null=True)
        ).run_validation(data)

    def to_representation(self, instance):
        return serializers.DictField(
            child=JsonValueField(allow_null=True)
        ).to_representation(instance)

    class Meta:
        ref_name = "DatasetVersionOperation"
        swagger_schema_fields = OPERATION_SCHEMA
