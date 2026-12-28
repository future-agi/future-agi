import json
import math
import re
import uuid
from datetime import UTC, datetime, timedelta
from enum import Enum
from fnmatch import fnmatchcase
from typing import Any

import structlog
from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, InterfaceError, OperationalError, transaction
from django.db.models import Q
from django.utils import timezone
from litellm import cost_per_token, model_cost

from accounts.models import Organization
from accounts.models.workspace import Workspace
from agentic_eval.core_evals.fi_evals import *  # noqa: F403
from agentic_eval.core_evals.run_prompt.model_pricing import scheduled_rates
from model_hub.models.ai_model import AIModel
from model_hub.models.choices import OwnerChoices, StatusType
from model_hub.models.custom_models import (  # noqa: E402 - imports below the logger
    CustomAIModel,
    CustomAIModelPrice,
    custom_model_pattern_generation_key,
    custom_model_pricing_cache_key,
    effective_index,
    model_name_hash,
)
from model_hub.models.evals_metric import EvalTemplate
from model_hub.utils.eval_mapping import require_mapping_paths
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices
from tfc.utils.base_model import workspace_scope_q
from tfc.utils.model_price_key import claude_price_key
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
from tracer.utils.attribute_text import text_attribute
from tracer.utils.content_attributes import content_attribute
from tracer.utils.helper import (
    get_default_project_version_config,
    get_default_trace_config,
)
from tracer.utils.nonfinite_floats import (
    DROPPED_TOKEN_COUNT_KEY,
    sanitize_nonfinite_floats,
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
from tracer.utils.skill_attributes import (
    LANGFUSE_SKILLS,
    NATIVE_AVAILABILITY,
    READ_NAME,
    drop_skill_read_markers,
)
from tracer.utils.skill_files_read import (
    events_as_sent,
    file_attributes_as_sent,
    nonspan_attributes,
    sanitize_skill_files_read,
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
    def parse_span_attributes(cls, attributes: dict) -> dict:
        """Decode legacy JSON fields without interpreting opaque identifiers."""
        parsed = {}
        for key, value in attributes.items():
            if key == READ_NAME:
                parsed[key] = value
            elif key == LANGFUSE_SKILLS and isinstance(value, dict):
                parsed[key] = {
                    k: v if k == NATIVE_AVAILABILITY else cls.parse_nested_json(v)
                    for k, v in value.items()
                }
            else:
                parsed[key] = cls.parse_nested_json(value)
        return parsed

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


class NumberFieldError(ValueError):
    """A field that must hold a number holds something else.

    The message names the field and never the value, so it can be logged and
    sent back as it is.
    """

    def __init__(self, field: str):
        super().__init__(f"{field} must be a number")
        self.field = field


def _as_number(field: str, value: Any, convert: type) -> Any:
    """*value* converted by *convert* (``int`` or ``float``). Raises
    ``NumberFieldError`` naming *field*, without the error that quotes the value."""
    try:
        return convert(value)
    except (TypeError, ValueError, OverflowError):
        raise NumberFieldError(field) from None


# PostgreSQL 32-bit integer column limit for token counts (2**31 - 1).
_MAX_TOKEN_COUNT = 2_147_483_647


def _as_count(field: str, value: Any) -> int | None:
    """A token count as a non-negative 32-bit ``int``, or None when absent or
    unusable (bool, non-finite float, negative, or above the 32-bit column
    limit). Raises ``NumberFieldError`` naming *field* when it is not a number,
    before it can reach the row, whose error would quote it."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float) and (
        not math.isfinite(value) or value < 0 or value > _MAX_TOKEN_COUNT
    ):
        return None
    count: int = _as_number(field, value, int)
    if count < 0 or count > _MAX_TOKEN_COUNT:
        return None
    return count


def total_or_sum(
    total: int | None,
    prompt: int | None,
    completion: int | None,
) -> int | None:
    """Return the reported total, else prompt + completion when both are known."""
    if total is not None or prompt is None or completion is None:
        return total
    return _as_count("total_tokens", prompt + completion)


def fill_total_tokens(row: dict[str, Any], stored: Any = None) -> None:
    """Set ``row["total_tokens"]`` using ``total_or_sum``.

    A count omitted from *row* is read from *stored* (for partial updates). A
    stored total is kept only when *row* changes neither prompt nor completion
    tokens.
    """

    def count(field: str) -> int | None:
        value = row[field] if field in row else getattr(stored, field, None)
        return _as_count(field, value)

    counts_changed = "prompt_tokens" in row or "completion_tokens" in row
    total = (
        None if "total_tokens" not in row and counts_changed else count("total_tokens")
    )
    row["total_tokens"] = total_or_sum(
        total, count("prompt_tokens"), count("completion_tokens")
    )


# A span's events must be a list, or absent; the message names the field only.
EVENTS_NOT_A_LIST = "events must be a list"


def _span_priced_at(otel_span: dict) -> datetime | None:
    """The instant a span's tokens are priced at: its start, else its end.

    None (price at the clock) when it carries neither. A zero time is absent,
    never 1970.
    """
    for key in ("start_time", "end_time"):
        nanos = otel_span.get(key)
        if isinstance(nanos, bool) or not isinstance(nanos, int | float):
            continue
        if not math.isfinite(nanos) or nanos <= 0:
            continue
        try:
            # In whole nanoseconds: a float of them rounds the last ~119 ns
            # of a year into the next.
            seconds, rest = divmod(int(nanos), 1_000_000_000)
            return datetime.fromtimestamp(seconds, tz=UTC) + timedelta(
                microseconds=rest // 1000
            )
        except (OverflowError, OSError, ValueError):
            continue
    return None


def _check_events(otel_span: dict) -> None:
    """Raise ``ValueError`` with fixed text unless the span's events are a list
    or absent. Conversion reads and stores them only as a list."""
    events = otel_span.get("events")
    if events is not None and not isinstance(events, list):
        raise ValueError(EVENTS_NOT_A_LIST)


DECODER = AttributeDecoder()

# The attribute ``store_details`` stores a span's links under, and the keys of
# each link that name the linked trace and span.
_LINKS_ATTRIBUTE = "fi.otel.links"
_LINK_ID_KEYS = ("trace_id", "span_id")


def _parse_attributes(attributes: dict[str, Any]) -> Any:
    """*attributes* with JSON text parsed (``parse_span_attributes``), except the
    ids of the links ``store_details`` stored, which are kept as sent: a link names
    its trace and span by their ids as text, and an id of decimal digits only
    would parse as a number."""
    parsed = AttributeDecoder.parse_span_attributes(attributes)
    links = attributes.get(_LINKS_ATTRIBUTE)
    parsed_links = parsed.get(_LINKS_ATTRIBUTE) if isinstance(parsed, dict) else None
    if not isinstance(links, list) or not isinstance(parsed_links, list):
        return parsed
    for link, parsed_link in zip(links, parsed_links, strict=True):
        if isinstance(link, dict) and isinstance(parsed_link, dict):
            for key in _LINK_ID_KEYS:
                if key in link:
                    parsed_link[key] = link[key]
    return parsed


def convert_otel_span_to_observation_span(
    otel_span,
    organization_id=None,
    user_id=None,
    workspace_id=None,
    *,
    attachment_binding=None,
    pricing_model: str | None = None,
):
    """
    Convert an OTel span dictionary to an ObservationSpan object with mapped fields.

    Supports multiple semantic conventions (FI, OTEL GenAI, OpenLLMetry, OpenInference)
    through attribute aliasing. Implements dual storage - storing both normalized
    column values and raw attributes for future-proofing.
    """
    try:
        # Before anything reads the events, for every project.
        _check_events(otel_span)
        normalize_span(otel_span)
        # This path runs no adapter, so any skill-read marker was sent with it.
        drop_skill_read_markers(otel_span["attributes"])
        if requires_immutable_admission(otel_span["attributes"]):
            raise ValueError(CONTRACT["admission_error"])
        store_details(otel_span)
        attributes = process_attributes(
            otel_span.get("attributes", {}), org_id=organization_id
        )
        # Keep only bounded ordinals and counts from the file-read namespace.
        attributes = sanitize_skill_files_read(attributes)

        # Detect semantic convention source
        semconv_source = detect_semconv(attributes)

        # Use AttributeRegistry for span kind (supports multiple conventions)
        # Try gen_ai.span.kind / openinference.span.kind first
        raw_span_kind = text_attribute(get_attribute(attributes, "span_kind", ""))
        if not raw_span_kind:
            # Fallback: derive span kind from operation name
            raw_span_kind = text_attribute(
                get_attribute(attributes, "operation_name", "")
            )
        span_kind = AttributeRegistry.normalize_span_kind(raw_span_kind).upper()

        # Extract operation_name (what the span DOES, separate from span kind)
        operation_name = get_attribute(attributes, "operation_name")

        # Initialize decoder
        decoder = AttributeDecoder()
        # Get common data
        eval_tags = otel_span.get("eval_tags")
        project = get_or_create_project(
            otel_span.get("project_name"),
            organization_id,
            otel_span.get("project_type"),
            user_id,
            workspace_id,
        )
        if project is None:
            raise ValueError("Project not found for span")
        # Placeholder seam: no production caller passes attachment_binding yet
        # (see tracer/services/attachments/binding.py IngestionBinding).
        if attachment_binding is not None:
            attachment_binding.stage(
                otel_span, project, organization_id, timezone.now()
            )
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
        raw_prompt_tokens = get_attribute(attributes, "input_tokens")
        raw_completion_tokens = get_attribute(attributes, "output_tokens")
        prompt_tokens = _as_count("prompt_tokens", raw_prompt_tokens)
        completion_tokens = _as_count("completion_tokens", raw_completion_tokens)
        total_tokens = total_or_sum(
            _as_count("total_tokens", get_attribute(attributes, "total_tokens")),
            prompt_tokens,
            completion_tokens,
        )
        dropped_token_count = (
            bool(otel_span.get("_dropped_token_count"))
            or bool(attributes.pop(DROPPED_TOKEN_COUNT_KEY, False))
            or (raw_prompt_tokens is not None and prompt_tokens is None)
            or (raw_completion_tokens is not None and completion_tokens is None)
        )

        # Use AttributeRegistry for model name (supports multiple conventions)
        model = get_attribute(attributes, "model_name")
        cost_model = model if pricing_model is None else pricing_model
        priced_at = _span_priced_at(otel_span)
        cost = calculate_cost(
            attributes=attributes,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            model=cost_model,
            organization_id=organization_id,
            project_type=project.trace_type,
            workspace=getattr(project, "workspace", None),
            dropped_counts=dropped_token_count,
            at=priced_at,
            observation_type=get_observation_type(span_kind),
            total_tokens=total_tokens,
        )
        cost = _resolve_converted_span_cost(
            cost,
            attributes,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            model=cost_model,
            organization_id=organization_id,
            project_type=project.trace_type,
            workspace=getattr(project, "workspace", None),
            dropped_counts=dropped_token_count,
            at=priced_at,
        )

        # Use AttributeRegistry for provider (supports multiple conventions)
        provider = attributes.get(SpanAttributes.PROVIDER_NAME) or get_attribute(
            attributes, "provider"
        )

        # Extract resource attributes if present (for OTLP format)
        resource_attributes = nonspan_attributes(
            otel_span.get("resource", {}).get("attributes")
        )

        # Parse attributes once for both fields (backward compatibility)
        parsed_attributes = _parse_span_attributes(attributes)
        # JSON decoding can change a value's type, and turns a text
        # eval_attributes into an object; check the stored form again,
        # eval_attributes included.
        parsed_attributes = file_attributes_as_sent(parsed_attributes)

        observation_span = {
            "id": span_id,
            "name": otel_span.get("name", ""),
            "observation_type": resolve_observation_type(
                span_kind, otel_span, attributes
            ),
            "operation_name": operation_name,
            "start_time": timezone.make_aware(
                datetime.fromtimestamp(otel_span.get("start_time", 0) / 1e9)
            ),
            "end_time": timezone.make_aware(
                datetime.fromtimestamp(otel_span.get("end_time", 0) / 1e9)
            ),
            "input": input_val,
            "output": output_val,
            "model": model,
            "model_parameters": decoder.parse_json_string(
                attributes.get(SpanAttributes.REQUEST_PARAMETERS)
            ),
            "latency_ms": latency,
            "org_id": organization_id,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "response_time": (
                _as_number("latency", latency, float) if latency else None
            ),
            "tags": decoder.parse_json_string(
                attributes.get(SpanAttributes.TAG_TAGS, [])
            ),
            "metadata": decoder.parse_json_string(metadata) if metadata else None,
            # Events are stored as they reach the writer, less any file
            # evidence in their attributes.
            "span_events": events_as_sent(
                decoder.parse_json_string(otel_span.get("events", []))
            ),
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

    except (ResourceLimitError, NumberFieldError, OperationalError, InterfaceError):
        # A NumberFieldError names only its field; wrapped, it would be answered
        # with the generic text below. Database outages propagate for a 503.
        raise
    except Exception as e:
        if pricing_model is not None:
            # A pricing backend's error can quote the original model name.
            raise ValueError("The span could not be converted.") from None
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


def upload_content_to_s3(content: Any, content_type: str, org_id=None) -> str:
    if content_type not in ["audio", "image", "video"]:
        raise ValueError(
            f"Invalid content_type: {content_type}. Must be 'audio', 'image' or 'video'"
        )

    if content_type == "image":
        return upload_image_to_s3(content, org_id=org_id)
    elif content_type == "audio":
        return upload_audio_to_s3(content, org_id=org_id)
    elif content_type == "video":
        return upload_video_to_s3(content, thumbnail=True, org_id=org_id)


def _parse_span_attributes(attributes):
    """``_parse_attributes`` (link ids kept as sent), also keeping normalized
    attachment references as sent, so they stay in ClickHouse's string map."""
    from tracer.services.attachments.references import REFS

    parsed = _parse_attributes(attributes)
    if isinstance(parsed, dict) and REFS in attributes:
        parsed[REFS] = attributes[REFS]
    return parsed


def process_attributes(attributes: dict[str, Any], org_id=None) -> dict[str, Any]:
    pattern = re.compile(
        rf"^(?:{SpanAttributes.OUTPUT_MESSAGES}|{SpanAttributes.INPUT_MESSAGES}).*\.({MessageContentAttributes.MESSAGE_CONTENT_IMAGE}|{MessageContentAttributes.MESSAGE_CONTENT_AUDIO}|{MessageContentAttributes.MESSAGE_CONTENT_VIDEO})$"
    )

    from tracer.services.attachments.references import (
        is_attachment_media,
        normalize_attributes,
    )

    updated_attributes: dict[str, Any] = normalize_attributes(attributes)

    for key in list(updated_attributes):
        match = pattern.match(key)
        if match:
            content = updated_attributes[key]
            if is_attachment_media(content):
                # New occurrences resolve only through the authenticated gateway.
                # Even malformed scheme values must never reach legacy storage.
                continue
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
            "Trace creation not allowed due to plan limits or insufficient credits."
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
            workspace = Workspace.objects.get(id=workspace_id)

        if not workspace:
            workspace = Workspace.objects.get(
                organization=organization, is_default=True, is_active=True
            )

        # Check if project already exists (no locks)
        try:
            project = Project.no_workspace_objects.get(
                name=project_name,
                trace_type=project_type,
                organization=organization,
                workspace=workspace,
            )
            if workspace is not None:
                project.workspace = workspace
            return project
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
                if project_type == "experiment":
                    from tracer.services import project_deletion

                    project_ids = [str(project.id)]
                    org_id = str(organization.id)
                    ws_id = str(workspace.id) if workspace else None
                    transaction.on_commit(
                        lambda: project_deletion.publish_project_invalidation(
                            project_ids,
                            organization_id=org_id,
                            workspace_id=ws_id,
                        )
                    )
                return project
        except IntegrityError:
            # Another worker created it first — just fetch it
            project = Project.no_workspace_objects.get(
                name=project_name,
                trace_type=project_type,
                organization=organization,
                workspace=workspace,
            )
            if workspace is not None:
                project.workspace = workspace
            return project

    except (OperationalError, InterfaceError):
        raise
    except Exception as e:
        raise Exception(f"Failed to create or get project: {str(e)}") from e


def _get_eval_template(eval_template_name, project):
    if not isinstance(eval_template_name, str) or not eval_template_name:
        raise ValueError(f"EvalTemplate '{eval_template_name}' not found")

    organization_id = getattr(project, "organization_id", None)
    if organization_id is None:
        raise ValueError(f"EvalTemplate '{eval_template_name}' not found")

    try:
        workspace = getattr(project, "workspace", None)
    except Workspace.DoesNotExist:
        raise ValueError(f"EvalTemplate '{eval_template_name}' not found") from None

    if workspace is not None:
        if (
            not _in_organization(workspace, organization_id)
            or not getattr(workspace, "is_active", True)
            or getattr(workspace, "deleted", False)
        ):
            raise ValueError(f"EvalTemplate '{eval_template_name}' not found")
        workspace_q = workspace_scope_q(EvalTemplate, workspace)
        in_workspace = Q(organization_id=organization_id) & workspace_q
    else:
        in_workspace = Q(organization_id=organization_id, workspace__isnull=True)

    builtin = Q(
        owner=OwnerChoices.SYSTEM.value,
        organization__isnull=True,
        workspace__isnull=True,
    )
    templates = EvalTemplate.no_workspace_objects.filter(in_workspace | builtin)

    try:
        return templates.get(name=eval_template_name)
    except EvalTemplate.DoesNotExist:
        raise ValueError(f"EvalTemplate '{eval_template_name}' not found") from None
    except EvalTemplate.MultipleObjectsReturned:
        raise ValueError(
            f"More than one EvalTemplate matches name '{eval_template_name}'"
        ) from None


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

    eval_tags = sanitize_nonfinite_floats(eval_tags)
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
                metadata=sanitize_nonfinite_floats(metadata or {}),
                config=get_default_trace_config(),
            )
            return project_version

    except (Project.DoesNotExist, OperationalError, InterfaceError):
        raise
    except Exception as e:
        raise Exception(f"Failed to create project version: {str(e)}")  # noqa: B904


def get_observation_type(span_kind: str) -> str:
    return (
        span_kind.lower()
        if span_kind.lower() in [t[0] for t in ObservationSpan.OBSERVATION_SPAN_TYPES]
        else "unknown"
    )


# A LiveKit call's root span: ``job_entrypoint`` when tracing is set up before
# the job starts, ``agent_session`` when it is set up inside the entrypoint
# (the LiveKit README Quick Start), so there is no job_entrypoint span.
LIVEKIT_JOB_ROOTS = frozenset(("job_entrypoint", "agent_session"))
LIVEKIT_JOB_ID = "lk.job_id"


def resolve_observation_type(span_kind: str, otel_span, attributes) -> str:
    """``get_observation_type`` plus the LiveKit job root, attachments only.

    The LiveKit SDK marks no conversation root. With attachments enabled, an
    untyped, parentless ``job_entrypoint`` or ``agent_session`` span carrying
    ``lk.job_id`` is the call's conversation root, so a LiveKit call with a
    recording is listed in Voice. An ``agent_session`` under a
    ``job_entrypoint`` has a parent and is unchanged. Disabled, this is
    ``get_observation_type`` unchanged. Mirrors the collector's
    ``liveKitJobRoot``.
    """
    observation_type = get_observation_type(span_kind)
    if (
        observation_type == "unknown"
        and getattr(settings, "FI_ATTACHMENTS_ENABLED", False)
        and not otel_span.get("parent_id")
        and otel_span.get("name") in LIVEKIT_JOB_ROOTS
        and attributes.get(LIVEKIT_JOB_ID) not in (None, "")
    ):
        return "conversation"
    return observation_type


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


def _convert_single_span(
    otel_span,
    projects,
    project_versions,
    organization_id,
    *,
    attachment_binding=None,
    pricing_model=None,
):
    """
    Converts a single OTel span dictionary into the target ObservationSpan format.

    Supports multiple semantic conventions through attribute aliasing and
    implements dual storage for future-proofing.
    """
    # Before anything reads the events, for every project.
    _check_events(otel_span)
    normalize_span(otel_span)
    if requires_immutable_admission(otel_span["attributes"]):
        raise ValueError(CONTRACT["admission_error"])
    store_details(otel_span)
    attributes = process_attributes(
        otel_span.get("attributes", {}), org_id=organization_id
    )
    # Keep only bounded ordinals and counts from the file-read namespace.
    attributes = sanitize_skill_files_read(attributes)

    # Detect semantic convention source
    semconv_source = detect_semconv(attributes)

    # Use AttributeRegistry for span kind (supports multiple conventions)
    # Try gen_ai.span.kind / openinference.span.kind first
    raw_span_kind = text_attribute(get_attribute(attributes, "span_kind", ""))
    if not raw_span_kind:
        # Fallback: derive span kind from operation name
        raw_span_kind = text_attribute(get_attribute(attributes, "operation_name", ""))
    span_kind = AttributeRegistry.normalize_span_kind(raw_span_kind).upper()

    # Extract operation_name (what the span DOES, separate from span kind)
    operation_name = get_attribute(attributes, "operation_name")

    # Link Project and Version
    project_name = otel_span.get("project_name")
    project_type = otel_span.get("project_type")
    project = projects.get((project_name, organization_id, project_type))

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

    # Placeholder seam: no production caller passes attachment_binding yet.
    if attachment_binding is not None:
        attachment_binding.stage(otel_span, project, organization_id, timezone.now())

    # Process Input/Output
    input_val = content_attribute(attributes, "input", DECODER.parse_nested_json)
    output_val = content_attribute(attributes, "output", DECODER.parse_nested_json)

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
    raw_prompt_tokens = get_attribute(attributes, "input_tokens")
    raw_completion_tokens = get_attribute(attributes, "output_tokens")
    prompt_tokens = _as_count("prompt_tokens", raw_prompt_tokens)
    completion_tokens = _as_count("completion_tokens", raw_completion_tokens)
    total_tokens = total_or_sum(
        _as_count("total_tokens", get_attribute(attributes, "total_tokens")),
        prompt_tokens,
        completion_tokens,
    )
    dropped_token_count = (
        bool(otel_span.get("_dropped_token_count"))
        or bool(attributes.pop(DROPPED_TOKEN_COUNT_KEY, False))
        or (raw_prompt_tokens is not None and prompt_tokens is None)
        or (raw_completion_tokens is not None and completion_tokens is None)
    )

    # Use AttributeRegistry for model name (supports multiple conventions)
    model = get_attribute(attributes, "model_name")
    if pricing_model is None:
        pricing_model = model
    priced_at = _span_priced_at(otel_span)
    cost = calculate_cost(
        attributes=attributes,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        model=pricing_model,
        organization_id=organization_id,
        project_type=project.trace_type,
        workspace=getattr(project, "workspace", None),
        dropped_counts=dropped_token_count,
        at=priced_at,
        observation_type=get_observation_type(span_kind),
        total_tokens=total_tokens,
    )
    cost = _resolve_converted_span_cost(
        cost,
        attributes,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        model=pricing_model,
        organization_id=organization_id,
        project_type=project.trace_type,
        workspace=getattr(project, "workspace", None),
        dropped_counts=dropped_token_count,
        at=priced_at,
    )

    # Use AttributeRegistry for provider (supports multiple conventions)
    provider = attributes.get(SpanAttributes.PROVIDER_NAME) or get_attribute(
        attributes, "provider"
    )

    # Extract resource attributes if present (for OTLP format)
    resource_attributes = nonspan_attributes(
        otel_span.get("resource", {}).get("attributes")
    )

    # Parse attributes once for both fields (backward compatibility)
    parsed_attributes = _parse_span_attributes(attributes)
    # JSON decoding can change a value's type, and turns a text eval_attributes
    # into an object; check the stored form again, eval_attributes included.
    parsed_attributes = file_attributes_as_sent(parsed_attributes)

    observation_span_dict = {
        "id": otel_span.get("span_id"),
        "name": otel_span.get("name", ""),
        "observation_type": resolve_observation_type(span_kind, otel_span, attributes),
        "operation_name": operation_name,
        "start_time": timezone.make_aware(
            datetime.fromtimestamp(otel_span.get("start_time", 0) / 1e9)
        ),
        "end_time": timezone.make_aware(
            datetime.fromtimestamp(otel_span.get("end_time", 0) / 1e9)
        ),
        "input": input_val,
        "output": output_val,
        "model": model,
        "model_parameters": DECODER.parse_json_string(
            attributes.get(SpanAttributes.REQUEST_PARAMETERS)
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
        # Events are stored as they reach the writer, less any file evidence
        # in their attributes.
        "span_events": events_as_sent(
            DECODER.parse_json_string(otel_span.get("events", []))
        ),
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
    otel_spans,
    organization_id=None,
    user_id=None,
    workspace_id=None,
    *,
    attachment_binding=None,
    pricing_models: dict[int, str] | None = None,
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

        # 2. Bulk fetch or create all necessary related objects
        projects = _bulk_get_or_create_projects(project_keys)
        project_versions = _bulk_get_or_create_project_versions(
            version_keys, projects, organization_id
        )

        # 3. Process each span individually with the pre-fetched data
        pricing_models = pricing_models or {}
        results = [
            _convert_single_span(
                span,
                projects,
                project_versions,
                organization_id,
                attachment_binding=attachment_binding,
                pricing_model=pricing_models.get(index),
            )
            for index, span in enumerate(otel_spans)
        ]

        return results

    except ResourceLimitError:
        raise
    except Exception as e:
        if pricing_models:
            # A pricing error can include the original model name.
            logger.error("span_conversion_failed", error_type=type(e).__name__)
            raise ValueError("The span batch could not be converted.") from None
        import traceback

        logger.error(
            f"Error converting OTel spans in bulk: {str(e)}\n{traceback.format_exc()}"
        )
        raise ValueError(
            f"Error converting OTel spans to Observation spans in bulk: {str(e)}"
        ) from e


# Go strconv.ParseFloat(strings.TrimSpace(s), 64) grammar for finite decimal
# and hexadecimal float strings (matching fi-collector/pkg/adapter/adapter.go).
_GO_DECIMAL_FLOAT_RE = re.compile(
    r"^[+-]?(?:"
    r"[0-9](?:_?[0-9])*(?:\.(?:[0-9](?:_?[0-9])*)?)?"
    r"|\.[0-9](?:_?[0-9])*"
    r")(?:[eE][+-]?[0-9](?:_?[0-9])*)?$"
)
_GO_HEX_FLOAT_RE = re.compile(
    r"^[+-]?0[xX](?:"
    r"_?[0-9a-fA-F](?:_?[0-9a-fA-F])*(?:\.(?:[0-9a-fA-F](?:_?[0-9a-fA-F])*)?)?"
    r"|\.[0-9a-fA-F](?:_?[0-9a-fA-F])*"
    r")[pP][+-]?[0-9](?:_?[0-9])*$"
)


def _parse_go_float_text(text: str) -> float | None:
    """Parse a float string matching Go's ``strconv.ParseFloat(strings.TrimSpace(s), 64)``."""
    stripped = text.strip()
    if not stripped:
        return None
    if _GO_DECIMAL_FLOAT_RE.match(stripped):
        try:
            number = float(stripped.replace("_", ""))
        except (ValueError, OverflowError):
            return None
        return number if math.isfinite(number) else None
    if _GO_HEX_FLOAT_RE.match(stripped):
        try:
            number = float.fromhex(stripped.replace("_", ""))
        except (ValueError, OverflowError):
            return None
        return number if math.isfinite(number) else None
    return None


def _finite_float(value) -> float | None:
    # A bool is not an amount: float(True) would read as a $1.00 charge.
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        return _parse_go_float_text(value)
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

# Keep in sync with detailedUsageKeys in
# fi-collector/exporter/clickhouse25exporter/converter.go.
_DETAILED_USAGE_LOOKUP_KEYS = tuple(
    dict.fromkeys(
        (
            *DETAILED_USAGE_KEYS,
            *AttributeAliases.CACHE_READ_TOKENS,
            *AttributeAliases.CACHE_WRITE_TOKENS,
            "llm.token_count.prompt_details.cache_read",
            "llm.token_count.prompt_details.cache_write",
            "llm.token_count.completion_details.reasoning",
        )
    )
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


def _reported_span_cost(attributes: dict) -> float | None:
    """User-provided gen_ai.cost.* / llm.cost.* amount, else gen_ai.usage.*_cost."""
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
            return reported
    return None


def _has_detailed_usage(attributes: dict) -> bool:
    """Whether attributes carry any cache or reasoning count (flat or nested)."""
    for key in _DETAILED_USAGE_LOOKUP_KEYS:
        for value in _alias_values(attributes, key):
            if value is None:
                continue
            if isinstance(value, str) and not value.strip():
                continue
            return True
    return False


def _is_positive_count(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def _resolve_converted_span_cost(
    cost: Any,
    attributes: dict,
    *,
    prompt_tokens: int | None,
    completion_tokens: int | None,
    model: str | None,
    organization_id: str | None,
    project_type: str,
    workspace: Workspace | None,
    dropped_counts: bool = False,
    at: datetime | None = None,
) -> float:
    """Validate a computed or reported span cost, falling back to token pricing."""
    if cost is not None:
        validated = _finite_float(cost)
        return validated if validated is not None and validated >= 0 else 0.0
    reported = _reported_span_cost(attributes)
    if reported is not None:
        return reported
    if dropped_counts:
        return 0.0
    estimated = calculate_cost_from_tokens(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        model=model,
        organization_id=organization_id,
        project_type=project_type,
        workspace=workspace,
        at=at,
    )
    validated = _finite_float(estimated)
    return validated if validated is not None and validated >= 0 else 0.0


def calculate_cost(
    attributes: dict,
    prompt_tokens: int | None,
    completion_tokens: int | None,
    model: str | None,
    organization_id: str | None = None,
    *,
    project_type: str = "",
    workspace: Workspace | None = None,
    dropped_counts: bool = False,
    at: datetime | None = None,
    observation_type: str = "",
    total_tokens: int | None = None,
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
        dropped_counts=dropped_counts,
        at=at,
        observation_type=observation_type,
        total_tokens=total_tokens,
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
    dropped_counts: bool = False,
    at: datetime | None = None,
    observation_type: str = "",
    total_tokens: int | None = None,
) -> tuple[float, bool]:
    """calculate_cost, plus whether a price is known: a reported amount (an
    explicit zero included) or a finite token estimate at a configured rate.
    The zero returned when no price is available is not a price. For a
    qualified span fi.cost.kind names the source of the amount returned,
    whatever label the span arrived with.

    ``workspace`` is the span's own project workspace, as stored: only a custom
    rate visible from it applies. ``at`` is the span's start, the instant a
    token estimate is priced at (the clock when None).

    ``observation_type`` and ``total_tokens`` let an unqualified LLM span with
    token usage and no price be labelled unknown, as the collector does, so
    its zero is read as no price rather than as free usage.
    """
    if attributes.get("fi.usage.contribution") == "none":
        attributes["fi.cost.kind"] = "unknown"
        return 0, False

    # Producer qualification enables cost provenance, not immutable admission.
    track_cost = bool(attributes.get("fi.normalization.profile"))
    # The collector's rule: an LLM span with token usage carries a cost label
    # even without a producer profile. Only the unknown label is added here;
    # qualified-only rules (detailed usage) keep keying on track_cost.
    llm_usage = observation_type == "llm" and any(
        _is_positive_count(count)
        for count in (prompt_tokens, completion_tokens, total_tokens)
    )

    # A user-provided gen_ai.cost.* / llm.cost.* amount wins, then a sender's
    # billed gen_ai.usage.*_cost. Malformed, non-finite, negative or boolean
    # values, and component sums that overflow, count as absent.
    reported = _reported_span_cost(attributes)
    if reported is not None:
        if track_cost:
            attributes["fi.cost.kind"] = "provider_reported"
        return reported, True

    # Cache/reasoning units may have different billing rates. A two-count
    # fallback is not a valid estimate for a qualified producer that reports
    # these units without a billed USD amount. Keep usage, but mark coverage
    # unknown rather than writing a manufactured monetary total.
    if track_cost and _has_detailed_usage(attributes):
        attributes["fi.cost.kind"] = "unknown"
        return 0, False

    # A dropped prompt or completion count leaves only a partial count; without
    # a reported amount, treat the span's cost as unknown rather than pricing
    # from the remaining side alone.
    if dropped_counts or attributes.get(DROPPED_TOKEN_COUNT_KEY):
        if track_cost or llm_usage:
            attributes["fi.cost.kind"] = "unknown"
        return 0, False

    value = calculate_cost_from_tokens(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        model=model,
        organization_id=organization_id,
        project_type=project_type,
        workspace=workspace,
        unavailable=None,
        at=at,
    )
    # A finite rate can still overflow (a huge rate times many tokens), and a
    # negative estimate is never a valid price.
    if value is not None and (not math.isfinite(value) or value < 0):
        value = None
    if track_cost:
        attributes["fi.cost.kind"] = "estimated" if value is not None else "unknown"
    elif value is None and llm_usage:
        attributes["fi.cost.kind"] = "unknown"
    return (0, False) if value is None else (value, True)


def _in_organization(workspace, organization_id) -> bool:
    try:
        expected = uuid.UUID(str(organization_id))
        return uuid.UUID(str(workspace.organization_id)) == expected
    except (TypeError, ValueError, AttributeError):
        return False


def _custom_model_rates(organization_id, workspace, model) -> dict | None:
    """The id and rates of the row that prices ``model`` from ``workspace``: the
    exact name first, else the best pattern row (higher priority, then longer
    literal prefix, then older row)."""
    # Read only the rates: building the model would decrypt its saved
    # credentials, which pricing never needs.
    rate_fields = ("id", "input_token_cost", "output_token_cost")
    scope = workspace_scope_q(CustomAIModel, workspace)
    try:
        exact: dict[str, Any] = (
            CustomAIModel.no_workspace_objects.filter(
                scope, organization_id=organization_id, user_model_id=model
            )
            .values(*rate_fields)
            .get()
        )
        return exact
    except CustomAIModel.DoesNotExist:
        pass
    name = str(model)
    rows = (
        CustomAIModel.no_workspace_objects.filter(
            scope, organization_id=organization_id
        )
        .exclude(match_pattern="")
        .values("match_pattern", "match_priority", "created_at", *rate_fields)
    )
    # The column's validator leaves * as the only wildcard fnmatch reads.
    return min(
        (row for row in rows if fnmatchcase(name, row["match_pattern"])),
        key=lambda row: (
            -row["match_priority"],
            -len(row["match_pattern"].split("*", 1)[0]),
            row["created_at"],
        ),
        default=None,
    )


def _custom_model_pricing(
    organization_id, workspace, model, at: datetime | None = None
) -> dict | None:
    """The organization's rate for ``model`` as visible from ``workspace``.

    The query and both hit and miss cache entries use the workspace's
    visibility scope, so one workspace's rate or miss never prices another
    workspace's span. Without a workspace in the organization nothing is read.
    A cached entry is valid only under the organization's current pattern
    generation, read before the query. A cache failure is a miss and never
    stops pricing.
    """
    if organization_id is None or workspace is None:
        return None
    if not _in_organization(workspace, organization_id):
        return None
    # The model name is text the sender chose and can hold personal data: only
    # its keyed digest reaches the cache key and the log. Keys of the earlier
    # forms, holding the name or an unkeyed digest of it, are never read.
    model_hash = model_name_hash(model, organization_id)
    cache_key = custom_model_pricing_cache_key(
        organization_id, workspace.pk, model_hash
    )
    generation_key = custom_model_pattern_generation_key(organization_id)
    custom_pricing: dict | None = None
    generation = None
    try:
        cached = cache.get_many([cache_key, generation_key])
        generation = cached.get(generation_key)
        if not generation:
            # Missing or evicted: start a new generation, so every entry
            # cached before it is a miss.
            cache.add(generation_key, uuid.uuid4().hex, None)
            generation = cache.get(generation_key)
        entry = cached.get(cache_key)
        if generation and isinstance(entry, dict) and entry.get("gen") == generation:
            custom_pricing = entry
    except Exception as e:  # noqa: BLE001 - a cache outage never stops pricing
        logger.warning("custom_model_pricing_cache_read_failed", error=str(e))
        generation = None
    if custom_pricing is None:
        rates = _custom_model_rates(organization_id, workspace, model)
        if rates is None:
            logger.warning(
                "custom_model_pricing_not_found",
                organization_id=str(organization_id),
                model_hash=model_hash,
            )
            custom_pricing = {"not_found": True}
        else:
            history = list(
                CustomAIModelPrice.objects.filter(custom_model_id=rates["id"])
                .order_by("effective_from")
                .values_list("effective_from", "input_token_cost", "output_token_cost")
            )
            if history:
                custom_pricing = {
                    "froms": [effective_from for effective_from, _, _ in history],
                    "rates": [
                        [float(in_cost or 0), float(out_cost or 0)]
                        for _, in_cost, out_cost in history
                    ],
                }
            else:
                custom_pricing = {
                    "input_cost": float(rates["input_token_cost"] or 0),
                    "output_cost": float(rates["output_token_cost"] or 0),
                }
        if generation:
            try:
                cache.set(
                    cache_key, {**custom_pricing, "gen": generation}, 86400
                )  # 24 hours
            except Exception as e:  # noqa: BLE001 - a cache outage never stops pricing
                logger.warning("custom_model_pricing_cache_write_failed", error=str(e))
    if custom_pricing.get("not_found"):
        return None
    if "froms" not in custom_pricing:
        return {
            "input_cost": custom_pricing["input_cost"],
            "output_cost": custom_pricing["output_cost"],
        }
    idx = effective_index(custom_pricing["froms"], at or timezone.now())
    if idx is None:
        return None
    input_cost, output_cost = custom_pricing["rates"][idx]
    return {"input_cost": input_cost, "output_cost": output_cost}


# Repo-owned archive of per-token rates for retired/older model IDs that
# upstream litellm releases may drop from its bundled price map. Checked only
# as a fallback when litellm.model_cost has no entry for the model.
_ARCHIVED_MODEL_COST: dict[str, dict[str, Any]] = {
    "claude-3-5-haiku-20241022": {
        "input_cost_per_token": 0.0000008,
        "output_cost_per_token": 0.000004,
        "litellm_provider": "anthropic",
    },
    "claude-3-5-haiku-latest": {
        "input_cost_per_token": 0.000001,
        "output_cost_per_token": 0.000005,
        "litellm_provider": "anthropic",
    },
    "claude-3-5-sonnet-20240620": {
        "input_cost_per_token": 0.000003,
        "output_cost_per_token": 0.000015,
        "litellm_provider": "anthropic",
    },
    "claude-3-5-sonnet-20241022": {
        "input_cost_per_token": 0.000003,
        "output_cost_per_token": 0.000015,
        "litellm_provider": "anthropic",
    },
    "claude-3-5-sonnet-latest": {
        "input_cost_per_token": 0.000003,
        "output_cost_per_token": 0.000015,
        "litellm_provider": "anthropic",
    },
    "claude-3-opus-20240229": {
        "input_cost_per_token": 0.000015,
        "output_cost_per_token": 0.000075,
        "litellm_provider": "anthropic",
    },
    "claude-3-sonnet-20240229": {
        "input_cost_per_token": 0.000003,
        "output_cost_per_token": 0.000015,
        "litellm_provider": "anthropic",
    },
    "claude-3-haiku-20240307": {
        "input_cost_per_token": 0.00000025,
        "output_cost_per_token": 0.00000125,
        "litellm_provider": "anthropic",
    },
    "claude-2.1": {
        "input_cost_per_token": 0.000008,
        "output_cost_per_token": 0.000024,
        "litellm_provider": "anthropic",
    },
    "claude-2.0": {
        "input_cost_per_token": 0.000008,
        "output_cost_per_token": 0.000024,
        "litellm_provider": "anthropic",
    },
    "claude-instant-1.2": {
        "input_cost_per_token": 0.0000008,
        "output_cost_per_token": 0.0000024,
        "litellm_provider": "anthropic",
    },
    "gpt-4-0314": {
        "input_cost_per_token": 0.00003,
        "output_cost_per_token": 0.00006,
        "litellm_provider": "openai",
    },
    "gpt-4-0613": {
        "input_cost_per_token": 0.00003,
        "output_cost_per_token": 0.00006,
        "litellm_provider": "openai",
    },
    "gpt-4-32k": {
        "input_cost_per_token": 0.00006,
        "output_cost_per_token": 0.00012,
        "litellm_provider": "openai",
    },
    "gpt-4-32k-0314": {
        "input_cost_per_token": 0.00006,
        "output_cost_per_token": 0.00012,
        "litellm_provider": "openai",
    },
    "gpt-4-32k-0613": {
        "input_cost_per_token": 0.00006,
        "output_cost_per_token": 0.00012,
        "litellm_provider": "openai",
    },
    "gpt-4-vision-preview": {
        "input_cost_per_token": 0.00001,
        "output_cost_per_token": 0.00003,
        "litellm_provider": "openai",
    },
    "gpt-4-1106-preview": {
        "input_cost_per_token": 0.00001,
        "output_cost_per_token": 0.00003,
        "litellm_provider": "openai",
    },
    "gpt-4-0125-preview": {
        "input_cost_per_token": 0.00001,
        "output_cost_per_token": 0.00003,
        "litellm_provider": "openai",
    },
    "gpt-3.5-turbo-0301": {
        "input_cost_per_token": 0.0000015,
        "output_cost_per_token": 0.000002,
        "litellm_provider": "openai",
    },
    "gpt-3.5-turbo-0613": {
        "input_cost_per_token": 0.0000015,
        "output_cost_per_token": 0.000002,
        "litellm_provider": "openai",
    },
    "gpt-3.5-turbo-16k": {
        "input_cost_per_token": 0.000003,
        "output_cost_per_token": 0.000004,
        "litellm_provider": "openai",
    },
    "gpt-3.5-turbo-16k-0613": {
        "input_cost_per_token": 0.000003,
        "output_cost_per_token": 0.000004,
        "litellm_provider": "openai",
    },
    "gpt-3.5-turbo-1106": {
        "input_cost_per_token": 0.000001,
        "output_cost_per_token": 0.000002,
        "litellm_provider": "openai",
    },
    "gemini-1.0-pro": {
        "input_cost_per_token": 0.0000005,
        "output_cost_per_token": 0.0000015,
        "litellm_provider": "vertex_ai-language-models",
    },
    "gemini-1.0-pro-001": {
        "input_cost_per_token": 0.0000005,
        "output_cost_per_token": 0.0000015,
        "litellm_provider": "vertex_ai-language-models",
    },
    "gemini-1.5-pro-001": {
        "input_cost_per_token": 0.00000125,
        "output_cost_per_token": 0.000005,
        "input_cost_per_token_above_128k_tokens": 0.0000025,
        "output_cost_per_token_above_128k_tokens": 0.00001,
        "litellm_provider": "vertex_ai-language-models",
    },
    "gemini-1.5-flash-001": {
        "input_cost_per_token": 0.000000075,
        "output_cost_per_token": 0.0000003,
        "input_cost_per_token_above_128k_tokens": 0.000001,
        "output_cost_per_token_above_128k_tokens": 0.0000006,
        "litellm_provider": "vertex_ai-language-models",
    },
    "gemini/gemini-1.5-pro-001": {
        "input_cost_per_token": 0.0000035,
        "output_cost_per_token": 0.0000105,
        "input_cost_per_token_above_128k_tokens": 0.000007,
        "output_cost_per_token_above_128k_tokens": 0.000021,
        "litellm_provider": "gemini",
    },
    "gemini/gemini-1.5-flash-001": {
        "input_cost_per_token": 0.000000075,
        "output_cost_per_token": 0.0000003,
        "input_cost_per_token_above_128k_tokens": 0.00000015,
        "output_cost_per_token_above_128k_tokens": 0.0000006,
        "litellm_provider": "gemini",
    },
    "o1-preview": {
        "input_cost_per_token": 0.000015,
        "output_cost_per_token": 0.00006,
        "litellm_provider": "openai",
    },
    "o1-preview-2024-09-12": {
        "input_cost_per_token": 0.000015,
        "output_cost_per_token": 0.00006,
        "litellm_provider": "openai",
    },
    "o1-mini": {
        "input_cost_per_token": 0.0000011,
        "output_cost_per_token": 0.0000044,
        "litellm_provider": "openai",
    },
    "o1-mini-2024-09-12": {
        "input_cost_per_token": 0.000003,
        "output_cost_per_token": 0.000012,
        "litellm_provider": "openai",
    },
}


def _catalogue_key(model: str) -> str | None:
    """The exact catalogue key, else the name with its Claude version dashed."""
    if model_cost.get(model):
        return model
    price_key = claude_price_key(model)
    if price_key != model and model_cost.get(price_key):
        return price_key
    return None


def _provider_prefixed_key(model: str) -> str | None:
    """The bare catalogue key of a "provider/model" name, if it is that provider's."""
    if "/" not in model:
        return None
    provider, _, bare = claude_price_key(model).partition("/")
    entry = model_cost.get(bare) if provider and bare else None
    if isinstance(entry, dict) and entry.get("litellm_provider") == provider:
        return bare
    return None


_ARCHIVED_ABOVE_128K_THRESHOLD = 128_000


def _archived_model_rates(
    model: str, *, prompt_tokens: int = 0
) -> dict[str, float] | None:
    """Archived per-token rates for a retired model absent from litellm.model_cost."""
    entry = _ARCHIVED_MODEL_COST.get(model)
    if entry is None:
        normalized = claude_price_key(model)
        entry = _ARCHIVED_MODEL_COST.get(normalized)
        if entry is None and "/" in model:
            for candidate_key in (model, normalized):
                provider, _, bare = candidate_key.partition("/")
                candidate = (
                    _ARCHIVED_MODEL_COST.get(bare) if provider and bare else None
                )
                if (
                    isinstance(candidate, dict)
                    and candidate.get("litellm_provider") == provider
                ):
                    entry = candidate
                    break
    if entry is None:
        return None
    input_rate = float(entry["input_cost_per_token"])
    output_rate = float(entry["output_cost_per_token"])
    if prompt_tokens > _ARCHIVED_ABOVE_128K_THRESHOLD:
        above_input = entry.get("input_cost_per_token_above_128k_tokens")
        if above_input:
            input_rate = float(above_input)
        above_output = entry.get("output_cost_per_token_above_128k_tokens")
        if above_output:
            output_rate = float(above_output)
    return {
        "input_cost_per_token": input_rate,
        "output_cost_per_token": output_rate,
    }


def calculate_cost_from_tokens(
    prompt_tokens: int | None,
    completion_tokens: int | None,
    model: str | None,
    organization_id: str | None = None,
    *,
    project_type: str = "",
    workspace: Workspace | None = None,
    unavailable: float | None = 0.0,
    at: datetime | None = None,
):
    """
    Calculates the cost of a model call based on the number of prompt and completion tokens.

    ``workspace`` is the span's project workspace: only a custom rate visible
    from it applies. Returns ``unavailable`` when usage or pricing is missing.
    A package-table key with a dated schedule row in force at ``at`` (the
    clock when None) is priced at that row instead of the package's rate.
    """
    # A count that is not a number raises NumberFieldError, whose message names
    # the field and never the value.
    if prompt_tokens is None:
        prompt_tokens = 0
    else:
        prompt_tokens = _as_number("prompt_tokens", prompt_tokens, int)
    if completion_tokens is None:
        completion_tokens = 0
    else:
        completion_tokens = _as_number("completion_tokens", completion_tokens, int)
    if (
        not model
        or prompt_tokens < 0
        or completion_tokens < 0
        or (prompt_tokens == 0 and completion_tokens == 0)
    ):
        return unavailable

    custom_pricing = _custom_model_pricing(organization_id, workspace, model, at)
    if custom_pricing is not None:
        # The UI quotes prices per million. Preserve legacy units outside Observe
        # only for names the catalogue does not price.
        catalogued = isinstance(model, str) and (
            _catalogue_key(model) is not None
            or _provider_prefixed_key(model) is not None
        )
        unit = 1_000_000 if project_type == "observe" or catalogued else 1_000
        total = prompt_tokens * (custom_pricing["input_cost"] / unit) + (
            completion_tokens * (custom_pricing["output_cost"] / unit)
        )
        return total if math.isfinite(total) and total >= 0 else unavailable

    if not isinstance(model, str):
        return unavailable
    price_key = _catalogue_key(model) or _provider_prefixed_key(model)
    if price_key is None:
        archived = _archived_model_rates(model, prompt_tokens=prompt_tokens)
        if archived is None:
            return unavailable
        total = (
            prompt_tokens * archived["input_cost_per_token"]
            + completion_tokens * archived["output_cost_per_token"]
        )
        return total if math.isfinite(total) and total >= 0 else unavailable
    rates = scheduled_rates(price_key, at)
    if rates is not None:
        input_cost = prompt_tokens * rates["input_cost_per_token"]
        output_cost = completion_tokens * rates["output_cost_per_token"]
    else:
        input_cost, output_cost = cost_per_token(
            model=price_key,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
    total = input_cost + output_cost
    return total if math.isfinite(total) and total >= 0 else unavailable
