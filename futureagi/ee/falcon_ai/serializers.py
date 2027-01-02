from drf_yasg.utils import swagger_serializer_method
from rest_framework import serializers

from ee.falcon_ai.change_confirmation import (
    CONFIRMATION_RESULTS,
    answer_of,
    open_confirmation,
)
from ee.falcon_ai.models import Conversation, Message
from ee.falcon_ai.saved_key_masking import mask_message
from ee.falcon_ai.snapshot_results import scrub_message_tool_calls
from ee.falcon_ai.stream_buffer import StreamBuffer
from tracer.serializers.filters import StrictInputSerializer


class MessageSerializer(serializers.ModelSerializer):
    confirmation_result = serializers.SerializerMethodField()
    stopped = serializers.SerializerMethodField(
        help_text="Whether the reply was stopped before it was finished."
    )

    error = serializers.SerializerMethodField(
        help_text="Why the reply failed, as the person was told."
    )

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
            "confirmation_result",
            "stopped",
            "error",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    @swagger_serializer_method(
        serializer_or_field=serializers.ChoiceField(
            choices=CONFIRMATION_RESULTS, allow_null=True
        )
    )
    def get_confirmation_result(self, message):
        chat = message.conversation
        return answer_of(
            getattr(chat, "metadata", None),
            str(message.id),
            lambda run: StreamBuffer(chat.pk).run_lives(run),
        )

    def get_stopped(self, message) -> bool:
        run_info = getattr(message, "run_info", None) or {}
        return run_info.get("outcome") == "stopped"

    @swagger_serializer_method(
        serializer_or_field=serializers.CharField(
            allow_null=True, help_text="Why the reply failed, as the person was told."
        )
    )
    def get_error(self, message):
        return (getattr(message, "run_info", None) or {}).get("told")

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data["tool_calls"] = scrub_message_tool_calls(data.get("tool_calls"))
        # Older rows can hold a full API key pair from create_api_key or raw storage URLs.
        data = mask_message(data)
        files = data.get("files")
        if isinstance(files, list):
            sanitized_files = []
            for entry in files:
                if isinstance(entry, dict) and entry.get("id"):
                    sanitized_files.append(
                        {
                            **entry,
                            "url": f"/falcon-ai/files/{entry['id']}/",
                        }
                    )
                else:
                    sanitized_files.append(entry)
            data["files"] = sanitized_files
        return data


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


class OpenConfirmationCallSerializer(serializers.Serializer):
    tool_name = serializers.CharField()
    text = serializers.CharField(allow_blank=True)
    details = serializers.CharField(allow_blank=True)
    details_open = serializers.BooleanField()

    class Meta:
        ref_name = "FalconOpenConfirmationCall"


class OpenConfirmationSerializer(serializers.Serializer):
    """The question a chat waits on, as its buttons need it."""

    question_id = serializers.CharField()
    message_id = serializers.CharField(allow_null=True)
    calls = OpenConfirmationCallSerializer(many=True)
    also_covers = serializers.ListField(child=serializers.CharField())
    destructive = serializers.BooleanField()

    class Meta:
        ref_name = "FalconOpenConfirmation"


class ConversationDetailSerializer(serializers.ModelSerializer):
    messages = MessageSerializer(many=True, read_only=True)
    open_confirmation = serializers.SerializerMethodField()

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
            "open_confirmation",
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

    @swagger_serializer_method(
        serializer_or_field=OpenConfirmationSerializer(allow_null=True)
    )
    def get_open_confirmation(self, conversation):
        return open_confirmation(conversation.metadata)


class MessageFeedbackSerializer(StrictInputSerializer):
    feedback = serializers.ChoiceField(
        choices=[
            ("thumbs_up", "Thumbs Up"),
            ("thumbs_down", "Thumbs Down"),
            ("", "Clear"),
        ]
    )
