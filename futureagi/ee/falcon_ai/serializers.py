from rest_framework import serializers

from ee.falcon_ai.models import Conversation, Message
from ee.falcon_ai.saved_key_masking import mask_message
from ee.falcon_ai.snapshot_results import scrub_message_tool_calls
from tracer.serializers.filters import StrictInputSerializer


class MessageSerializer(serializers.ModelSerializer):
    class Meta:
        model = Message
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
        data = super().to_representation(instance)
        data["tool_calls"] = scrub_message_tool_calls(data.get("tool_calls"))
        raw_files = data.get("files")
        if isinstance(raw_files, list) and raw_files:
            from ee.falcon_ai.models import FalconFile
            from ee.falcon_ai.views import build_falcon_file_download_url

            file_ids = [
                str(item["id"])
                for item in raw_files
                if isinstance(item, dict) and item.get("id")
            ]
            by_id = (
                {
                    str(ff.id): ff
                    for ff in FalconFile.objects.filter(id__in=file_ids)
                }
                if file_ids
                else {}
            )
            request = self.context.get("request")
            rewritten = []
            for item in raw_files:
                if not isinstance(item, dict):
                    rewritten.append(item)
                    continue
                entry = dict(item)
                ff = by_id.get(str(entry.get("id") or ""))
                if ff is not None:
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
