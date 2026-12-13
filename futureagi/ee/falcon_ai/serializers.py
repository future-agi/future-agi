import uuid
from typing import Any, cast

from django.db.models.manager import BaseManager
from rest_framework import serializers

from ee.falcon_ai.models import Conversation, Message
from ee.falcon_ai.saved_key_masking import mask_message
from ee.falcon_ai.snapshot_results import scrub_message_tool_calls
from tracer.serializers.filters import StrictInputSerializer

_Scope = tuple[Any, Any]


def _parse_uuid(value: Any) -> uuid.UUID | None:
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def _valid_file_ids(raw_files: Any) -> list[uuid.UUID]:
    if not isinstance(raw_files, list):
        return []
    ids: list[uuid.UUID] = []
    for item in raw_files:
        if isinstance(item, dict):
            parsed = _parse_uuid(item.get("id"))
            if parsed is not None:
                ids.append(parsed)
    return ids


def _scope_of(conversation: Any) -> _Scope:
    """(organization_id, workspace_id) of a conversation, or (None, None)."""
    if conversation is None:
        return (None, None)
    return (
        getattr(conversation, "organization_id", None),
        getattr(conversation, "workspace_id", None),
    )


def _loaded_conversation(message: Any) -> Any:
    """The message's conversation when already loaded, without a query."""
    state = getattr(message, "_state", None)
    if state is not None and hasattr(state, "fields_cache"):
        return state.fields_cache.get("conversation")
    return getattr(message, "conversation", None)


def _file_lookup(file_ids: list[uuid.UUID], scopes: list[_Scope]) -> dict[str, Any]:
    """One FalconFile query for ``file_ids`` limited to the given scopes."""
    from ee.falcon_ai.models import FalconFile

    org_ids = {org for org, _ in scopes if org is not None}
    if not file_ids or not org_ids:
        return {}
    filters: dict[str, Any] = {"id__in": file_ids}
    if len(org_ids) == 1:
        filters["organization_id"] = next(iter(org_ids))
    else:
        filters["organization_id__in"] = list(org_ids)
    ws_ids = {ws for _, ws in scopes}
    if None not in ws_ids:
        if len(ws_ids) == 1:
            filters["workspace_id"] = next(iter(ws_ids))
        else:
            filters["workspace_id__in"] = list(ws_ids)
    return {str(ff.id): ff for ff in FalconFile.objects.filter(**filters)}


class _MessageListSerializer(serializers.ListSerializer):
    """Serializes many messages with one FalconFile lookup for all their files."""

    def to_representation(self, data):
        iterable = data.all() if isinstance(data, BaseManager) else data
        items = list(iterable)
        if not items:
            return []

        parent_scope = _scope_of(getattr(self.parent, "instance", None))
        scopes: list[_Scope] = []
        unresolved: set[uuid.UUID] = set()
        for item in items:
            scope = parent_scope
            if scope[0] is None:
                scope = _scope_of(_loaded_conversation(item))
            if scope[0] is None:
                conv_id = _parse_uuid(getattr(item, "conversation_id", None))
                if conv_id is not None:
                    unresolved.add(conv_id)
            scopes.append(scope)

        if unresolved:
            by_conv = {
                str(cid): (org, ws)
                for cid, org, ws in Conversation.objects.filter(
                    id__in=unresolved
                ).values_list("id", "organization_id", "workspace_id")
            }
            for idx, item in enumerate(items):
                if scopes[idx][0] is None:
                    conv_id = _parse_uuid(getattr(item, "conversation_id", None))
                    scopes[idx] = by_conv.get(str(conv_id), (None, None))

        file_ids: list[uuid.UUID] = []
        file_scopes: list[_Scope] = []
        for item, scope in zip(items, scopes, strict=True):
            ids = _valid_file_ids(getattr(item, "files", None))
            if ids:
                file_ids.extend(ids)
                file_scopes.append(scope)
        lookup = _file_lookup(sorted(set(file_ids), key=str), file_scopes)

        child = cast("MessageSerializer", self.child)
        return [
            child.represent(item, files_by_id=lookup, scope=scope)
            for item, scope in zip(items, scopes, strict=True)
        ]


class MessageSerializer(serializers.ModelSerializer):
    class Meta:
        model = Message
        list_serializer_class = _MessageListSerializer
        ref_name = "FalconMessage"
        fields = [
            "id",
            "conversation",
            "role",
            "content",
            "thoughts",
            "tool_calls",
            "completion_card",
            "files",
            "feedback",
            "input_tokens",
            "output_tokens",
            "model_used",
            "latency_ms",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def to_representation(self, instance):
        return self.represent(instance)

    def represent(
        self,
        instance: Any,
        *,
        files_by_id: dict[str, Any] | None = None,
        scope: _Scope | None = None,
    ) -> Any:
        """Serialize one message.

        File links are minted only for files of the message's own organization
        (and workspace, when the conversation has one). ``files_by_id`` and
        ``scope`` come from the list serializer, which looks files up once for
        all messages.
        """
        from ee.falcon_ai.views import build_falcon_file_download_url

        data = super().to_representation(instance)
        data["tool_calls"] = scrub_message_tool_calls(data.get("tool_calls"))
        raw_files = data.get("files")
        if isinstance(raw_files, list) and raw_files:
            if scope is None:
                conversation = _loaded_conversation(instance)
                if conversation is None:
                    conversation = getattr(instance, "conversation", None)
                scope = _scope_of(conversation)
            org_id, ws_id = scope
            if files_by_id is None:
                files_by_id = _file_lookup(_valid_file_ids(raw_files), [scope])
            request = self.context.get("request")
            rewritten = []
            for item in raw_files:
                if not isinstance(item, dict):
                    rewritten.append(item)
                    continue
                entry = dict(item)
                parsed = _parse_uuid(entry.get("id"))
                ff = files_by_id.get(str(parsed)) if parsed is not None else None
                in_scope = (
                    ff is not None
                    and org_id is not None
                    and str(ff.organization_id) == str(org_id)
                    and (ws_id is None or str(ff.workspace_id) == str(ws_id))
                )
                if ff is not None and in_scope:
                    entry["url"] = build_falcon_file_download_url(request, ff)
                else:
                    # Omit unresolved storage URLs when no backing FalconFile exists.
                    entry["url"] = None
                rewritten.append(entry)
            data["files"] = rewritten
        # Older rows can hold a full API key pair from create_api_key.
        return mask_message(data)


class ConversationListSerializer(serializers.ModelSerializer):
    message_count = serializers.IntegerField(read_only=True)
    last_message_at = serializers.DateTimeField(read_only=True)

    class Meta:
        model = Conversation
        ref_name = "FalconConversationList"
        fields = [
            "id",
            "title",
            "context_page",
            "created_at",
            "updated_at",
            "message_count",
            "last_message_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]


class ConversationDetailSerializer(serializers.ModelSerializer):
    messages = MessageSerializer(many=True, read_only=True)

    class Meta:
        model = Conversation
        ref_name = "FalconConversationDetail"
        fields = [
            "id",
            "user",
            "organization",
            "workspace",
            "title",
            "context_page",
            "metadata",
            "messages",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "user",
            "organization",
            "workspace",
            "created_at",
            "updated_at",
        ]


class MessageFeedbackSerializer(StrictInputSerializer):
    feedback = serializers.ChoiceField(
        choices=[
            ("thumbs_up", "Thumbs Up"),
            ("thumbs_down", "Thumbs Down"),
            ("", "Clear"),
        ]
    )
