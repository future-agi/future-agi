"""A hand edit of an environment's contract, its undo, and the hand edits a draft lists."""

from __future__ import annotations

from typing import Any

from rest_framework import serializers

from simulate.constants.harness_environment import HAND_EDIT_KINDS, HAND_EDIT_OPS
from simulate.serializers.harness_actors import has_unstorable_text
from simulate.services.harness_design_contract import MAX_RULE_CHARS
from tfc.utils.api_serializers import StrictInputSerializer

UNSTORABLE_TEXT_MESSAGE = (
    "Contract text must be valid Unicode and cannot contain U+0000."
)
_REVISION_HELP = (
    "The environment draft's revision the edit was made on; 0 when no draft is open."
)


class HarnessHandEditToolFieldsSerializer(StrictInputSerializer):
    description = serializers.CharField(
        required=False, allow_blank=True, max_length=MAX_RULE_CHARS
    )
    effects = serializers.CharField(
        required=False, allow_blank=True, max_length=MAX_RULE_CHARS
    )
    refuses = serializers.CharField(
        required=False, allow_blank=True, max_length=MAX_RULE_CHARS
    )


class HarnessHandEditRequestSerializer(StrictInputSerializer):
    expected_revision = serializers.IntegerField(min_value=0, help_text=_REVISION_HELP)
    kind = serializers.ChoiceField(choices=HAND_EDIT_KINDS)
    op = serializers.ChoiceField(choices=HAND_EDIT_OPS)
    key = serializers.CharField(
        required=False,
        max_length=MAX_RULE_CHARS,
        trim_whitespace=False,
        help_text="The target by its current text (a rule or a use case) or name (a tool); never a position.",
    )
    text = serializers.CharField(
        required=False,
        max_length=MAX_RULE_CHARS,
        help_text="The new text of a rule, a use case or the objective.",
    )
    tool_fields = HarnessHandEditToolFieldsSerializer(
        required=False, help_text="A tool's text fields to change."
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        kind, op = attrs["kind"], attrs["op"]
        problems: dict[str, str] = {}
        if kind == "objective" and op != "edit":
            problems["op"] = "The objective can only be reworded."
        if kind == "tool" and op == "add":
            problems["op"] = "Add a tool in chat: it needs a way to run in the world."
        if kind == "tool":
            if "text" in attrs:
                problems["text"] = "A tool's text is sent as tool_fields."
            if op == "edit" and not attrs.get("tool_fields"):
                problems["tool_fields"] = (
                    "Send at least one of description, effects or refuses."
                )
            if op == "remove" and "tool_fields" in attrs:
                problems["tool_fields"] = "A removed tool takes no fields."
        else:
            if "tool_fields" in attrs:
                problems["tool_fields"] = "Only a tool has tool_fields."
            if op in ("add", "edit") and "text" not in attrs:
                problems["text"] = "Send the new text."
            if op == "remove" and "text" in attrs:
                problems["text"] = "A removal takes no text."
        if kind != "objective":
            if op in ("edit", "remove") and "key" not in attrs:
                problems["key"] = "Name the item to change by its current text."
            if op == "add" and "key" in attrs:
                problems["key"] = "A new item has no key yet."
        if not problems and has_unstorable_text(
            [attrs.get("key"), attrs.get("text"), attrs.get("tool_fields")]
        ):
            problems["text"] = UNSTORABLE_TEXT_MESSAGE
        if problems:
            raise serializers.ValidationError(problems)
        return attrs


class HarnessHandEditUndoSerializer(StrictInputSerializer):
    expected_revision = serializers.IntegerField(min_value=0, help_text=_REVISION_HELP)


def _names(help_text: str) -> serializers.ListField:
    return serializers.ListField(
        child=serializers.CharField(allow_blank=True),
        required=False,
        help_text=help_text,
    )


class HarnessHandEditRefusalSerializer(serializers.Serializer):
    """A hand edit refused for what the contract holds; a tool still in use or a rule naming a removed tool says
    which."""

    error = serializers.CharField()
    message = serializers.CharField()
    retryable = serializers.BooleanField(required=False)
    scenario_names = _names("tool_in_use: the scenarios that call the tool.")
    tools = _names(
        "tool_in_use: the tools that need it; rule_names_missing_tool: the removed tools the rule names."
    )
    actors = _names("tool_in_use: the ids of the actors that join on it.")
    rules = _names(
        "tool_in_use: the rules that name it; rule_names_missing_tool: the rule."
    )
