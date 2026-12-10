import json
import math
import re
import uuid
from datetime import datetime
from enum import Enum
from typing import Any

import structlog
from django.core.exceptions import ValidationError
from django.db import DatabaseError, IntegrityError, InterfaceError, transaction
from django.db.models import Q
from django.utils import timezone
from litellm import cost_per_token, model_cost

from accounts.models import Organization
from accounts.models.workspace import Workspace
from tfc.utils.base_model import workspace_scope_q
from tfc.utils.model_price_key import claude_price_key
from tracer.utils.content_attributes import content_attribute
from tracer.utils.normalization import (
    CONTRACT,
    normalize_span,
    requires_immutable_admission,
)
from tracer.utils.normalization.details import store_details
from agentic_eval.core_evals.fi_evals import *  # noqa: F403
from model_hub.models.ai_model import AIModel
from model_hub.models.choices import StatusType
from model_hub.models.custom_models import CustomAIModel
from model_hub.models.evals_metric import EvalTemplate
from model_hub.utils.eval_mapping import require_mapping_paths
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices
from tfc.utils.storage import upload_audio_to_s3, upload_image_to_s3, upload_video_to_s3
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import ObservationSpan, UserIdType
from tracer.models.project import PROJECT_TYPES, Project, ProjectSourceChoices
from tracer.models.project_version import ProjectVersion
from tracer.services.simulation_project import (
    RESERVED_PROJECT_NAME_MESSAGE,
    ReservedProjectNameError,
    agent_id_in_simulation_project_name,
)
from tracer.utils.media_offload import offload_span_media
from tracer.utils.helper import (
    get_default_project_version_config,
    get_default_trace_config,
)
from tracer.utils.normalization import (
    CONTRACT,
    normalize_span,
    requires_immutable_admission,
)
from tracer.utils.normalization.details import store_details
from tracer.utils.semantic_conventions import (
    AttributeAliases,
    AttributeRegistry,
    detect_semconv,
    get_attribute,
)

try:
    from ee.usage.utils.usage_entries import log_and_deduct_cost_for_resource_request
except ImportError:
    log_and_deduct_cost_for_resource_request = None

logger = structlog.get_logger(__name__)


class OtelSpan:
    trace_id: uuid.UUID
    span_id: str
    name: str
    start_time: datetime
    end_time: datetime
    attributes: dict
    events: list
    parent_span_id: str
    project_name: str
    project_type: str
    project_version_name: str


class SpanAttributes:
    """
    Span attributes using OTEL GenAI semantic conventions.

    Reference: https://opentelemetry.io/docs/specs/semconv/gen-ai/
    """

    # ==========================================================================
    # OTEL GenAI Semantic Conventions (gen_ai.*)
    # ==========================================================================

    # Operation & Provider
    OPERATION_NAME = "gen_ai.operation.name"
    PROVIDER_NAME = "gen_ai.provider.name"
    SYSTEM = "gen_ai.system"

    # Request
    REQUEST_MODEL = "gen_ai.request.model"
    REQUEST_TEMPERATURE = "gen_ai.request.temperature"
    REQUEST_TOP_P = "gen_ai.request.top_p"
    REQUEST_TOP_K = "gen_ai.request.top_k"
    REQUEST_MAX_TOKENS = "gen_ai.request.max_tokens"
    REQUEST_PARAMETERS = "gen_ai.request.parameters"
    REQUEST_FREQUENCY_PENALTY = "gen_ai.request.frequency_penalty"
    REQUEST_PRESENCE_PENALTY = "gen_ai.request.presence_penalty"
    REQUEST_SEED = "gen_ai.request.seed"
    REQUEST_STOP_SEQUENCES = "gen_ai.request.stop_sequences"
    REQUEST_CHOICE_COUNT = "gen_ai.request.choice_count"
    REQUEST_ENCODING_FORMATS = "gen_ai.request.encoding_formats"

    # Response
    RESPONSE_MODEL = "gen_ai.response.model"
    RESPONSE_ID = "gen_ai.response.id"
    RESPONSE_FINISH_REASONS = "gen_ai.response.finish_reasons"

    # Output
    OUTPUT_TYPE = "gen_ai.output.type"

    # Token Usage
    USAGE_INPUT_TOKENS = "gen_ai.usage.input_tokens"
    USAGE_OUTPUT_TOKENS = "gen_ai.usage.output_tokens"
    USAGE_TOTAL_TOKENS = "gen_ai.usage.total_tokens"

    # Messages
    INPUT_MESSAGES = "gen_ai.input.messages"
    OUTPUT_MESSAGES = "gen_ai.output.messages"
    SYSTEM_INSTRUCTIONS = "gen_ai.system_instructions"

    # Tools
    TOOL_NAME = "gen_ai.tool.name"
    TOOL_DESCRIPTION = "gen_ai.tool.description"
    TOOL_TYPE = "gen_ai.tool.type"
    TOOL_CALL_ID = "gen_ai.tool.call.id"
    TOOL_CALL_ARGUMENTS = "gen_ai.tool.call.arguments"
    TOOL_CALL_RESULT = "gen_ai.tool.call.result"
    TOOL_DEFINITIONS = "gen_ai.tool.definitions"

    # Context
    CONVERSATION_ID = "gen_ai.conversation.id"
    PROMPT_NAME = "gen_ai.prompt.name"
    DATA_SOURCE_ID = "gen_ai.data_source.id"

    # Agent
    AGENT_ID = "gen_ai.agent.id"
    AGENT_NAME = "gen_ai.agent.name"
    AGENT_DESCRIPTION = "gen_ai.agent.description"

    # Evaluation
    EVALUATION_NAME = "gen_ai.evaluation.name"
    EVALUATION_SCORE_VALUE = "gen_ai.evaluation.score.value"
    EVALUATION_SCORE_LABEL = "gen_ai.evaluation.score.label"
    EVALUATION_EXPLANATION = "gen_ai.evaluation.explanation"

    # Embeddings
    EMBEDDINGS_DIMENSION_COUNT = "gen_ai.embeddings.dimension.count"

    # Token Type
    TOKEN_TYPE = "gen_ai.token.type"

    # Span Kind
    SPAN_KIND = "gen_ai.span.kind"

    # Prompt Template (custom extension)
    PROMPT_TEMPLATE_NAME = "gen_ai.prompt.template.name"
    PROMPT_TEMPLATE_VERSION = "gen_ai.prompt.template.version"
    PROMPT_TEMPLATE_LABEL = "gen_ai.prompt.template.label"
    PROMPT_TEMPLATE_VARIABLES = "gen_ai.prompt.template.variables"

    # Token Cache
    USAGE_CACHE_READ_TOKENS = "gen_ai.usage.cache_read_tokens"
    USAGE_CACHE_WRITE_TOKENS = "gen_ai.usage.cache_write_tokens"

    # Cost
    COST_INPUT = "gen_ai.cost.input"
    COST_OUTPUT = "gen_ai.cost.output"
    COST_TOTAL = "gen_ai.cost.total"
    COST_CACHE_READ = "gen_ai.cost.cache_read"
    COST_CACHE_WRITE = "gen_ai.cost.cache_write"
    COST_REASONING = "gen_ai.cost.reasoning"

    # Error
    ERROR_TYPE = "error.type"
    ERROR_MESSAGE = "error.message"

    # Duration
    CLIENT_OPERATION_DURATION = "gen_ai.client.operation.duration"

    # Agent Graph
    AGENT_GRAPH_NODE_ID = "gen_ai.agent.graph.node_id"
    AGENT_GRAPH_NODE_NAME = "gen_ai.agent.graph.node_name"
    AGENT_GRAPH_PARENT_NODE_ID = "gen_ai.agent.graph.parent_node_id"

    # Evaluation (additional)
    EVALUATION_TARGET_SPAN_ID = "gen_ai.evaluation.target_span_id"

    # Retriever
    GEN_AI_RETRIEVAL_DOCUMENTS = "gen_ai.retrieval.documents"
    RETRIEVAL_QUERY = "gen_ai.retrieval.query"
    RETRIEVAL_TOP_K = "gen_ai.retrieval.top_k"

    # Embedding (additional)
    EMBEDDINGS_VECTORS = "gen_ai.embeddings.vectors"

    # Guardrail
    GUARDRAIL_NAME = "gen_ai.guardrail.name"
    GUARDRAIL_TYPE = "gen_ai.guardrail.type"
    GUARDRAIL_RESULT = "gen_ai.guardrail.result"
    GUARDRAIL_SCORE = "gen_ai.guardrail.score"
    GUARDRAIL_CATEGORIES = "gen_ai.guardrail.categories"
    GUARDRAIL_MODIFIED_OUTPUT = "gen_ai.guardrail.modified_output"

    # Prompt (additional)
    PROMPT_VENDOR = "gen_ai.prompt.vendor"
    PROMPT_ID = "gen_ai.prompt.id"

    # Voice / Conversation
    VOICE_CALL_ID = "gen_ai.voice.call_id"
    VOICE_PROVIDER = "gen_ai.voice.provider"
    VOICE_CALL_DURATION_SECS = "gen_ai.voice.call_duration_secs"
    VOICE_ENDED_REASON = "gen_ai.voice.ended_reason"
    VOICE_FROM_NUMBER = "gen_ai.voice.from_number"
    VOICE_TO_NUMBER = "gen_ai.voice.to_number"
    VOICE_CHANNEL_TYPE = "gen_ai.voice.channel_type"
    VOICE_TRANSCRIPT = "gen_ai.voice.transcript"
    VOICE_RECORDING_URL = "gen_ai.voice.recording.url"
    VOICE_RECORDING_STEREO_URL = "gen_ai.voice.recording.stereo_url"
    VOICE_RECORDING_CUSTOMER_URL = "gen_ai.voice.recording.customer_url"
    VOICE_RECORDING_ASSISTANT_URL = "gen_ai.voice.recording.assistant_url"
    VOICE_STT_MODEL = "gen_ai.voice.stt.model"
    VOICE_STT_PROVIDER = "gen_ai.voice.stt.provider"
    VOICE_STT_LANGUAGE = "gen_ai.voice.stt.language"
    VOICE_TTS_MODEL = "gen_ai.voice.tts.model"
    VOICE_TTS_PROVIDER = "gen_ai.voice.tts.provider"
    VOICE_TTS_VOICE_ID = "gen_ai.voice.tts.voice_id"
    VOICE_LATENCY_MODEL_AVG_MS = "gen_ai.voice.latency.model_avg_ms"
    VOICE_LATENCY_VOICE_AVG_MS = "gen_ai.voice.latency.voice_avg_ms"
    VOICE_LATENCY_TRANSCRIBER_AVG_MS = "gen_ai.voice.latency.transcriber_avg_ms"
    VOICE_LATENCY_TURN_AVG_MS = "gen_ai.voice.latency.turn_avg_ms"
    VOICE_LATENCY_TTFB_MS = "gen_ai.voice.latency.ttfb_ms"
    VOICE_INTERRUPTIONS_USER_COUNT = "gen_ai.voice.interruptions.user_count"
    VOICE_INTERRUPTIONS_ASSISTANT_COUNT = "gen_ai.voice.interruptions.assistant_count"
    VOICE_COST_TOTAL = "gen_ai.voice.cost.total"
    VOICE_COST_STT = "gen_ai.voice.cost.stt"
    VOICE_COST_TTS = "gen_ai.voice.cost.tts"
    VOICE_COST_LLM = "gen_ai.voice.cost.llm"
    VOICE_COST_TELEPHONY = "gen_ai.voice.cost.telephony"

    # Image Generation
    IMAGE_PROMPT = "gen_ai.image.prompt"
    IMAGE_NEGATIVE_PROMPT = "gen_ai.image.negative_prompt"
    IMAGE_WIDTH = "gen_ai.image.width"
    IMAGE_HEIGHT = "gen_ai.image.height"
    IMAGE_SIZE = "gen_ai.image.size"
    IMAGE_QUALITY = "gen_ai.image.quality"
    IMAGE_STYLE = "gen_ai.image.style"
    IMAGE_STEPS = "gen_ai.image.steps"
    IMAGE_GUIDANCE_SCALE = "gen_ai.image.guidance_scale"
    IMAGE_SEED = "gen_ai.image.seed"
    IMAGE_FORMAT = "gen_ai.image.format"
    IMAGE_COUNT = "gen_ai.image.count"
    IMAGE_REVISED_PROMPT = "gen_ai.image.revised_prompt"
    IMAGE_OUTPUT_URLS = "gen_ai.image.output_urls"

    # Computer Use
    COMPUTER_USE_ACTION = "gen_ai.computer_use.action"
    COMPUTER_USE_COORDINATE_X = "gen_ai.computer_use.coordinate_x"
    COMPUTER_USE_COORDINATE_Y = "gen_ai.computer_use.coordinate_y"
    COMPUTER_USE_TEXT = "gen_ai.computer_use.text"
    COMPUTER_USE_KEY = "gen_ai.computer_use.key"
    COMPUTER_USE_BUTTON = "gen_ai.computer_use.button"
    COMPUTER_USE_SCROLL_DIRECTION = "gen_ai.computer_use.scroll_direction"
    COMPUTER_USE_SCROLL_AMOUNT = "gen_ai.computer_use.scroll_amount"
    COMPUTER_USE_SCREENSHOT = "gen_ai.computer_use.screenshot"
    COMPUTER_USE_ENVIRONMENT = "gen_ai.computer_use.environment"
    COMPUTER_USE_VIEWPORT_WIDTH = "gen_ai.computer_use.viewport_width"
    COMPUTER_USE_VIEWPORT_HEIGHT = "gen_ai.computer_use.viewport_height"
    COMPUTER_USE_CURRENT_URL = "gen_ai.computer_use.current_url"
    COMPUTER_USE_ELEMENT_SELECTOR = "gen_ai.computer_use.element_selector"
    COMPUTER_USE_RESULT = "gen_ai.computer_use.result"

    # Performance & Streaming
    TIME_TO_FIRST_TOKEN = "gen_ai.server.time_to_first_token"
    TIME_PER_OUTPUT_TOKEN = "gen_ai.server.time_per_output_token"
    SERVER_QUEUE_TIME = "gen_ai.server.queue_time"

    # Reranker
    RERANKER_MODEL = "gen_ai.reranker.model"
    RERANKER_QUERY = "gen_ai.reranker.query"
    RERANKER_TOP_N = "gen_ai.reranker.top_n"
    RERANKER_INPUT_DOCUMENTS = "gen_ai.reranker.input_documents"
    RERANKER_OUTPUT_DOCUMENTS = "gen_ai.reranker.output_documents"

    # Audio
    AUDIO_URL = "gen_ai.audio.url"
    AUDIO_MIME_TYPE = "gen_ai.audio.mime_type"
    AUDIO_TRANSCRIPT = "gen_ai.audio.transcript"
    AUDIO_DURATION_SECS = "gen_ai.audio.duration_secs"
    AUDIO_LANGUAGE = "gen_ai.audio.language"

    # Server / Infrastructure
    SERVER_ADDRESS = "server.address"
    SERVER_PORT = "server.port"

    # ==========================================================================
    # OpenInference Attributes (for backward compatibility)
    # ==========================================================================

    OUTPUT_VALUE = "output.value"
    OUTPUT_MIME_TYPE = "output.mime_type"
    INPUT_VALUE = "input.value"
    INPUT_MIME_TYPE = "input.mime_type"

    # Embedding
    EMBEDDING_EMBEDDINGS = "embedding.embeddings"
    EMBEDDING_MODEL_NAME = "embedding.model_name"

    # Retrieval
    RETRIEVAL_DOCUMENTS = "retrieval.documents"

    # Metadata & Tags
    METADATA = "metadata"
    TAG_TAGS = "tag.tags"

    # Session & User (OpenInference style)
    SESSION_ID = "session.id"
    USER_ID = "user.id"
    USER_ID_TYPE = "user.id.type"
    USER_ID_HASH = "user.id.hash"
    USER_METADATA = "user.metadata"

    # Input Images
    INPUT_IMAGES = "gen_ai.input.images"

    # Eval Input
    EVAL_INPUT = "eval.input"

    # Raw Input/Output
    RAW_INPUT = "raw.input"
    RAW_OUTPUT = "raw.output"

    # Query/Response
    QUERY = "query"
    RESPONSE = "response"

    # ==========================================================================
    # Legacy LLM Attributes (used by trace adapters: openllmetry, langfuse)
    # ==========================================================================

    # Span kind alias
    FI_SPAN_KIND = SPAN_KIND  # "gen_ai.span.kind"

    # LLM-specific (llm.* prefix — legacy OpenLLMetry/OpenInference convention)
    LLM_MODEL_NAME = "llm.model_name"
    LLM_PROVIDER = "llm.provider"
    LLM_SYSTEM = "llm.system"
    LLM_TOKEN_COUNT_PROMPT = "llm.token_count.prompt"
    LLM_TOKEN_COUNT_COMPLETION = "llm.token_count.completion"
    LLM_TOKEN_COUNT_TOTAL = "llm.token_count.total"
    LLM_INVOCATION_PARAMETERS = "llm.invocation_parameters"

    # Prompt template aliases
    FI_PROMPT_TEMPLATE_NAME = PROMPT_TEMPLATE_NAME  # "gen_ai.prompt.template.name"
    LLM_PROMPT_TEMPLATE_VERSION = (
        PROMPT_TEMPLATE_VERSION  # "gen_ai.prompt.template.version"
    )
    LLM_PROMPT_TEMPLATE = "llm.prompt.template"
    LLM_PROMPT_TEMPLATE_VARIABLES = (
        PROMPT_TEMPLATE_VARIABLES  # "gen_ai.prompt.template.variables"
    )


class WorkflowAttributes:
    """
    Workflow id of the log
    """

    WORKFLOW_ID = "workflow.id"
    """
    Workflow name of the log
    """
    WORKFLOW_NAME = "workflow.name"
    """
    Voicemail detection status of the workflow
    """
    WORKFLOW_VOICEMAIL_DETECTION = "workflow.voicemail_detection"
    """
    Is background sound enabled in the workflow
    """
    WORKFLOW_BACKGROUND_SOUND = "workflow.background_sound"
    """
    Voicemail message of the workflow
    """
    WORKFLOW_VOICEMAIL_MESSAGE = "workflow.voicemail_message"


class TurnLatencyAttributes:
    MODEL_LATENCY = "model_latency"
    """
    The latency of the model
    """
    VOICE_LATENCY = "voice_latency"
    """
    The latency of the voice
    """
    TRANSCRIBER_LATENCY = "transcriber_latency"
    """
    The latency of the transcriber
    """
    ENDPOINTING_LATENCY = "endpointing_latency"
    """
    The latency of the endpointing
    """
    TURN_LATENCY = "turn_latency"
    """
    The latency of the turn
    """


class PerformanceMetrics:
    """
    Turn Latencies
    """

    TURN_LATENCIES = "performance_metrics.turn_latencies"
    """
    Average model latency
    """
    MODEL_LATENCY_AVERAGY = "performance_metrics.model_latency_average"
    """
    Average voice latency
    """
    VOICE_LATENCY_AVERAGE = "performance_metrics.voice_latency_average"
    """
    Average transcriber latency
    """
    TRANSCRIBER_LATENCY_AVERAGE = "performance_metrics.transcriber_latency_average"
    """
    Average endpointing latency
    """
    ENDPOINTING_LATENCY_AVERAGE = "performance_metrics.endpointing_latency_average"
    """
    Average turn latency
    """
    TURN_LATENCY_AVERAGE = "performance_metrics.turn_latency_average"
    """
    Average from transport latency
    """
    FROM_TRANSPORT_LATENCY_AVERAGE = (
        "performance_metrics.from_transport_latency_average"
    )
    """
    Average to transport latency
    """
    TO_TRANSPORT_LATENCY_AVERAGE = "performance_metrics.to_transport_latency_average"
    """
    Number of times user was interrupted
    """
    NUM_USER_INTERRUPTED = "performance_metrics.num_user_interrupted"
    """
    Number of times assistant was interrupted
    """
    NUM_ASSISTANT_INTERRUPTED = "performance_metrics.num_assistant_interrupted"


class MessageAttributes:
    """
    Attributes for a message sent to or from an LLM
    """

    MESSAGE_ROLE = "message.role"
    """
    The role of the message, such as "user", "agent", "function".
    """
    MESSAGE_CONTENT = "message.content"
    """
    The duration of the message (be it the customer or the agent)
    """
    MESSAGE_DURATION = "duration"
    """
    The time when the user/agent started speaking
    """
    MESSAGE_START_TIME = "start_time"
    """
    The content of the message to or from the llm, must be a string.
    """
    MESSAGE_CONTENTS = "message.contents"
    """
    The message contents to the llm, it is an array of
    `message_content` prefixed attributes.
    """
    MESSAGE_NAME = "message.name"
    """
    The name of the message, often used to identify the function
    that was used to generate the message.
    """
    MESSAGE_TOOL_CALLS = "message.tool_calls"
    """
    The tool calls generated by the model, such as function calls.
    """
    MESSAGE_FUNCTION_CALL_NAME = "message.function_call_name"
    """
    The function name that is a part of the message list.
    This is populated for role 'function' or 'agent' as a mechanism to identify
    the function that was called during the execution of a tool.
    """
    MESSAGE_FUNCTION_CALL_ARGUMENTS_JSON = "message.function_call_arguments_json"
    """
    The JSON string representing the arguments passed to the function
    during a function call.
    """
    MESSAGE_TOOL_CALL_ID = "message.tool_call_id"
    """
    The id of the tool call.
    """


class MessageContentAttributes:
    """
    Attributes for the contents of user messages sent to an LLM.
    """

    MESSAGE_CONTENT_TYPE = "message_content.type"
    """
    The type of the content, such as "text" or "image" or "audio" or "video".
    """

    MESSAGE_CONTENT_TEXT = "message_content.text"
    """
    The text content of the message, if the type is "text".
    """
    MESSAGE_CONTENT_IMAGE = "message_content.image"
    """
    The image content of the message, if the type is "image".
    An image can be made available to the model by passing a link to
    the image or by passing the base64 encoded image directly in the
    request.
    """
    MESSAGE_CONTENT_AUDIO = "message_content.audio"
    """
    The audio content of the message, if the type is "audio".
    An audio file can be made available to the model by passing a link to
    the audio file or by passing the base64 encoded audio directly in the
    request.
    """
    MESSAGE_AUDIO_TRANSCRIPT = "message_content.audio.transcript"
    """
    Represents the transcript of the audio content in the message.
    """
    MESSAGE_CONTENT_VIDEO = "message_content.video"
    """
    The video content of the message, if the type is "video".
    """


class ConversationAttributes:
    """
    Attributes for a conversation.
    """

    CONVERSATION_TRANSCRIPT = "conversation.transcript"
    """
    The transcript of the conversation.
    """
    CONVERSATION_RECORDING = "conversation.recording"
    """
    The recording of the conversation.
    """
    STEREO = "stereo"
    """
    The stereo recording of the conversation.
    """
    MONO_COMBINED = "mono.combined"
    """
    The combined recording of the conversation.
    """
    MONO_CUSTOMER = "mono.customer"
    """
    The customer recording of the conversation.
    """
    MONO_ASSISTANT = "mono.assistant"
    """
    The assistant recording of the conversation.
    """
    PROVIDER_LOG_ISSUES = "conversation.provider_log.issues"
    """
    Warning and error lines of the provider's own call log, as a JSON list.
    """


class CallAttributes:
    """Provider-agnostic attributes for voice call metadata."""

    TOTAL_TURNS = "call.total_turns"
    """Total number of user/agent conversation turns in the call."""

    DURATION = "call.duration"
    """Total call duration in seconds."""

    PARTICIPANT_PHONE_NUMBER = "call.participant_phone_number"
    """Phone number of the call participant."""

    STATUS = "call.status"
    """Raw provider call status (e.g., 'ended', 'error', 'done')."""

    USER_WPM = "call.user_wpm"
    """User's words per minute during the call."""

    BOT_WPM = "call.bot_wpm"
    """Bot's words per minute during the call."""

    TALK_RATIO = "call.talk_ratio"
    """Ratio of bot talk time to user talk time."""


class OpenInferenceSpanKindValues(Enum):
    TOOL = "TOOL"
    CHAIN = "CHAIN"
    LLM = "LLM"
    RETRIEVER = "RETRIEVER"
    EMBEDDING = "EMBEDDING"
    AGENT = "AGENT"
    RERANKER = "RERANKER"
    UNKNOWN = "UNKNOWN"
    GUARDRAIL = "GUARDRAIL"
    EVALUATOR = "EVALUATOR"
    CONVERSATION = "CONVERSATION"


class FiLLMProviderValues(Enum):
    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    COHERE = "cohere"
    MISTRALAI = "mistralai"
    GOOGLE = "google"
    AZURE = "azure"
    AWS = "aws"
    VERTEXAI = "vertexai"


def _finite_json_float(text: str) -> float:
    number = float(text)
    if not math.isfinite(number):
        raise ValueError("JSON number is not finite")
    return number


def _reject_json_constant(text: str):
    raise ValueError(f"JSON constant {text} is not finite")


class AttributeDecoder:
    @staticmethod
    def get_nested_value(attributes: dict[str, Any], key: str) -> Any:
        """Get nested attribute value using dot notation."""
        if not attributes or not key:
            return None

        parts = key.split(".")
        current = attributes

        for part in parts:
            if not isinstance(current, dict):
                return None

            # Handle array indexing
            if "[" in part and "]" in part:
                try:
                    base_key, index_str = part[:-1].split("[")
                    index = int(index_str)
                    array_value = current.get(base_key)
                    if not isinstance(array_value, list | tuple) or index >= len(
                        array_value
                    ):
                        return None
                    current = array_value[index]
                except (ValueError, KeyError, IndexError):
                    return None
            else:
                current = current.get(part)
                if current is None:
                    return None

        return current

    @staticmethod
    def parse_json_string(value: str | None) -> Any:
        try:
            if value is None:
                return None

            # If already a dict, list, or primitive type, return as is
            if isinstance(value, dict | list | int | float | bool):
                return value

            # Handle string values
            if isinstance(value, str):
                try:
                    return json.loads(value)
                except (json.JSONDecodeError, TypeError):
                    # If not valid JSON, return the string as is
                    return value

            # For any other type, try to convert to string representation
            return str(value)

        except Exception as e:
            # Log error and return None in case of unexpected errors
            logger.exception(f"Error parsing value in parse_json_string: {str(e)}")
            return None

    @staticmethod
    def parse_nested_json(data: Any) -> Any:
        """
        Recursively parse any JSON strings within a data structure.
        Works on dictionaries, lists, and individual values.

        Args:
            data: Input data that may contain JSON strings

        Returns:
            Parsed data structure with all JSON strings converted to Python objects
        """
        try:
            # Handle dictionaries
            if isinstance(data, dict):
                return {
                    k: AttributeDecoder.parse_nested_json(v) for k, v in data.items()
                }

            # Handle lists
            if isinstance(data, list):
                return [AttributeDecoder.parse_nested_json(item) for item in data]

            # Handle strings that might be JSON
            if isinstance(data, str):
                try:
                    # A number that is not finite ("1e309", "NaN") cannot be
                    # stored in a JSON column: such a string stays a string.
                    parsed = json.loads(
                        data,
                        parse_float=_finite_json_float,
                        parse_constant=_reject_json_constant,
                    )
                    return AttributeDecoder.parse_nested_json(
                        parsed
                    )  # Recursively parse the result
                except ValueError:
                    return data  # Return original string if not valid JSON

            # Return other types as-is
            return data

        except Exception as e:
            logger.warning(f"Error in parse_nested_json: {str(e)}")
            return data

    @classmethod
    def decode_messages(
        cls, attributes: dict[str, Any], prefix: str
    ) -> list[dict[str, Any]]:
        """Decode message arrays from attributes."""
        messages = []
        index = 0

        while True:
            base_key = f"{prefix}.{index}.message"
            content = cls.get_nested_value(attributes, f"{base_key}.content")

            if content is None:
                break

            role = cls.get_nested_value(attributes, f"{base_key}.role")
            tool_calls = cls.get_nested_value(attributes, f"{base_key}.tool_calls")

            message = {"role": role, "content": content}
            if tool_calls:
                message["tool_calls"] = tool_calls

            messages.append(message)
            index += 1

        return messages


def get_user_id_type(user_id_type: str | None) -> str | None:
    """
    Determines the type of user ID based on its format.
    """
    if user_id_type is None:
        return None
    match user_id_type:
        case "email":
            return UserIdType.EMAIL.value
        case "phone":
            return UserIdType.PHONE.value
        case "uuid":
            return UserIdType.UUID.value
        case _:
            return UserIdType.CUSTOM.value


def is_no_session(value: Any) -> bool:
    """Return True when a ``session.id`` value means "no session".

    Every writer that turns ``session.id`` into a session (session row,
    grouping key, deterministic session id, trace session column) shares this
    rule, and the collector applies the same one (``normalization.NoSession``):
    an absent value, the empty string, the number 0 (int or float, including
    -0.0), ``False``, empty bytes and a list or mapping (which cannot name a
    session) are no session. Every other value is a session, including the
    strings ``"0"`` and ``"false"``. The rule applies to newly ingested spans
    only; stored rows are not regrouped.
    """
    if value is None:
        return True
    if isinstance(value, str):
        return value == ""
    if isinstance(value, (bool, int, float)):
        return value == 0
    if isinstance(value, (bytes, bytearray)):
        return len(value) == 0
    if isinstance(value, (list, tuple, dict)):
        logger.warning("session_id_not_scalar", value_type=type(value).__name__)
        return True
    return False


def session_name_from_attributes(attributes: dict[str, Any]) -> Any:
    """Return the span's ``session.id`` value, or None when it has no session."""
    value = attributes.get(SpanAttributes.SESSION_ID)
    return None if is_no_session(value) else value


class ResourceLimitError(Exception):
    """Custom exception for resource limit errors."""

    pass


DECODER = AttributeDecoder()
_SAMPLING_RATIO = "fi.sampling.ratio"
_VALIDATED_SAMPLING_RATIO = "fi.sampling.ratio.validated"


def _parse_span_attributes(attributes: dict[str, Any]) -> dict[str, Any]:
    parsed = DECODER.parse_nested_json(attributes)
    # process_attributes drops nonnumeric wire ratios and any sender's marker.
    # Stamp *after* decoding: old Python writers turned the string "true" into
    # a JSON boolean, which lives in a different ClickHouse map.
    if _SAMPLING_RATIO in attributes:
        parsed[_VALIDATED_SAMPLING_RATIO] = "true"
    return parsed


def convert_otel_span_to_observation_span(
    otel_span, organization_id=None, user_id=None, workspace_id=None
):
    """
    Convert an OTel span dictionary to an ObservationSpan object with mapped fields.

    Supports multiple semantic conventions (FI, OTEL GenAI, OpenLLMetry, OpenInference)
    through attribute aliasing. Implements dual storage - storing both normalized
    column values and raw attributes for future-proofing.
    """
    try:
        normalize_span(otel_span)
        # A span that names no trace is unreadable; no trace is made up for it.
        if not otel_span.get("trace_id"):
            raise ValueError("A span needs a trace_id.")
        if requires_immutable_admission(otel_span["attributes"]):
            raise ValueError(CONTRACT["admission_error"])
        store_details(otel_span)
        project_name = otel_span.get("project_name")
        project_type = otel_span.get("project_type")
        project = get_or_create_project(
            project_name,
            organization_id,
            project_type,
            user_id,
            workspace_id,
        )
        attributes = process_attributes(
            otel_span.get("attributes", {}),
            org_id=organization_id,
            workspace_id=getattr(project, "workspace_id", None),
            project_name=project_name,
            project_type=project_type,
            trace_id=otel_span.get("trace_id"),
            span_id=otel_span.get("span_id"),
        )

        # Detect semantic convention source
        semconv_source = detect_semconv(attributes)

        # Use AttributeRegistry for span kind (supports multiple conventions)
        # Try gen_ai.span.kind / openinference.span.kind first
        raw_span_kind = get_attribute(attributes, "span_kind", "")
        if not raw_span_kind:
            # Fallback: derive span kind from operation name
            raw_span_kind = get_attribute(attributes, "operation_name", "")
        span_kind = AttributeRegistry.normalize_span_kind(raw_span_kind).upper()

        # Extract operation_name (what the span DOES, separate from span kind)
        operation_name = get_attribute(attributes, "operation_name")

        # Initialize decoder
        decoder = AttributeDecoder()
        # Get common data
        eval_tags = otel_span.get("eval_tags")
        # Large base64 media leaves span I/O for object storage (hide_io: none).
        attributes = offload_span_media(attributes, project)
        metadata = otel_span.get("metadata") or attributes.get(SpanAttributes.METADATA)
        project_version_id = otel_span.get("project_version_id")
        project_version = get_or_create_project_version(
            project_id=project.id,
            project_version_name=otel_span.get("project_version_name"),
            project_version_id=project_version_id,
            eval_tags=eval_tags,
            metadata=metadata,
            project_type=otel_span.get("project_type"),
        )
        trace_id = otel_span.get("trace_id")
        span_id = otel_span.get("span_id")
        latency = otel_span.get("latency")
        session_name = session_name_from_attributes(attributes)

        attributes[SpanAttributes.RESPONSE] = decoder.parse_json_string(
            attributes.get("fi.llm.output")
            or attributes.get(SpanAttributes.OUTPUT_VALUE, "")
        )

        input_val = content_attribute(attributes, "input", decoder.parse_nested_json)
        output_val = content_attribute(attributes, "output", decoder.parse_nested_json)

        end_user = None
        if attributes.get(SpanAttributes.USER_ID):
            end_user = {
                "user_id": attributes.get(SpanAttributes.USER_ID),
                "user_id_type": get_user_id_type(
                    attributes.get(SpanAttributes.USER_ID_TYPE)
                ),
                "user_id_hash": attributes.get(SpanAttributes.USER_ID_HASH),
                "metadata": attributes.get(SpanAttributes.USER_METADATA, {}),
            }
        prompt_details = None

        if attributes.get(SpanAttributes.PROMPT_TEMPLATE_NAME):
            prompt_details = {
                "prompt_template_name": attributes.get(
                    SpanAttributes.PROMPT_TEMPLATE_NAME, None
                ),
                "prompt_template_version": attributes.get(
                    SpanAttributes.PROMPT_TEMPLATE_VERSION, None
                ),
                "prompt_template_label": attributes.get(
                    SpanAttributes.PROMPT_TEMPLATE_LABEL, None
                ),
                "prompt_template_variables": attributes.get(
                    SpanAttributes.PROMPT_TEMPLATE_VARIABLES, None
                ),
            }

        # Use AttributeRegistry for token counts (supports multiple conventions)
        prompt_tokens = get_attribute(attributes, "input_tokens")
        completion_tokens = get_attribute(attributes, "output_tokens")
        total_tokens = get_attribute(attributes, "total_tokens")

        # Extract resource attributes if present (for OTLP format)
        resource_attributes = otel_span.get("resource", {}).get("attributes", {})

        # Use AttributeRegistry for model name (supports multiple conventions)
        model = get_attribute(attributes, "model_name")
        from tfc.middleware.workspace_context import workspace_context, workspace_scope_is_empty

        # The resolved project, not a worker's ambient context, owns the price.
        # Invalid/denied ownership must disable custom lookup, not broaden it to
        # the organization. Catalog and producer-reported costs remain usable.
        pricing_workspace = getattr(project, "workspace", None)
        pricing_organization_id = (
            organization_id
            if organization_id is not None
            and not workspace_scope_is_empty()
            and getattr(pricing_workspace, "id", None) is not None
            and str(getattr(project, "organization_id", None)) == str(organization_id)
            and str(getattr(pricing_workspace, "organization_id", None)) == str(organization_id)
            else None
        )
        span_start = otel_span_start(otel_span)
        with workspace_context(pricing_workspace):
            cost = calculate_cost(
                attributes=attributes,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                model=model,
                organization_id=pricing_organization_id,
                resource_attributes=resource_attributes,
                span_time=span_start,
                project_type=project.trace_type,
                workspace=pricing_workspace,
            )
            user_cost_input = attributes.get("gen_ai.cost.input") or attributes.get(
                "llm.cost.prompt"
            )
            user_cost_output = attributes.get("gen_ai.cost.output") or attributes.get(
                "llm.cost.completion"
            )
            if cost is not None:
                try:
                    cost = float(cost)
                except (ValueError, TypeError):
                    cost = 0
            elif user_cost_input is not None or user_cost_output is not None:
                try:
                    cost = float(user_cost_input or 0) + float(user_cost_output or 0)
                except (ValueError, TypeError):
                    cost = 0
            else:
                cost = calculate_cost_from_tokens(
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    model=model,
                    organization_id=pricing_organization_id,
                    via_openrouter=_is_openrouter(attributes, resource_attributes),
                    span_time=span_start,
                )

        # Use AttributeRegistry for provider (supports multiple conventions)
        provider = attributes.get(SpanAttributes.PROVIDER_NAME) or get_attribute(
            attributes, "provider"
        )

        # Parse attributes once for both fields (backward compatibility)
        parsed_attributes = _parse_span_attributes(attributes)

        observation_span = {
            "id": span_id,
            "name": otel_span.get("name", ""),
            "observation_type": get_observation_type(span_kind),
            "operation_name": operation_name,
            "start_time": span_start,
            "end_time": timezone.make_aware(
                datetime.fromtimestamp(otel_span.get("end_time", 0) / 1e9)
            ),
            "input": input_val,
            "output": output_val,
            "model": model,
            "model_parameters": decoder.parse_json_string(
                attributes.get(
                    SpanAttributes.REQUEST_PARAMETERS,
                    attributes.get(SpanAttributes.LLM_INVOCATION_PARAMETERS),
                )
            ),
            "latency_ms": latency,
            "org_id": organization_id,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "response_time": float(latency) if latency else None,
            "tags": decoder.parse_json_string(
                attributes.get(SpanAttributes.TAG_TAGS, [])
            ),
            "metadata": decoder.parse_json_string(metadata) if metadata else None,
            "span_events": decoder.parse_json_string(otel_span.get("events", [])),
            "status": otel_span.get("status", "UNSET"),
            "status_message": otel_span.get("status_message"),
            "provider": provider,
            "parent_span_id": otel_span.get("parent_id"),
            "project": project,
            **({"project_version": project_version} if project_version else {}),
            "trace_id": trace_id,
            # Unified attribute storage - span_attributes is the canonical source
            # eval_attributes kept for backward compatibility (same data)
            "span_attributes": parsed_attributes,
            "eval_attributes": parsed_attributes,  # Deprecated: same as span_attributes
            "eval_status": StatusType.NOT_STARTED.value,
            # A reported amount (zero included) or an estimate. With no price
            # this is 0, as in the batch writer, and a qualified span's
            # fi.cost.kind reads "unknown".
            "cost": cost,
            "resource_attributes": resource_attributes,
            "semconv_source": semconv_source,
        }

        return {
            "end_user": end_user,
            "prompt_details": prompt_details,
            "trace": trace_id,
            "observation_span": observation_span,
            "project": project,
            "project_version": project_version,
            "eval_tags": project_version.eval_tags if project_version else [],
            "session_name": session_name,
            "project_type": (
                otel_span.get("project_type")
                if otel_span.get("project_type")
                else "experiment"
            ),
        }

    except (ResourceLimitError, DatabaseError, InterfaceError):
        # A limit, or a database that cannot answer, is not a bad span: each
        # keeps its own type so the caller can answer it by kind.
        raise
    except Exception as e:
        raise ValueError(
            f"Error converting OTel span to Observation span: {str(e)}"
        ) from e


def filter_eval_attributes(attributes: dict[str, Any]) -> dict[str, Any]:
    """
    DEPRECATED: This function is no longer needed.

    Previously filtered out specific keys from attributes, but now we store
    all attributes in span_attributes without filtering.

    This function is kept for backward compatibility but simply returns
    the attributes unchanged. It will be removed in a future release.

    Args:
        attributes: Dictionary of attributes

    Returns:
        The same dictionary unchanged (no longer filters)
    """
    # DEPRECATED: No longer filtering - all attributes go to span_attributes
    # The excluded keys (fi.llm.input, fi.llm.output, eval.input) are already
    # stored in dedicated columns (input, output), so having them in
    # span_attributes doesn't cause duplication issues.
    return attributes


_TRACE_IMAGE_USAGE_NS = uuid.UUID("00bbfe7b-8aa5-4efa-a562-02d398fc613e")


def _trace_image_usage_id(
    org_id, workspace_id, project_name, project_type, trace_id, span_id, attribute_key
):
    if not (org_id and workspace_id and project_name and trace_id and span_id):
        return None
    try:
        trace_key = uuid.UUID(str(trace_id)).hex
    except ValueError:
        return None
    # Project allocation can roll back after upload. Use the project lookup
    # identity, including the resolved workspace, rather than the project row ID.
    name = json.dumps(
        [
            str(org_id),
            str(workspace_id),
            str(project_name),
            _get_project_type(project_type),
            trace_key,
            str(span_id),
            attribute_key,  # Includes the flattened attachment index.
        ]
    )
    return str(uuid.uuid5(_TRACE_IMAGE_USAGE_NS, name))


def upload_content_to_s3(
    content: Any, content_type: str, org_id=None, *, usage_event_id=None
) -> str:
    if content_type not in ["audio", "image", "video"]:
        raise ValueError(
            f"Invalid content_type: {content_type}. Must be 'audio', 'image' or 'video'"
        )

    if content_type == "image":
        return upload_image_to_s3(content, org_id=org_id, usage_event_id=usage_event_id)
    elif content_type == "audio":
        return upload_audio_to_s3(content, org_id=org_id)
    elif content_type == "video":
        return upload_video_to_s3(content, thumbnail=True, org_id=org_id)


def process_attributes(
    attributes: dict[str, Any],
    org_id=None,
    *,
    workspace_id=None,
    project_name=None,
    project_type=None,
    trace_id=None,
    span_id=None,
) -> dict[str, Any]:
    pattern = re.compile(
        rf"^(?:{SpanAttributes.OUTPUT_MESSAGES}|{SpanAttributes.INPUT_MESSAGES}).*\.({MessageContentAttributes.MESSAGE_CONTENT_IMAGE}|{MessageContentAttributes.MESSAGE_CONTENT_AUDIO}|{MessageContentAttributes.MESSAGE_CONTENT_VIDEO})$"
    )

    updated_attributes = attributes.copy()
    # Also sanitize the legacy PG/CDC ingest path before span_attributes is
    # persisted. The numeric bounds reject NaN/Inf without coercing strings or
    # booleans into probabilities; v2's adapter validates direct/backfill writes.
    updated_attributes.pop(_VALIDATED_SAMPLING_RATIO, None)
    ratio = attributes.get(_SAMPLING_RATIO)
    if not (
        isinstance(ratio, (int, float))
        and not isinstance(ratio, bool)
        and 0 < ratio <= 1
    ):
        updated_attributes.pop(_SAMPLING_RATIO, None)

    for key in attributes.keys():
        match = pattern.match(key)
        if match:
            content = attributes[key]
            content_type = match.group(1).split(".")[-1]

            try:
                if content_type == "video":
                    result = upload_content_to_s3(content, content_type, org_id=org_id)
                    if isinstance(result, tuple):
                        video_url, thumbnail_url = result
                        updated_attributes[key] = video_url
                        if thumbnail_url:
                            thumbnail_key = f"{key}.thumbnail"
                            updated_attributes[thumbnail_key] = thumbnail_url
                    else:
                        updated_attributes[key] = result
                elif content_type == "image":
                    event_id = _trace_image_usage_id(
                        org_id,
                        workspace_id,
                        project_name,
                        project_type,
                        trace_id,
                        span_id,
                        key,
                    )
                    updated_attributes[key] = upload_content_to_s3(
                        content, content_type, org_id=org_id, usage_event_id=event_id
                    )
                else:
                    url = upload_content_to_s3(content, content_type, org_id=org_id)
                    updated_attributes[key] = url
            except Exception as e:
                logger.exception(
                    f"Failed to upload {content_type} content for {key}: {str(e)}"
                )

    return updated_attributes


def _deduct_project_creation_cost(
    organization, project_type, existing=False, workspace=None, project_id=None
):
    """
    Deduct cost for project creation.
    Returns the call log row if successful, raises ResourceLimitError if not allowed.
    """
    call_type = (
        APICallTypeChoices.PROTOTYPE_ADD.value
        if project_type == "experiment"
        else APICallTypeChoices.OBSERVE_ADD.value
    )

    call_log_row = log_and_deduct_cost_for_resource_request(
        organization,
        call_type,
        config={"existing": existing, "project_id": project_id},
        workspace=workspace,
    )

    if (
        call_log_row is None
        or call_log_row.status == APICallStatusChoices.RESOURCE_LIMIT.value
    ):
        raise ResourceLimitError(
            # PROPOSED copy; keep in sync with INSUFFICIENT_CREDITS.
            "This request could not be completed. Try again later; "
            "if it keeps happening, contact your administrator."
        )

    return call_log_row


def _update_call_log_status(call_log_row):
    call_log_row.status = APICallStatusChoices.SUCCESS.value
    call_log_row.save(update_fields=["status"])


def _get_project_type(project_type: str) -> str:
    valid_project_types = [t[0] for t in PROJECT_TYPES]
    return "experiment" if project_type not in valid_project_types else project_type


def get_or_create_project(
    project_name: str,
    organization_id: str,
    project_type: str,
    user_id: str,
    workspace_id=None,
    source: str = ProjectSourceChoices.PROTOTYPE.value,
) -> Project | None:
    if agent_id_in_simulation_project_name(project_name) is not None:
        raise ReservedProjectNameError(RESERVED_PROJECT_NAME_MESSAGE)
    try:
        project_type = _get_project_type(project_type)

        # Resolve organization and workspace upfront so all queries
        # match the full unique constraint (name, trace_type, org, workspace).
        try:
            organization = Organization.objects.get(id=organization_id)
        except Organization.DoesNotExist as e:
            raise Exception(f"Organization {organization_id} does not exist") from e

        workspace = None
        if workspace_id:
            workspace = Workspace.objects.get(id=workspace_id, organization=organization)

        if not workspace:
            workspace = Workspace.objects.get(
                organization=organization, is_default=True, is_active=True
            )

        # Check if project already exists (no locks)
        try:
            return Project.no_workspace_objects.get(
                name=project_name,
                trace_type=project_type,
                organization=organization,
                workspace=workspace,
            )
        except Project.DoesNotExist:
            pass

        # Create project, relying on the DB unique constraint
        # (unique_project_per_org_type) to handle concurrent races instead
        # of SELECT FOR UPDATE which causes lock contention under high
        # concurrency on the same organization.
        try:
            with transaction.atomic():
                project = Project.no_workspace_objects.create(
                    name=project_name,
                    trace_type=project_type,
                    organization=organization,
                    workspace=workspace,
                    model_type=AIModel.ModelTypes.GENERATIVE_LLM,
                    config=get_default_project_version_config(),
                    user_id=user_id,
                    source=source,
                )
                return project
        except (IntegrityError, ValidationError) as refused:
            # Another worker created it first, so read it again. Project.save
            # runs full_clean: a rival committed before this create meets the
            # unique constraint there, as a ValidationError, and one that
            # commits during the INSERT meets it as an IntegrityError. If no
            # such project exists, the create failed for its own reason.
            try:
                return Project.no_workspace_objects.get(
                    name=project_name,
                    trace_type=project_type,
                    organization=organization,
                    workspace=workspace,
                )
            except Project.DoesNotExist:
                raise refused from None

    except (DatabaseError, InterfaceError):
        # A database that cannot answer is not a bad project name: callers
        # answer it by kind, and its text stays out of their responses.
        raise
    except Exception as e:
        raise Exception(f"Failed to create or get project: {str(e)}") from e


def _get_eval_template(eval_template_name, project):
    eval_template = EvalTemplate.no_workspace_objects.filter(
        Q(name=eval_template_name, organization=project.organization)
        | Q(name=eval_template_name, organization=None)
    ).first()

    if not eval_template:
        raise Exception(f"EvalTemplate '{eval_template_name}' not found")

    return eval_template


def _process_eval_tags(eval_tags, project, skip_invalid_mappings: bool = False):
    """
    Process and validate eval_tags.
    Returns a list of processed eval tag data ready for database operations.

    ``skip_invalid_mappings`` drops a tag whose mapping is malformed instead of
    raising. The async ingest path sets it so one bad tag cannot cost a whole
    span batch; the synchronous span endpoint leaves it off so the caller gets
    a 400.
    """
    if not eval_tags:
        return []

    # Parse JSON string if needed
    if isinstance(eval_tags, str):
        try:
            eval_tags = json.loads(eval_tags)
        except json.JSONDecodeError as e:
            raise ValueError(f"Invalid JSON format for eval_tags: {str(e)}") from e

    processed_eval_tags = []

    for eval_tag in eval_tags:
        mapping = eval_tag.get("mapping")
        custom_eval_name = eval_tag.get("custom_eval_name")
        eval_template_name = eval_tag.get("eval_name")
        model = eval_tag.get("model", None)

        eval_template = _get_eval_template(eval_template_name, project)

        if not eval_template:
            raise Exception(f"EvalTemplate '{eval_template_name}' not found")

        # Parse mapping JSON if it's a string
        if isinstance(mapping, str):
            try:
                mapping = json.loads(mapping)
            except json.JSONDecodeError as e:
                logger.exception(f"Invalid JSON format for mapping: {str(e)}")
                raise Exception(f"Invalid JSON format for mapping: {str(e)}") from e

        # One of four write paths into CustomEvalConfig.mapping, and the only
        # one that takes the values straight off the wire. Refuse a non-path
        # value here rather than in _create_custom_eval_configs, so nothing is
        # created for the whole batch when one tag is malformed.
        try:
            require_mapping_paths(mapping, f"eval tag '{custom_eval_name}'")
        except ValueError:
            if not skip_invalid_mappings:
                raise
            # Async ingest: the export already returned 200 and the activity
            # runs with max_retries=0, so raising here would drop every span in
            # the batch with no client-visible error. Drop the tag, keep the spans.
            logger.exception(
                "Skipping eval tag %r on project %s: malformed mapping",
                custom_eval_name,
                project.id,
            )
            continue

        processed_eval_tags.append(
            {
                "eval_tag": eval_tag,
                "mapping": mapping,
                "custom_eval_name": custom_eval_name,
                "eval_template": eval_template,
                "model": model,
            }
        )

    return processed_eval_tags


def _create_custom_eval_configs(processed_eval_tags, project):
    """
    Create CustomEvalConfig objects from processed eval tags.
    """
    final_eval_tags = []

    for tag_data in processed_eval_tags:
        eval_tag = tag_data["eval_tag"]
        mapping = tag_data["mapping"]
        custom_eval_name = tag_data["custom_eval_name"]
        eval_template = tag_data["eval_template"]
        model = tag_data["model"]

        custom_eval_config, created = CustomEvalConfig.objects.get_or_create(
            project=project,
            name=custom_eval_name,
            defaults={
                "mapping": mapping,
                "eval_template": eval_template,
                "model": model,
            },
        )

        final_eval_tags.append(
            {
                "custom_eval_config_id": str(custom_eval_config.id),
                "type": eval_tag.get("type"),
                "value": eval_tag.get("value"),
            }
        )

    return final_eval_tags


def _get_project_version_number(versions_qs):
    """
    Get project version number.
    """
    latest_version = versions_qs.order_by("-created_at").first()

    version = "v1"
    if latest_version and latest_version.version:
        try:
            version_num = int(latest_version.version.replace("v", ""))
            version = f"v{version_num + 1}"
        except ValueError:
            if "_v" in latest_version.version:
                version_num = int(latest_version.version.split("_v")[1])
                version = f"{latest_version.version.split('_v')[0]}_v{version_num + 1}"
            else:
                version = f"{latest_version.version}_v2"

    return version


def get_or_create_project_version(
    project_id: uuid.UUID,
    project_version_name: str,
    project_version_id: uuid.UUID | None,
    eval_tags: list | None,
    metadata: dict | None,
    project_type: str,
    skip_invalid_eval_tags: bool = False,
) -> ProjectVersion | None:
    try:
        if project_type == "observe":
            return None

        if project_version_id:
            existing_version = ProjectVersion.objects.filter(
                id=project_version_id, project_id=project_id
            ).first()
            if existing_version:
                return existing_version

        with transaction.atomic():
            # Lock the parent project to serialize version creation and prevent race conditions.
            try:
                # Use no_workspace_objects manager to avoid the outer join issue with select_for_update
                project = Project.no_workspace_objects.select_for_update().get(
                    id=project_id
                )
            except Project.DoesNotExist as e:
                raise Project.DoesNotExist(f"Project not found: {str(e)}")  # noqa: B904

            if project_version_id:
                existing_version = ProjectVersion.objects.filter(
                    id=project_version_id, project_id=project_id
                ).first()
                if existing_version:
                    return existing_version

            if not project_version_id:
                project_version_id = uuid.uuid4()

            processed_eval_tags = _process_eval_tags(
                eval_tags, project, skip_invalid_mappings=skip_invalid_eval_tags
            )
            final_eval_tags = _create_custom_eval_configs(processed_eval_tags, project)

            versions_qs = ProjectVersion.objects.filter(project=project)
            version = _get_project_version_number(versions_qs)

            project_version = ProjectVersion.objects.create(
                id=project_version_id,
                project=project,
                name=project_version_name or f"Version {version}",
                version=version,
                eval_tags=final_eval_tags,
                start_time=datetime.now(),
                metadata=metadata or {},
                config=get_default_trace_config(),
            )
            return project_version

    except (Project.DoesNotExist, DatabaseError, InterfaceError):
        raise
    except Exception as e:
        raise Exception(f"Failed to create project version: {str(e)}")  # noqa: B904


def get_observation_type(span_kind: str) -> str:
    return (
        span_kind.lower()
        if span_kind.lower() in [t[0] for t in ObservationSpan.OBSERVATION_SPAN_TYPES]
        else "unknown"
    )


def _extract_project_and_version_keys(
    otel_spans, organization_id, user_id, workspace_id
):
    """
    Extracts unique keys for projects and versions from a list of OTel spans.
    """
    project_keys = set()
    version_keys = set()

    for otel_span in otel_spans:
        project_name = otel_span.get("project_name")
        project_type = otel_span.get("project_type")
        if project_name and project_type:
            project_keys.add(
                (project_name, organization_id, project_type, user_id, workspace_id)
            )

            version_keys.add(
                (
                    project_name,
                    project_type,
                    otel_span.get("project_version_name"),
                    otel_span.get("project_version_id"),
                    otel_span.get("eval_tags"),
                )
            )

    return project_keys, version_keys


def _bulk_get_or_create_projects(project_keys):
    """
    Efficiently gets or creates multiple projects in bulk.
    """
    projects = {}

    for p_name, org_id, p_type, u_id, w_id in project_keys:
        project = get_or_create_project(p_name, org_id, p_type, u_id, w_id)
        projects[(p_name, org_id, p_type)] = project
    return projects


def _bulk_get_or_create_project_versions(version_keys, projects, organization_id):
    """
    Efficiently gets or creates multiple project versions in bulk.
    """
    project_versions = {}
    for p_name, p_type, v_name, v_id, eval_tags in version_keys:
        project = projects.get((p_name, organization_id, p_type))
        if project:
            version_key = (project.id, v_name, v_id)
            if version_key not in project_versions:
                project_version = get_or_create_project_version(
                    project_id=project.id,
                    project_version_name=v_name,
                    project_version_id=v_id,
                    eval_tags=eval_tags,
                    metadata=None,
                    project_type=p_type,
                    # Only reached from bulk_create_observation_span_task.
                    skip_invalid_eval_tags=True,
                )
                project_versions[version_key] = project_version
    return project_versions


def _convert_single_span(otel_span, projects, project_versions, organization_id):
    """
    Converts a single OTel span dictionary into the target ObservationSpan format.

    Supports multiple semantic conventions through attribute aliasing and
    implements dual storage for future-proofing.
    """
    normalize_span(otel_span)
    if requires_immutable_admission(otel_span["attributes"]):
        raise ValueError(CONTRACT["admission_error"])
    store_details(otel_span)
    # Link Project and Version
    project_name = otel_span.get("project_name")
    project_type = otel_span.get("project_type")
    project = projects.get((project_name, organization_id, project_type))
    image_usage_span_id = otel_span.get("span_id")
    # OTLP protobuf IDs arrive as decoded hex, while old JSON could use
    # uppercase hex. Canonicalize those bytes only for the OTLP image key.
    if isinstance(image_usage_span_id, str) and re.fullmatch(
        r"[0-9a-fA-F]{16}", image_usage_span_id
    ):
        image_usage_span_id = image_usage_span_id.lower()
    attributes = process_attributes(
        otel_span.get("attributes", {}),
        org_id=organization_id,
        workspace_id=getattr(project, "workspace_id", None),
        project_name=project_name,
        project_type=project_type,
        trace_id=otel_span.get("trace_id"),
        span_id=image_usage_span_id,
    )

    # Detect semantic convention source
    semconv_source = detect_semconv(attributes)

    # Use AttributeRegistry for span kind (supports multiple conventions)
    # Try gen_ai.span.kind / openinference.span.kind first
    raw_span_kind = get_attribute(attributes, "span_kind", "")
    if not raw_span_kind:
        # Fallback: derive span kind from operation name
        raw_span_kind = get_attribute(attributes, "operation_name", "")
    span_kind = AttributeRegistry.normalize_span_kind(raw_span_kind).upper()

    # Extract operation_name (what the span DOES, separate from span kind)
    operation_name = get_attribute(attributes, "operation_name")

    # Large base64 media leaves span I/O for object storage (hide_io: none).
    attributes = offload_span_media(attributes, project)

    project_version = None
    if project:
        project_version_name = otel_span.get("project_version_name")
        project_version_id = otel_span.get("project_version_id")
        version_key = (project.id, project_version_name, project_version_id)
        project_version = project_versions.get(version_key)
    else:
        raise Exception(
            f"Project not found for version data: project_name={project_name}, project_type={project_type}"
        )

    # Process Input/Output
    input_val = attributes.get("fi.llm.input") or attributes.get(
        SpanAttributes.INPUT_VALUE
    )
    if (
        input_val in [None, "", "[]", []]
        and attributes.get(SpanAttributes.RAW_INPUT) is not None
    ):
        input_val = attributes.get(SpanAttributes.RAW_INPUT)
    if input_val in [None, "", "[]", []]:
        input_val = attributes.get("gen_ai.input.messages")
    if input_val in [None, "", "[]", []]:
        # OTel GenAI execute_tool: arguments only (fi-collector parity).
        input_val = attributes.get("gen_ai.tool.call.arguments")
    input_val = DECODER.parse_nested_json(input_val) if input_val else None

    output_val = attributes.get("fi.llm.output") or attributes.get(
        SpanAttributes.OUTPUT_VALUE
    )
    if (
        output_val in [None, "", "[]", []]
        and attributes.get(SpanAttributes.RAW_OUTPUT) is not None
    ):
        output_val = attributes.get(SpanAttributes.RAW_OUTPUT)
    if output_val in [None, "", "[]", []]:
        output_val = attributes.get("gen_ai.output.messages")
    if output_val in [None, "", "[]", []]:
        output_val = attributes.get("gen_ai.tool.call.result")
    output_val = DECODER.parse_nested_json(output_val) if output_val else None

    # Prepare End User data
    end_user = None
    if attributes.get(SpanAttributes.USER_ID):
        end_user = {
            "user_id": attributes.get(SpanAttributes.USER_ID),
            "user_id_type": get_user_id_type(
                attributes.get(SpanAttributes.USER_ID_TYPE)
            ),
            "user_id_hash": attributes.get(SpanAttributes.USER_ID_HASH),
            "metadata": attributes.get(SpanAttributes.USER_METADATA, {}),
            "project": project,
        }

    # Prepare Prompt Details
    prompt_details = None
    if attributes.get(SpanAttributes.PROMPT_TEMPLATE_NAME):
        prompt_details = {
            "prompt_template_name": attributes.get(SpanAttributes.PROMPT_TEMPLATE_NAME),
            "prompt_template_version": attributes.get(
                SpanAttributes.PROMPT_TEMPLATE_VERSION
            ),
            "prompt_template_label": attributes.get(
                SpanAttributes.PROMPT_TEMPLATE_LABEL
            ),
            "prompt_template_variables": attributes.get(
                SpanAttributes.PROMPT_TEMPLATE_VARIABLES
            ),
        }

    # Construct the final ObservationSpan dictionary
    trace_id = otel_span.get("trace_id")
    latency = otel_span.get("latency")

    # Use AttributeRegistry for token counts (supports multiple conventions)
    prompt_tokens = get_attribute(attributes, "input_tokens")
    completion_tokens = get_attribute(attributes, "output_tokens")
    total_tokens = get_attribute(attributes, "total_tokens")

    # Extract resource attributes if present (for OTLP format)
    resource_attributes = otel_span.get("resource", {}).get("attributes", {})

    # Use AttributeRegistry for model name (supports multiple conventions)
    model = get_attribute(attributes, "model_name")
    from tfc.middleware.workspace_context import workspace_context, workspace_scope_is_empty

    # The async activity supplies server-resolved projects, but has no ambient
    # workspace. Bind only while pricing to retain default/legacy-NULL visibility.
    pricing_workspace = getattr(project, "workspace", None)
    pricing_organization_id = (
        organization_id
        if organization_id is not None
        and not workspace_scope_is_empty()
        and getattr(pricing_workspace, "id", None) is not None
        and str(getattr(project, "organization_id", None)) == str(organization_id)
        and str(getattr(pricing_workspace, "organization_id", None)) == str(organization_id)
        else None
    )
    openrouter_resource = otel_span.get("_openrouter_resource", False)
    # Parsers without a raw model alias (e.g. Langfuse) use the adapted name.
    pricing_model = otel_span.get("_pricing_model") or model
    span_start = otel_span_start(otel_span)
    with workspace_context(pricing_workspace):
        cost = calculate_cost(
            span_time=span_start,
            openrouter_resource=openrouter_resource,
            attributes=attributes,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            model=pricing_model,
            organization_id=pricing_organization_id,
            resource_attributes=resource_attributes,
            project_type=project.trace_type,
            workspace=pricing_workspace,
        )
        user_cost_input = attributes.get("gen_ai.cost.input") or attributes.get(
            "llm.cost.prompt"
        )
        user_cost_output = attributes.get("gen_ai.cost.output") or attributes.get(
            "llm.cost.completion"
        )
        if cost is not None:
            try:
                cost = float(cost)
            except (ValueError, TypeError):
                cost = 0
        elif user_cost_input is not None or user_cost_output is not None:
            try:
                cost = float(user_cost_input or 0) + float(user_cost_output or 0)
            except (ValueError, TypeError):
                cost = 0
        else:
            cost = calculate_cost_from_tokens(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                model=pricing_model,
                organization_id=pricing_organization_id,
                via_openrouter=openrouter_resource or _is_openrouter(attributes, resource_attributes),
                span_time=span_start,
            )

    # Use AttributeRegistry for provider (supports multiple conventions)
    provider = attributes.get(SpanAttributes.PROVIDER_NAME) or get_attribute(
        attributes, "provider"
    )

    # Parse attributes once for both fields (backward compatibility)
    parsed_attributes = _parse_span_attributes(attributes)

    observation_span_dict = {
        "id": otel_span.get("span_id"),
        "name": otel_span.get("name", ""),
        "observation_type": get_observation_type(span_kind),
        "operation_name": operation_name,
        "start_time": span_start,
        "end_time": timezone.make_aware(
            datetime.fromtimestamp(otel_span.get("end_time", 0) / 1e9)
        ),
        "input": input_val,
        "output": output_val,
        "model": model,
        "model_parameters": DECODER.parse_json_string(
            attributes.get(
                SpanAttributes.REQUEST_PARAMETERS,
                attributes.get(SpanAttributes.LLM_INVOCATION_PARAMETERS),
            )
        ),
        "latency_ms": latency,
        "org_id": organization_id,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "response_time": float(latency) if latency else None,
        "tags": DECODER.parse_json_string(attributes.get(SpanAttributes.TAG_TAGS, [])),
        "metadata": (
            DECODER.parse_json_string(otel_span.get("metadata"))
            if otel_span.get("metadata")
            else None
        ),
        "span_events": DECODER.parse_json_string(otel_span.get("events", [])),
        "status": otel_span.get("status", "UNSET"),
        "status_message": otel_span.get("status_message"),
        "provider": provider,
        "parent_span_id": otel_span.get("parent_id"),
        "project": project,
        **({"project_version": project_version} if project_version else {}),
        "trace_id": trace_id,
        # Unified attribute storage - span_attributes is the canonical source
        # eval_attributes kept for backward compatibility (same data)
        "span_attributes": parsed_attributes,
        "eval_attributes": parsed_attributes,  # Deprecated: same as span_attributes
        "eval_status": StatusType.NOT_STARTED.value,
        "cost": cost,
        "resource_attributes": resource_attributes,
        "semconv_source": semconv_source,
    }

    return {
        "end_user": end_user,
        "prompt_details": prompt_details,
        "trace": trace_id,
        "observation_span": observation_span_dict,
        "project": project,
        "project_version": project_version,
        "eval_tags": project_version.eval_tags if project_version else [],
        "session_name": session_name_from_attributes(attributes),
        "project_type": project_type if project_type else "experiment",
    }


def bulk_convert_otel_spans_to_observation_spans(
    otel_spans, organization_id=None, user_id=None, workspace_id=None, *, projects=None
):
    """
    Converts a list of OTel span dictionaries to ObservationSpan objects with mapped fields in bulk.
    This function orchestrates the extraction, fetching/creation, and transformation of data.
    """
    try:
        # 1. Extract unique keys for projects and versions to fetch
        project_keys, version_keys = _extract_project_and_version_keys(
            otel_spans, organization_id, user_id, workspace_id
        )

        # Reuse the exact project objects whose privacy policies were applied.
        # Other callers retain the existing resolution path.
        if projects is None:
            projects = _bulk_get_or_create_projects(project_keys)
        project_versions = _bulk_get_or_create_project_versions(
            version_keys, projects, organization_id
        )

        # 3. Process each span individually with the pre-fetched data
        results = [
            _convert_single_span(span, projects, project_versions, organization_id)
            for span in otel_spans
        ]

        return results

    except ResourceLimitError:
        raise
    except Exception as e:
        import traceback

        logger.error(
            f"Error converting OTel spans in bulk: {str(e)}\n{traceback.format_exc()}"
        )
        raise ValueError(
            f"Error converting OTel spans to Observation spans in bulk: {str(e)}"
        ) from e


def _is_openrouter(attributes, resource_attributes=None, *, metadata_keys=None):
    """Provider aliases are span-local; Broadcast metadata applies resource-wide."""
    provider_keys = (
        "gen_ai.provider.name",
        "llm.system",
        "gen_ai.system",
        "llm.vendor",
        "llm.provider",  # Legacy collector alias, not a display-provider alias.
    )
    for key in provider_keys:
        value = attributes.get(key)
        if isinstance(value, str) and value.casefold() == "openrouter":
            return True
    service_name = (resource_attributes or {}).get("service.name")
    if isinstance(service_name, str) and service_name.casefold() == "openrouter":
        return True
    # Keep the collector's case-sensitive prefix semantics, including
    # openrouter_generation and openrouter_cost_allocation attributes.
    return any(
        isinstance(key, str)
        and key.startswith(("trace.metadata.openrouter", "span.metadata.openrouter"))
        for key in (attributes if metadata_keys is None else metadata_keys)
    )


def _usage_cost_number(raw) -> float | None:
    """Match the collector's typed-number map and firstNumber string fallback."""
    if isinstance(raw, float):
        return raw if math.isfinite(raw) else None
    if type(raw) is int:  # OTLP booleans are a separate type, even when false.
        return float(raw) if -(2**53) <= raw <= 2**53 else None
    if not isinstance(raw, str):
        return None

    # Go trims Unicode whitespace, but not Python's four extra C0 separators.
    text = raw.strip()
    if not text.isascii() or any(char in raw for char in "\x1c\x1d\x1e\x1f"):
        return None
    unsigned = text.lstrip("+-").lower()
    try:
        if unsigned.startswith("0x"):
            return _go_hex_float(text)
        value = float(text)
    except (ValueError, OverflowError):
        return None
    # ParseFloat accepts NaN and infinities, but a non-finite cost bills nothing.
    return value if math.isfinite(value) else None


def _go_hex_float(text: str) -> float | None:
    """Go ParseFloat hex syntax; None if invalid, OverflowError if out of range."""
    # ParseFloat requires a binary exponent; fromhex alone accepts bare hex and
    # rejects Go's legal digit separators.
    digits = r"[0-9a-f](?:_?[0-9a-f])*"
    if not re.fullmatch(
        rf"[+-]?0x(?:_?{digits}(?:\.(?:{digits})?)?|\.{digits})p[+-]?[0-9](?:_?[0-9])*",
        text, re.IGNORECASE,
    ):
        return None
    return float.fromhex(text.replace("_", ""))


def _cost_is_absent(raw) -> bool:
    """Values the collector never reads as a cost: typed numbers outside its
    numeric map (non-finite doubles, integers beyond 2**53) and strings that
    ParseFloat reads as non-finite (NaN, Inf, Infinity, range errors)."""
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return _usage_cost_number(raw) is None
    if isinstance(raw, str):
        text = raw.strip()
        try:
            if text.lstrip("+-").lower().startswith("0x"):
                _go_hex_float(text)
                return False
            return not math.isfinite(float(text))
        except OverflowError:
            return True  # a ParseFloat range error, like "1e500"
        except ValueError:
            return False
    return False


def _conventional_cost(attributes: dict, keys) -> object:
    """Walk aliases like the collector's firstNumber: the first alias that
    parses wins and an absent-equivalent value is skipped. Without a parseable
    alias, a malformed value keeps the legacy coercion (see calculate_cost)."""
    malformed = None
    for key in keys:
        raw = attributes.get(key)
        if raw is None or _cost_is_absent(raw):
            continue
        value = _usage_cost_number(raw)
        if value is not None:
            return value
        if malformed is None:
            malformed = raw
    return malformed


def _finite_float(value) -> float | None:
    # A bool is not an amount: float(True) would read as a $1.00 charge.
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


# The cost a sender charged, in USD (OpenRouter Broadcast). Read only when no
# gen_ai.cost.* / llm.cost.* key holds a usable amount, as in the collector.
_SENDER_COST_TOTAL_KEYS = ("gen_ai.usage.total_cost",)
_SENDER_COST_INPUT_KEYS = ("gen_ai.usage.input_cost",)
_SENDER_COST_OUTPUT_KEYS = ("gen_ai.usage.output_cost",)

# Separately billed cache/reasoning units: a qualified span that reports any
# of them without a billed amount has an unknown price (see
# calculate_cost_with_availability), so adapters must keep them on the span.
DETAILED_USAGE_KEYS = (
    "gen_ai.usage.cache_read_tokens",
    "gen_ai.usage.cache_write_tokens",
    "gen_ai.usage.cache_read.input_tokens",
    "gen_ai.usage.cache_write.input_tokens",
    "gen_ai.usage.output_tokens.reasoning",
    "gen_ai.usage.reasoning.output_tokens",
)


def _alias_values(attributes: dict, key: str):
    """The flat value of key, then its nested-dict value."""
    if key in attributes:
        yield attributes[key]
    current: Any = attributes
    for part in key.split("."):
        if not isinstance(current, dict):
            return
        current = current.get(part)
        if current is None:
            return
    yield current


def _first_finite_cost(attributes: dict, keys) -> float | None:
    """The first finite, nonnegative charge. Within one alias an unusable flat
    value does not hide a usable nested one."""
    for key in keys:
        for value in _alias_values(attributes, key):
            number = _finite_float(value)
            if number is not None and number >= 0:
                return number
    return None


def _reported_cost(
    attributes: dict, total_keys, input_keys, output_keys
) -> float | None:
    """Prefer a usable total, then the finite sum of usable components.
    None when no key of the set holds a usable amount; an explicit 0 is kept.
    """
    total = _first_finite_cost(attributes, total_keys)
    if total is not None:
        return total
    cost_in = _first_finite_cost(attributes, input_keys)
    cost_out = _first_finite_cost(attributes, output_keys)
    if cost_in is None and cost_out is None:
        return None
    summed = (cost_in or 0.0) + (cost_out or 0.0)
    return summed if math.isfinite(summed) else None


def _finite_float(value) -> float | None:
    # A bool is not an amount: float(True) would read as a $1.00 charge.
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


# The cost a sender charged, in USD (OpenRouter Broadcast). Read only when no
# gen_ai.cost.* / llm.cost.* key holds a usable amount, as in the collector.
_SENDER_COST_TOTAL_KEYS = ("gen_ai.usage.total_cost",)
_SENDER_COST_INPUT_KEYS = ("gen_ai.usage.input_cost",)
_SENDER_COST_OUTPUT_KEYS = ("gen_ai.usage.output_cost",)

# Separately billed cache/reasoning units: a qualified span that reports any
# of them without a billed amount has an unknown price (see
# calculate_cost_with_availability), so adapters must keep them on the span.
DETAILED_USAGE_KEYS = (
    "gen_ai.usage.cache_read_tokens",
    "gen_ai.usage.cache_write_tokens",
    "gen_ai.usage.cache_read.input_tokens",
    "gen_ai.usage.cache_write.input_tokens",
    "gen_ai.usage.output_tokens.reasoning",
    "gen_ai.usage.reasoning.output_tokens",
)


def _alias_values(attributes: dict, key: str):
    """The flat value of key, then its nested-dict value."""
    if key in attributes:
        yield attributes[key]
    current: Any = attributes
    for part in key.split("."):
        if not isinstance(current, dict):
            return
        current = current.get(part)
        if current is None:
            return
    yield current


def _first_finite_cost(attributes: dict, keys) -> float | None:
    """The first finite, nonnegative charge. Within one alias an unusable flat
    value does not hide a usable nested one."""
    for key in keys:
        for value in _alias_values(attributes, key):
            number = _finite_float(value)
            if number is not None and number >= 0:
                return number
    return None


def _reported_cost(
    attributes: dict, total_keys, input_keys, output_keys
) -> float | None:
    """Prefer a usable total, then the finite sum of usable components.
    None when no key of the set holds a usable amount; an explicit 0 is kept.
    """
    total = _first_finite_cost(attributes, total_keys)
    if total is not None:
        return total
    cost_in = _first_finite_cost(attributes, input_keys)
    cost_out = _first_finite_cost(attributes, output_keys)
    if cost_in is None and cost_out is None:
        return None
    summed = (cost_in or 0.0) + (cost_out or 0.0)
    return summed if math.isfinite(summed) else None


def calculate_cost(
    attributes: dict,
    prompt_tokens: int | None,
    completion_tokens: int | None,
    model: str | None,
    organization_id: str | None = None,
    *,
    resource_attributes: dict | None = None,
    openrouter_resource: bool = False,
    span_time=None,
    project_type: str = "",
    workspace: Workspace | None = None,
):
    """
    Calculates cost for a span. Checks user-provided cost attributes first
    (gen_ai.cost.total, gen_ai.cost.input, gen_ai.cost.output and their
    OpenInference equivalents), then falls back to token-based calculation.
    """
    return calculate_cost_with_availability(
        attributes,
        prompt_tokens,
        completion_tokens,
        model,
        organization_id,
        project_type=project_type,
        workspace=workspace,
    )[0]


def calculate_cost_with_availability(
    attributes: dict,
    prompt_tokens: int | None,
    completion_tokens: int | None,
    model: str | None,
    organization_id: str | None = None,
    *,
    project_type: str = "",
    workspace: Workspace | None = None,
) -> tuple[float, bool]:
    """calculate_cost, plus whether a price is known: a reported amount (an
    explicit zero included) or a finite token estimate at a configured rate.
    The zero returned when no price is available is not a price. For a
    qualified span fi.cost.kind names the source of the amount returned,
    whatever label the span arrived with.

    ``workspace`` is the span's own project workspace, as stored: only a custom
    rate visible from it applies.
    """
    if attributes.get("fi.usage.contribution") == "none":
        attributes["fi.cost.kind"] = "unknown"
        return 0, False

    # Producer qualification enables cost provenance, not immutable admission.
    track_cost = bool(attributes.get("fi.normalization.profile"))

    # A user-provided gen_ai.cost.* / llm.cost.* amount wins, then a sender's
    # billed gen_ai.usage.*_cost. Malformed, non-finite, negative or boolean
    # values, and component sums that overflow, count as absent.
    for keys in (
        (
            AttributeAliases.COST_TOTAL,
            AttributeAliases.COST_INPUT,
            AttributeAliases.COST_OUTPUT,
        ),
        (
            _SENDER_COST_TOTAL_KEYS,
            _SENDER_COST_INPUT_KEYS,
            _SENDER_COST_OUTPUT_KEYS,
        ),
    ):
        reported = _reported_cost(attributes, *keys)
        if reported is not None:
            if track_cost:
                attributes["fi.cost.kind"] = "provider_reported"
            return reported, True
    # Cache/reasoning units are billed at their own rates: price each
    # exclusive bucket from the catalog entry, like the collector's Pricer.
    details = _detail_usage_details(attributes)
    cache_read, cache_write, reasoning = (count for count, _ in details)
    if cache_read + cache_write + reasoning > 0:
        value, ok = _detailed_cost(
            attributes,
            prompt_tokens,
            completion_tokens,
            cache_read,
            cache_write,
            reasoning,
            model,
            organization_id,
            via_openrouter=openrouter_resource
            or _is_openrouter(attributes, resource_attributes),
            families=tuple(family for _, family in details),
            span_time=span_time,
        )
        if track_cost:
            attributes["fi.cost.kind"] = "estimated" if ok else "unknown"
        return value, ok
    value = calculate_cost_from_tokens(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        model=model,
        organization_id=organization_id,
        via_openrouter=openrouter_resource or _is_openrouter(attributes, resource_attributes),
        span_time=span_time,
        project_type=project_type,
        workspace=workspace,
        unavailable=None,
    )
    # A finite rate can still overflow (a huge rate times many tokens): an
    # estimate that is not a finite amount is no price.
    if value is not None and not math.isfinite(value):
        value = None
    if track_cost:
        attributes["fi.cost.kind"] = "estimated" if value is not None else "unknown"
    return (0, False) if value is None else (value, True)


def _custom_price_pattern_matches(pattern, model):
    """Match only '*', without regex backtracking on untrusted model names."""
    parts = pattern.split("*")
    if len(parts) == 1:
        return pattern == model
    if not model.startswith(parts[0]) or not model.endswith(parts[-1]):
        return False
    position = len(parts[0])
    end = len(model) - len(parts[-1])
    for literal in parts[1:-1]:
        position = model.find(literal, position, end)
        if position < 0:
            return False
        position += len(literal)
    return position <= end


def _select_custom_pricing_model(organization_id, model, *, include_patterns=True):
    """Scoped custom pricing: exact, priority, literal prefix, age, UUID.

    Only '*' is special; unlike fnmatch, '?' and character classes are literals.
    Keep the pre-pattern manager's workspace and soft-delete filtering.
    """
    if not isinstance(model, str):
        return None
    candidates = CustomAIModel.objects.filter(organization_id=organization_id)

    def rank(candidate):
        return (
            -candidate.match_priority,
            -len(candidate.match_pattern.split("*", 1)[0]),
            candidate.created_at,
            str(candidate.id),
        )

    exact = min(candidates.filter(user_model_id=model), key=rank, default=None)
    if exact is not None or not include_patterns:
        return exact
    matches = (
        candidate
        for candidate in candidates.exclude(match_pattern="")
        if candidate.match_pattern
        and _custom_price_pattern_matches(candidate.match_pattern, model)
    )
    return min(matches, key=rank, default=None)


def _catalog_pricing_model(model, via_openrouter=False):
    """Resolve the same catalog keys, in the same order, as the Go Pricer."""
    if via_openrouter:
        router_model = model if model.startswith("openrouter/") else f"openrouter/{model}"
        if router_model in model_cost:
            return router_model
    if model in model_cost:
        return model
    prefix, separator, name = model.partition("/")
    if separator and prefix and name and model_cost.get(name, {}).get("litellm_provider") == prefix:
        return name
    return None


# Detail-count aliases, in the collector's firstNumber order.
_CACHE_READ_TOKEN_KEYS = (
    "gen_ai.usage.cache_read_tokens",
    "gen_ai.usage.cache_read.input_tokens",
    "gen_ai.usage.cache_read_input_tokens",
    "llm.token_count.prompt_details.cache_read",
)
_CACHE_WRITE_TOKEN_KEYS = (
    "gen_ai.usage.cache_write_tokens",
    "gen_ai.usage.cache_write.input_tokens",
    "gen_ai.usage.cache_creation.input_tokens",
    "gen_ai.usage.cache_creation_input_tokens",
    "llm.token_count.prompt_details.cache_write",
)
_REASONING_TOKEN_KEYS = (
    "gen_ai.usage.output_tokens.reasoning",
    "gen_ai.usage.reasoning.output_tokens",
    "gen_ai.usage.reasoning_tokens",
    "llm.token_count.completion_details.reasoning",
)

# Mirrors fi-collector adapter.providerKeys; ProviderIs checks every alias.
_PROVIDER_KEYS = (
    "gen_ai.provider.name",
    "llm.system",
    "gen_ai.system",
    "llm.vendor",
    "llm.provider",
)
# Providers whose prompt count already excludes cached tokens.
_EXCLUSIVE_INPUT_PROVIDERS = frozenset({"anthropic"})
# Providers whose completion count already excludes reasoning tokens.
_EXCLUSIVE_OUTPUT_PROVIDERS = frozenset(
    {"gemini", "google", "vertex_ai", "gcp.gemini", "gcp.vertex_ai", "gcp.gen_ai"}
)
# Hosts whose Claude models report Anthropic-shaped usage (prompt without the
# cache), as in the collector's usage.InputExcludesCache.
_BEDROCK_PROVIDERS = frozenset(
    {"aws.bedrock", "bedrock", "aws_bedrock", "bedrock_converse"}
)
_VERTEX_PROVIDERS = frozenset({"vertex_ai", "gcp.vertex_ai"})

# Detail-name families (collector usage.KeyFamily). The standard OTel GenAI
# and OpenInference names define the detail count as part of the
# prompt/completion count; provider-native and legacy names follow the
# provider rule.
_FAMILY_STANDARD = "standard"
_FAMILY_OPENINFERENCE = "openinference"
_FAMILY_NATIVE = "native"
_STANDARD_DETAIL_KEYS = frozenset(
    {
        "gen_ai.usage.cache_read.input_tokens",
        "gen_ai.usage.cache_creation.input_tokens",
        "gen_ai.usage.reasoning.output_tokens",
    }
)
_PART_OF_TOTAL_FAMILIES = frozenset({_FAMILY_STANDARD, _FAMILY_OPENINFERENCE})

# float64 counts exactly up to 2**53; the collector caps detail counts there.
_MAX_DETAIL_COUNT = 2**53

# Long-context tiers, ascending, as in the collector's Table.Cost.
_CATALOG_TIERS = (
    (100_000, "100k"),
    (128_000, "128k"),
    (200_000, "200k"),
    (256_000, "256k"),
    (272_000, "272k"),
    (512_000, "512k"),
)


def _provider_is_any(attributes, providers) -> bool:
    """Go adapter.ProviderIs over a set of lowercase provider names."""
    for key in _PROVIDER_KEYS:
        value = attributes.get(key)
        if isinstance(value, str) and value and value.lower() in providers:
            return True
    return False


def _key_family(key) -> str | None:
    """Collector usage.KeyFamily: the naming family of a detail-count key."""
    if not key:
        return None
    if key in _STANDARD_DETAIL_KEYS:
        return _FAMILY_STANDARD
    if key.startswith("llm.token_count."):
        return _FAMILY_OPENINFERENCE
    return _FAMILY_NATIVE


def _detail_count(attributes, keys) -> tuple[int, str | None]:
    """(count, family) of the first alias with a finite number (collector
    detailCount); a negative count is 0, a huge float is capped at 2**53.
    An int outside +-2**53 is skipped, as the collector's Split moves it to
    overflow, out of detailCount's reach."""
    for key in keys:
        value = _usage_cost_number(attributes.get(key))
        if value is not None:
            return int(min(max(value, 0.0), float(_MAX_DETAIL_COUNT))), _key_family(key)
    return 0, None


def _detail_usage_details(attributes) -> tuple[tuple[int, str | None], ...]:
    """(count, family) for cache_read, cache_write and reasoning."""
    return (
        _detail_count(attributes, _CACHE_READ_TOKEN_KEYS),
        _detail_count(attributes, _CACHE_WRITE_TOKEN_KEYS),
        _detail_count(attributes, _REASONING_TOKEN_KEYS),
    )


def _detail_usage_counts(attributes) -> tuple[int, int, int]:
    """(cache_read, cache_write, reasoning) token counts."""
    return tuple(count for count, _ in _detail_usage_details(attributes))


def _claude_model(model) -> bool:
    if not isinstance(model, str):
        return False
    lowered = model.lower()
    return "claude" in lowered or "anthropic." in lowered


def _input_excludes_cache(attributes, model) -> bool:
    """Collector usage.InputExcludesCache: Anthropic, and Claude on Bedrock
    or Vertex, report a prompt count without the cache."""
    if _provider_is_any(attributes, _EXCLUSIVE_INPUT_PROVIDERS):
        return True
    return _claude_model(model) and _provider_is_any(
        attributes, _BEDROCK_PROVIDERS | _VERTEX_PROVIDERS
    )


def _output_excludes_reasoning(attributes, model) -> bool:
    """Collector usage.OutputExcludesReasoning: Gemini's completion count
    leaves out thinking; Claude on Vertex counts it, like Anthropic."""
    exclusive = _provider_is_any(attributes, _EXCLUSIVE_OUTPUT_PROVIDERS)
    return exclusive and not _claude_model(model)


def _normalize_detail_buckets(
    attributes,
    prompt_tokens,
    completion_tokens,
    cache_read,
    cache_write,
    reasoning,
    *,
    model=None,
    families=(_FAMILY_NATIVE, _FAMILY_NATIVE, _FAMILY_NATIVE),
) -> dict:
    """Split reported counts into exclusive billing buckets (collector
    NormalizeDetailedUsage). A detail count is part of its side's total when
    its family says so or, for native names, unless the provider's count
    excludes it; those counts are subtracted unless they exceed the total."""
    # Negative counts are 0, as in the collector's NormalizeUsage.
    prompt_tokens, completion_tokens = max(prompt_tokens, 0), max(completion_tokens, 0)
    read_family, write_family, reasoning_family = families
    input_exclusive = _input_excludes_cache(attributes, model)
    output_exclusive = _output_excludes_reasoning(attributes, model)

    def contained(family, exclusive):
        return family in _PART_OF_TOTAL_FAMILIES or not exclusive

    in_prompt = (cache_read if contained(read_family, input_exclusive) else 0) + (
        cache_write if contained(write_family, input_exclusive) else 0
    )
    input_tokens = prompt_tokens
    if in_prompt <= prompt_tokens:
        input_tokens = prompt_tokens - in_prompt
    output_tokens = completion_tokens
    if contained(reasoning_family, output_exclusive) and reasoning <= completion_tokens:
        output_tokens = completion_tokens - reasoning
    return {
        "input": input_tokens,
        "cache_read": cache_read,
        "cache_write": cache_write,
        "output": output_tokens,
        "reasoning": reasoning,
    }


def _catalog_rate(entry, key) -> float:
    value = entry.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return float(value)


def _catalog_tier_rates(entry, prompt_tokens) -> tuple[float, float]:
    """Input/output rates with the collector's strict above-threshold tiers."""
    in_rate = _catalog_rate(entry, "input_cost_per_token")
    out_rate = _catalog_rate(entry, "output_cost_per_token")
    for threshold, suffix in _CATALOG_TIERS:
        if prompt_tokens <= threshold:
            break
        tier_in = _catalog_rate(entry, f"input_cost_per_token_above_{suffix}_tokens")
        tier_out = _catalog_rate(entry, f"output_cost_per_token_above_{suffix}_tokens")
        if tier_in != 0:
            in_rate = tier_in
        if tier_out != 0:
            out_rate = tier_out
    return in_rate, out_rate


def _catalog_detail_rates(entry, prompt_total) -> dict:
    """Per-bucket rates; a zero or absent detail rate uses the base side rate."""
    in_rate, out_rate = _catalog_tier_rates(entry, prompt_total)

    def cache_rate(base_key):
        rate = _catalog_rate(entry, base_key)
        if prompt_total > 200_000:
            above = _catalog_rate(entry, f"{base_key}_above_200k_tokens")
            if above != 0:
                rate = above
        return rate if rate != 0 else in_rate

    reasoning_rate = _catalog_rate(entry, "output_cost_per_reasoning_token")
    return {
        "input": in_rate,
        "cache_read": cache_rate("cache_read_input_token_cost"),
        "cache_write": cache_rate("cache_creation_input_token_cost"),
        "output": out_rate,
        "reasoning": reasoning_rate if reasoning_rate != 0 else out_rate,
    }


def _custom_detail_rates(price) -> dict:
    """Per-bucket USD/1M rates of a custom price; a NULL cache rate uses the
    input rate and a NULL reasoning rate the output rate (0 stays 0)."""
    in_rate = float(price.input_token_cost or 0)
    out_rate = float(price.output_token_cost or 0)

    def detail(value, base):
        return base if value is None else float(value)

    return {
        "input": in_rate,
        "cache_read": detail(price.cache_read_token_cost, in_rate),
        "cache_write": detail(price.cache_write_token_cost, in_rate),
        "output": out_rate,
        "reasoning": detail(price.reasoning_token_cost, out_rate),
    }


def _detailed_cost(
    attributes,
    prompt_tokens,
    completion_tokens,
    cache_read,
    cache_write,
    reasoning,
    model,
    organization_id,
    *,
    via_openrouter=False,
    families=(_FAMILY_NATIVE, _FAMILY_NATIVE, _FAMILY_NATIVE),
    span_time=None,
) -> tuple[float, bool]:
    """Price exclusive buckets; returns (cost, priced)."""
    if not isinstance(model, str) or not model:
        return 0, False
    prompt_tokens = int(prompt_tokens) if prompt_tokens is not None else 0
    completion_tokens = int(completion_tokens) if completion_tokens is not None else 0
    buckets = _normalize_detail_buckets(
        attributes,
        prompt_tokens,
        completion_tokens,
        cache_read,
        cache_write,
        reasoning,
        model=model,
        families=families,
    )
    prompt_total = buckets["input"] + buckets["cache_read"] + buckets["cache_write"]
    completion_total = buckets["output"] + buckets["reasoning"]

    catalog_model = _catalog_pricing_model(model, via_openrouter)
    if organization_id is not None:
        custom_model = _select_custom_pricing_model(
            organization_id, model, include_patterns=catalog_model is None,
        )
        if custom_model is not None:
            price_at = getattr(custom_model, "price_at", None)
            if price_at is None:
                # A rule without price history: two-count math on its columns.
                value = (
                    prompt_total * (float(custom_model.input_token_cost or 0) / 1_000_000)
                    + completion_total * (float(custom_model.output_token_cost or 0) / 1_000_000)
                )
                return value, bool(value)
            # The price effective at the span's start; only the total is
            # returned (no per-bucket cost attributes on the custom path).
            rates = _custom_detail_rates(price_at(span_time))
            costs = {name: buckets[name] * (rates[name] / 1_000_000) for name in buckets}
            value = (
                (((costs["input"] + costs["cache_read"]) + costs["cache_write"]) + costs["output"])
                + costs["reasoning"]
            )
            return value, bool(value)
    if catalog_model is None:
        return 0, False

    rates = _catalog_detail_rates(model_cost[catalog_model], prompt_total)
    costs = {name: buckets[name] * rates[name] for name in buckets}
    total = (
        (((costs["input"] + costs["cache_read"]) + costs["cache_write"]) + costs["output"])
        + costs["reasoning"]
    )
    for name, key in (
        ("cache_read", SpanAttributes.COST_CACHE_READ),
        ("cache_write", SpanAttributes.COST_CACHE_WRITE),
        ("reasoning", SpanAttributes.COST_REASONING),
    ):
        # A sender's own bucket cost is kept: set only if absent.
        if buckets[name] > 0 and key not in attributes:
            attributes[key] = costs[name]
    return total, True


def otel_span_start(otel_span):
    """The span's start as an aware datetime, in nanoseconds on the wire.

    A span without a start time is priced now (the collector does the same),
    not at the epoch, which would pick the earliest custom price."""
    nanos = otel_span.get("start_time")
    if not nanos:
        return timezone.now()
    return timezone.make_aware(datetime.fromtimestamp(nanos / 1e9))


def _in_organization(workspace, organization_id) -> bool:
    try:
        expected = uuid.UUID(str(organization_id))
        return uuid.UUID(str(workspace.organization_id)) == expected
    except (TypeError, ValueError, AttributeError):
        return False


def _custom_model_pricing(organization_id, workspace, model) -> dict | None:
    """The organization's rate for ``model`` as visible from ``workspace``.

    The query and both hit and miss cache entries use the workspace's
    visibility scope, so one workspace's rate or miss never prices another
    workspace's span. Without a workspace in the organization nothing is read.
    A cache failure is a miss and never stops pricing.
    """
    if organization_id is None or workspace is None:
        return None
    if not _in_organization(workspace, organization_id):
        return None
    cache_key = f"custom_model_pricing:v2:{organization_id}:{workspace.pk}:{model}"
    custom_pricing: dict | None
    try:
        custom_pricing = cache.get(cache_key)
    except Exception as e:  # noqa: BLE001 - a cache outage never stops pricing
        logger.warning("custom_model_pricing_cache_read_failed", error=str(e))
        custom_pricing = None
    if custom_pricing is None:
        try:
            # Read only the two rates: building the model would decrypt its
            # saved credentials, which pricing never needs.
            rates = (
                CustomAIModel.no_workspace_objects.filter(
                    workspace_scope_q(CustomAIModel, workspace),
                    organization_id=organization_id,
                    user_model_id=model,
                )
                .values("input_token_cost", "output_token_cost")
                .get()
            )
            custom_pricing = {
                "input_cost": float(rates["input_token_cost"] or 0),
                "output_cost": float(rates["output_token_cost"] or 0),
            }
        except CustomAIModel.DoesNotExist:
            custom_pricing = {"not_found": True}
        try:
            cache.set(cache_key, custom_pricing, 86400)  # 24 hours
        except Exception as e:  # noqa: BLE001 - a cache outage never stops pricing
            logger.warning("custom_model_pricing_cache_write_failed", error=str(e))
    if custom_pricing.get("not_found"):
        return None
    return custom_pricing


def _catalogue_key(model: str) -> str | None:
    """The exact catalogue key, else the name with its Claude version dashed."""
    if model_cost.get(model):
        return model
    price_key = claude_price_key(model)
    if price_key != model and model_cost.get(price_key):
        return price_key
    return None


def _provider_prefixed_key(model: str) -> str | None:
    """The bare Claude key of a "provider/model" name, if it is that provider's."""
    if "claude-" not in model:
        return None
    provider, _, bare = claude_price_key(model).partition("/")
    entry = model_cost.get(bare) if provider and bare else None
    if isinstance(entry, dict) and entry.get("litellm_provider") == provider:
        return bare
    return None


def calculate_cost_from_tokens(
    prompt_tokens: int | None,
    completion_tokens: int | None,
    model: str | None,
    organization_id: str | None = None,
    *,
    via_openrouter: bool = False,
    span_time=None,
    project_type: str = "",
    workspace: Workspace | None = None,
    unavailable: float | None = 0.0,
):
    """Price scoped exact custom names, then catalog/route aliases, then patterns.

    A custom model is priced at its price effective at ``span_time`` (default
    now). ``workspace`` is the span's project workspace: only a custom rate
    visible from it applies. Returns ``unavailable`` when usage or pricing is
    missing.
    """
    prompt_tokens = int(prompt_tokens) if prompt_tokens is not None else 0
    completion_tokens = int(completion_tokens) if completion_tokens is not None else 0
    if not isinstance(model, str) or not model or (prompt_tokens <= 0 and completion_tokens <= 0):
        return unavailable

    catalog_model = (
        _catalog_pricing_model(model, via_openrouter)
        or _catalogue_key(model)
        or _provider_prefixed_key(model)
    )
    # Workers (and admin writes) need not share a cache. Read committed rules
    # through the scoped manager; a catalog hit needs only the exact lookup.
    if organization_id is not None:
        custom_model = _select_custom_pricing_model(
            organization_id, model, include_patterns=catalog_model is None,
        )
        if custom_model is not None:
            price_at = getattr(custom_model, "price_at", None)
            price = price_at(span_time) if price_at is not None else custom_model
            return (
                prompt_tokens * (float(price.input_token_cost or 0) / 1_000_000)
                + completion_tokens * (float(price.output_token_cost or 0) / 1_000_000)
            )
    if catalog_model is not None:
        input_cost, output_cost = cost_per_token(
            model=catalog_model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
        return input_cost + output_cost
    return unavailable
