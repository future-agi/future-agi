import ast
import difflib
import json
import re
import time
from collections import Counter
from http import HTTPStatus
from typing import Literal

import litellm
import requests
import structlog
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.core.cache import cache
from django.utils.functional import SimpleLazyObject
from huggingface_hub.errors import HfHubHTTPError
from litellm.llms.custom_llm import CustomLLM, ModelResponse

try:
    from agentic_eval.core_evals.run_prompt.available_models import AVAILABLE_MODELS
except ImportError:
    from model_hub._compat.ext_symbols import AVAILABLE_MODELS
from model_hub.models.ai_model import AIModel
from model_hub.models.choices import DataTypeChoices
from model_hub.models.conversations import Message, Node
from model_hub.models.metric import Metric
from model_hub.services.huggingface_access import (
    HubAccessTokenNeeded,
    hub_client_token,
    hub_headers,
    needs_access_token,
    organization_hub_token,
)
from model_hub.utils.azure_endpoints import normalize_azure_custom_model_config
from model_hub.utils.model_endpoints import (
    INVALID_MODEL_CONFIGURATION,
    calls_endpoint_url,
    endpoint_call_error_message,
    guarded_completion,
    is_google_credential_other_than_a_service_account_key,
    names_platform_value,
    normalize_custom_model_config,
    vertex_call_has_no_service_account_key,
)
from model_hub.utils.model_key import ModelKeyMissing, model_key_missing
from tfc.utils.clickhouse import ClickHouseClientSingleton
from tfc.utils.error_codes import get_error_message

try:
    from tfc.utils.ssrf_guard import (
        SsrfBlocked,
        endpoint_status_message,
        guarded_post,
    )
except ImportError:
    from model_hub._compat.ssrf_guard import (
        SsrfBlocked,
        endpoint_status_message,
        guarded_post,
    )
from model_hub.utils.custom_model_credentials import (
    BEDROCK_API_KEYS_CONFLICT,
    VERTEX_SIGN_IN_FAILED,
    CustomModelCredentialError,
    bedrock_api_keys,
    check_litellm_payload_credentials,
    service_account_info,
    vertex_sign_in_failed,
)
from sockets.targets import relay_delivery
from tfc.utils.types import ClickhouseDatatypes

logger = structlog.get_logger(__name__)


# The HuggingFace Hub now emits the `List` feature type (datasets 4.0) in dataset
# metadata, which pinned datasets 3.6.0 can't parse: load_dataset() raises
# "Feature type 'List' not found" and streaming ingestion loads zero rows. Alias it
# to the 3.6.0 equivalent (LargeList); setdefault leaves a future upgrade untouched.
def _alias_hf_list_feature_type() -> None:
    try:
        from datasets.features import features as _hf_features

        if hasattr(_hf_features, "_FEATURE_TYPES") and hasattr(
            _hf_features, "LargeList"
        ):
            _hf_features._FEATURE_TYPES.setdefault("List", _hf_features.LargeList)
    except ModuleNotFoundError as exc:
        # The slim backend (and the standalone image) leave `datasets` out:
        # nothing to patch. A module missing inside datasets stays loud.
        if exc.name != "datasets":
            logger.warning("hf List feature-type shim did not install", exc_info=True)
        else:
            logger.debug("hf List feature-type shim skipped: datasets is not installed")
    except Exception:  # defensive: datasets internals moved
        logger.warning("hf List feature-type shim did not install", exc_info=True)


_alias_hf_list_feature_type()


class MyCustomLLM(CustomLLM):
    def __init__(self, **kwargs):
        super().__init__()

    def completion(
        self,
        model,
        api_base,
        api_key,
        messages,
        headers=None,
        max_tokens=100,
        temperature=0.7,
        top_p=1.0,
        stream=False,
        **kwargs,
    ):
        if headers is None:
            headers = {}
        url = api_base
        if url is None or url == "":
            raise ValueError("api_base not set. Set api_base for custom endpoints")
        model_response = ModelResponse()
        headers = headers or {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        # prompt = " ".join([message["content"] for message in messages])  # type: ignore
        json_data = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
            "stream": stream,
        }
        try:
            resp = litellm.module_level_client.post(
                url,
                json=json_data,
                headers=headers,
                stream=stream,
            )

            if resp.status_code != 200:
                resp.raise_for_status()

            response_json = resp.json()
            model_response.choices[0].message.content = (
                response_json.get("choices", {})[0]
                .get("message", {})
                .get("content", "")
            )
            model_response.created = int(time.time())
            model_response.model = model
            logger.info(f"model_response********: {model_response}")
            return model_response
        except Exception as e:
            logger.exception(f"Error in CustomLLM completion {str(e)}")
            raise Exception("Error in CustomLLM completion")  # noqa: B904


def remove_empty_text_from_messages(messages):
    """
    Remove empty text content from messages.

    Handles both string content (simple format) and list content (multi-modal format).
    - String content: kept as-is if non-empty
    - List content: filters out items with empty type values
    """
    final_messages = []
    for message in messages:
        if message.get("content"):
            contents = message.get("content")
            # Handle string content (simple message format)
            if isinstance(contents, str):
                if contents.strip():
                    final_messages.append(
                        {"role": message["role"], "content": contents}
                    )
                continue
            # Handle list content (multi-modal format)
            final_content = []
            for content in contents:
                if isinstance(content, dict):
                    key_to_check = content.get("type")
                    if key_to_check:
                        if content.get(key_to_check):
                            final_content.append(content)
                    else:
                        final_content.append(content)
                else:
                    # Non-dict items in list, keep as-is
                    final_content.append(content)
            if final_content:
                final_messages.append(
                    {"role": message["role"], "content": final_content}
                )
    return final_messages


def convert_messages_to_text_only(messages):
    """
    Convert multi-modal messages to text-only messages for providers that don't support multi-modal content.
    If a system message is present, include it as the first message (content always as string, even if empty).
    All other messages: only include user messages with non-empty content (converted to string).
    """
    converted_messages = []

    for message in messages:
        role = message.get("role")
        content = message.get("content", "")

        if role == "system" and content:
            # Convert content to string (text extraction for multimodal)
            if isinstance(content, list):
                text_parts = []
                for item in content:
                    if isinstance(item, dict):
                        if item.get("type") == "text" and item.get("text"):
                            text_parts.append(item["text"])
                converted_content = " ".join(text_parts).strip()
            elif isinstance(content, str):
                converted_content = content.strip()
            else:
                converted_content = str(content) if content else ""
            # Always include the first system message, even if content is empty
            if converted_content not in ["", None, "None", [], {}]:
                converted_messages.append(
                    {"role": "system", "content": converted_content}
                )
        elif role == "user" and content:
            converted_messages.append({"role": "user", "content": content})

    return converted_messages


def convert_vals(vals):
    if ClickhouseDatatypes.get_data_type(vals) == ClickhouseDatatypes.JSON:
        return json.dumps(vals)

    return str(vals)


def check_valid_metrics(metric_type, ai_model_id):
    client = ClickHouseClientSingleton()

    filter_query = f"""
        SELECT DISTINCT arrayElement(Features.Value, indexOf(Features.Key, 'node_id')) AS FeatureValue
        FROM events
        WHERE AIModel = '{ai_model_id}'
        AND has(Features.Key, 'node_id')
        AND deleted=0
        ORDER BY EventDateTime ASC
        LIMIT 10

    """
    clickhouse_data = client.execute_read(filter_query)
    node_ids = [d[0] for d in clickhouse_data]
    prompt_template = False
    context = False
    content = False
    for node in node_ids:
        node_data = Node.objects.filter(id=node).get()
        message = Message.objects.filter(id=node_data.message.id).get()
        if message.author.get("role") == "user":
            content = message.content
            rag_info = content.get("rag_info")

            if rag_info.get("variables"):
                pass
            if rag_info.get("prompt_template"):
                prompt_template = True
            if rag_info.get("context"):
                context = True
            break

    if metric_type == "EVALUATE_CONTEXT":
        if not context:
            return False, get_error_message("METRIC_VALID_CONTEXT")
    elif metric_type == "EVALUATE_PROMPT_TEMPLATE":
        if not prompt_template:
            return False, get_error_message("METRIC_VALID_TEMPLATE")
    else:
        if not content:
            return False, get_error_message("METRIC_VALID_CONTENT")
    return True, True


def check_data_valid_for_model(model_type, ai_model_id, conversation):
    client = ClickHouseClientSingleton()

    filter_query = f"""
        SELECT DISTINCT arrayElement(Features.Value, indexOf(Features.Key, 'node_id')) AS FeatureValue
        FROM events
        WHERE AIModel = '{ai_model_id}'
        AND has(Features.Key, 'node_id')
        AND deleted=0
        ORDER BY EventDateTime ASC
        LIMIT 10

    """
    clickhouse_data = client.execute_read(filter_query)
    node_ids = [d[0] for d in clickhouse_data]
    if node_ids:
        variables = False
        prompt_template = False
        context = False
        content = False
        for node in node_ids:
            node_data = Node.objects.filter(id=node).get()
            message = Message.objects.filter(id=node_data.message.id).get()
            if message.author.get("role") == "user":
                rag_info = message.content.get("rag_info")

                if message.content:
                    content = True
                if rag_info.get("variables"):
                    variables = True
                if rag_info.get("prompt_template"):
                    prompt_template = True
                if rag_info.get("context"):
                    context = True
                break
        variables_input = False
        prompt_template_input = False
        context_input = False
        content_input = False

        if model_type == AIModel.ModelTypes.GENERATIVE_LLM:
            if "chat_history" in conversation:
                chat_history = conversation["chat_history"]
                for _index, item in enumerate(chat_history):
                    if item.get("role") == "user":
                        if item.get("content"):
                            content_input = True
                        if item.get("context"):
                            context_input = True
                        if item.get("variables"):
                            variables_input = True
                        if item.get("prompt_template"):
                            prompt_template_input = True
                        break
            elif "chat_graph" in conversation:
                chat_graph = conversation["chat_graph"]
                for node_data in chat_graph["nodes"]:
                    item = node_data["message"]
                    if item["author"].get("role") == "user":
                        if item.get("content"):
                            content_input = True
                        if item.get("context"):
                            context_input = True
                        if item.get("variables"):
                            variables_input = True
                        if item.get("prompt_template"):
                            prompt_template_input = True
                        break

        elif model_type == AIModel.ModelTypes.GENERATIVE_IMAGE:
            chat_history = conversation["chat_history"]
            for _index, item in enumerate(chat_history):
                if item.get("role") == "user":
                    if item.get("content"):
                        content_input = True
                    if item.get("context"):
                        context_input = True
                    if item.get("variables"):
                        variables_input = True
                    if item.get("prompt_template"):
                        prompt_template_input = True
                    break

        if (
            variables != variables_input
            or prompt_template != prompt_template_input
            or content != content_input
            or context != context_input
        ):
            return False, get_error_message("INPUT_DATA_MISMATCHED")
    return True, True


def get_evaluation_type(evaluation_type):
    if evaluation_type == "EVALUATE_CONTEXT":
        return Metric.EvalMetricTypes.get_eval_metric_type(1)

    if evaluation_type == "EVALUATE_PROMPT_TEMPLATE":
        return Metric.EvalMetricTypes.get_eval_metric_type(3)

    if evaluation_type == "EVAL_CONTEXT_RANKING":
        return Metric.EvalMetricTypes.get_eval_metric_type(5)

    return Metric.EvalMetricTypes.get_eval_metric_type(4)


def _validated_completion(provider, **kwargs):
    # Last check on what LiteLLM receives before the validation call, which
    # always carries the credentials being saved.
    check_litellm_payload_credentials(kwargs, provider, org_credential=True)
    return litellm.completion(**kwargs)


def validate_model_working(model_name, api_key, provider):
    if names_platform_value(api_key):
        # A key or setting that holds a reference (such as os.environ/... or
        # oidc/...) instead of a literal value is never sent: the model is not
        # called with it.
        return Exception(INVALID_MODEL_CONFIGURATION)
    # Nor is one that may not be a model's Google credential: the Vertex
    # branch below calls the model directly, not through the shared guard.
    if isinstance(
        api_key, dict
    ) and is_google_credential_other_than_a_service_account_key(
        provider, *api_key.values()
    ):
        return Exception(INVALID_MODEL_CONFIGURATION)
    # Nor is a model without its own key: the check's call would otherwise run
    # on another key.
    if model_key_missing(provider, api_key):
        return ModelKeyMissing()
    msg = [
        {"role": "system", "content": "Be a helpful Assistant."},
        {"role": "user", "content": "What is the weather like today?"},
    ]
    # Set when litellm is given a tenant base URL: its errors then reach the
    # tenant as generic categorised text (endpoint_call_error_message).
    endpoint_call = False
    try:
        payload = {
            "messages": msg,
            "model": model_name,
            # "temperature": 0.7,
            # "max_tokens": 1,
        }
        if provider == "bedrock":
            # A filled API key is the bearer token and wins over AWS keys, as
            # at run time; a blank one is no key, and the AWS keys are used.
            bedrock_keys = bedrock_api_keys(api_key)
            if len(bedrock_keys) > 1:
                return Exception(BEDROCK_API_KEYS_CONFLICT)
            if bedrock_keys:
                api_key = {
                    "key": bedrock_keys[0],
                    "aws_region_name": api_key.get("aws_region_name"),
                }
            else:
                api_key = {
                    name: value
                    for name, value in api_key.items()
                    if name not in ("key", "api_key")
                }
        if "key" in api_key.keys():
            arguments = {**payload, "api_key": api_key["key"]}
            # A customer's Vertex model is not called with a key alone.
            if vertex_call_has_no_service_account_key(provider, arguments):
                return Exception(INVALID_MODEL_CONFIGURATION)
            response = litellm.completion(**arguments)
        else:
            if provider == "bedrock" or provider == "sagemaker":
                aws_region = api_key.get("aws_region_name")
                if not isinstance(aws_region, str) or not re.fullmatch(
                    r"[a-z]{2}(?:-gov|-iso[a-z]*)?-[a-z]+-\d+",
                    aws_region.strip(),
                ):
                    return Exception("Invalid AWS region name.")
                response = _validated_completion(
                    provider,
                    **payload,
                    custom_llm_provider=provider,
                    aws_access_key_id=api_key["aws_access_key_id"],
                    aws_secret_access_key=api_key["aws_secret_access_key"],
                    aws_region_name=aws_region.strip(),
                )
            elif provider == "azure":
                # The tenant's endpoint, called through a guarded client
                # (checked, pinned connection; no redirects).
                normalized = normalize_azure_custom_model_config(api_key)
                endpoint_call = True
                if normalized.get("azure_endpoint_type") == "foundry":
                    if isinstance(payload.get("model"), str) and not payload[
                        "model"
                    ].startswith("azure_ai/"):
                        payload["model"] = f"azure_ai/{payload['model']}"
                    response = guarded_completion(
                        **payload,
                        custom_llm_provider="azure_ai",
                        api_base=normalized["api_base"],
                        api_key=normalized["api_key"],
                    )
                else:
                    response = guarded_completion(
                        **payload,
                        custom_llm_provider=provider,
                        api_base=normalized["api_base"],
                        api_version=normalized["api_version"],
                        api_key=normalized["api_key"],
                    )
            elif provider == "vertex_ai":
                # A key given alone (the edit form's) gives no configuration.
                vertex_config = api_key.get("config_json", {})
                vertex_location = vertex_config.get("location")
                creds = {k: v for k, v in vertex_config.items() if k != "location"}  # noqa: F841
                completion_kwargs = {
                    **payload,
                    "custom_llm_provider": provider,
                    "vertex_credentials": json.dumps(service_account_info(api_key)),
                }
                if vertex_location:
                    completion_kwargs["vertex_location"] = vertex_location
                # Nor with no configuration, or one that gives nothing but
                # its location.
                if vertex_call_has_no_service_account_key(provider, completion_kwargs):
                    return Exception(INVALID_MODEL_CONFIGURATION)
                response = litellm.completion(**completion_kwargs)
            elif provider == "openai":
                # Only the arguments an OpenAI-compatible model needs: the
                # rest of a config (extra_headers, ...) would reach litellm.
                payload["model"] = "openai/" + payload["model"]
                payload.update(
                    {
                        name: api_key[name]
                        for name in ("api_key", "api_base", "organization")
                        if api_key.get(name)
                    }
                )
                endpoint_call = calls_endpoint_url(payload)
                response = guarded_completion(**payload)
            else:
                try:
                    # One endpoint, the one that is saved, POSTed through the
                    # address-checked guard (no redirects, capped body,
                    # generic errors).
                    config = normalize_custom_model_config(api_key["config_json"])
                    response = guarded_post(
                        config["api_base"],
                        json=payload,
                        headers=config["headers"],
                        timeout=30,
                    )
                    # The model's own calls POST to this URL as given too, so
                    # a bare base such as .../v1 is wrong, not just this check.
                    # OpenAI-compatible servers also 404 an unknown model.
                    # Never repeat the URL, the server's reason text or the
                    # body: they could describe an internal service.
                    if response.status_code in (404, 405):
                        raise Exception(
                            f"The endpoint answered {response.status_code} "
                            f"{HTTPStatus(response.status_code).phrase}. API "
                            "Base URL must be the full chat-completions URL, "
                            "such as https://your-host/v1/chat/completions, "
                            f"and the server must serve model '{model_name}'."
                        )
                    if response.status_code >= 400:
                        raise Exception(endpoint_status_message(response.status_code))
                    return response.text
                except Exception as e:
                    logger.warning(
                        "custom model validation failed",
                        provider=provider,
                        error_type=type(e).__name__,
                        category=getattr(e, "category", None),
                    )
                    return Exception(e)
            return response.choices[0].message.content

    except SsrfBlocked as e:
        # A base URL the address policy refuses: generic text, no host.
        logger.warning(
            "model validation refused an endpoint",
            provider=provider,
            category=getattr(e, "category", None),
        )
        return Exception(str(e))
    except Exception as e:
        if endpoint_call:
            # Provider text can carry the endpoint's body (a redirect target's
            # answer included) or its URL: categorised generic text only.
            logger.warning(
                "model validation failed",
                provider=provider,
                error_type=type(e).__name__,
            )
            return Exception(endpoint_call_error_message(e))
        # Expected user-input/connectivity validation failure (e.g. a bad
        # Vertex/Bedrock credential or an invalid private key). This function
        # only validates user-supplied model credentials and always returns the
        # error to the caller as an Exception (-> clean 400), so log at WARNING
        # to keep it out of Sentry (event_level=ERROR) while preserving a
        # breadcrumb. See CORE-BACKEND-119X. Value-free: provider errors can
        # carry the base URL or an upstream body.
        if vertex_sign_in_failed(e):
            # A fixed message; Google's token endpoint reply is not shown.
            logger.warning("vertex_sign_in_failed", error_type=e.__class__.__name__)
            return Exception(VERTEX_SIGN_IN_FAILED)
        if isinstance(e, CustomModelCredentialError):
            # Our own fixed message (e.g. an invalid saved Vertex AI location).
            return Exception(str(e))
        logger.warning(
            "model validation failed", provider=provider, error_type=type(e).__name__
        )
        status = False
        try:
            error_message = str(e).split("litellm.")[1].split("Traceback")[0]
            status = True
            return Exception(error_message)
        except Exception as e:
            if status:
                return Exception(error_message)
            else:
                return Exception(str(e))


async def send_message_to_channel_async(organization_id, message):
    if not isinstance(message, dict):
        logger.exception(f"Message is not a dictionary: {message}")
        return
    channel_name, event = relay_delivery(organization_id, message)
    channel_layer = get_channel_layer()
    try:
        await channel_layer.group_send(channel_name, event)
    except Exception as e:
        logger.exception(
            f"websocket: Error sending message to channel {channel_name}: {str(e)}"
        )
        # raise e


def _uuid_group(uuid, organization_id):
    """The group of stream ``uuid`` in ``organization_id``; None without an
    organization: a stream message is only ever delivered inside its
    organization."""
    if organization_id is None:
        logger.warning("websocket_uuid_message_without_organization", uuid=str(uuid))
        return None
    return f"uuid_org_{organization_id}_{uuid}"


async def send_message_to_uuid_async(uuid, message, organization_id=None):
    if not isinstance(message, dict):
        logger.exception(f"Message is not a dictionary: {message}")
        return
    channel_name = _uuid_group(uuid, organization_id)
    if channel_name is None:
        return
    event = {"type": "send_data", "data": message}
    channel_layer = get_channel_layer()
    try:
        await channel_layer.group_send(channel_name, event)
    except Exception as e:
        logger.exception(
            f"websocket: Error sending message to channel {channel_name}: {str(e)}"
        )
        # raise e


async def broadcast_to_uuid_async(uuid, data, organization_id=None):
    if not isinstance(data, dict):
        logger.exception(f"Message is not a dictionary: {data}")
        return
    await send_message_to_uuid_async(
        uuid, {"type": "message_type", "data": data, "uuid": uuid}, organization_id
    )


def send_message_to_channel(organization_id, message):
    """
    Synchronous wrapper for send_message_to_channel_async
    """
    try:
        # Try using async_to_sync first
        async_to_sync(send_message_to_channel_async)(organization_id, message)
    except RuntimeError:
        # If that fails (which can happen in Celery), use a more
        # careful approach to event loop management
        import asyncio

        # Create a new event loop
        new_loop = asyncio.new_event_loop()

        try:
            new_loop.run_until_complete(
                send_message_to_channel_async(organization_id, message)
            )
        finally:
            # Clean up
            new_loop.close()


def get_diff(base_text, modified_text):
    """
    Compare two strings and return a list of dictionaries with text and color properties.
    Black: words that are common to both strings
    Red: words that are in base_text but not in modified_text (removed)
    Green: words that are in modified_text but not in base_text (added)

    Example usage:
        str1 = "the quick brown fox jumps over the lazy dog"
        str2 = "the brown fox quickly jumps over the dog"

        result = get_diff(str1, str2)
        print(result)
    """

    base_words = str(base_text).split()
    modified_words = str(modified_text).split()

    sm = difflib.SequenceMatcher(None, base_words, modified_words)
    result = []

    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            # Words are the same in both texts
            for word in base_words[i1:i2]:
                result.append({"text": word, "status": "default"})
        elif tag == "delete":
            # Words removed from base text
            for word in base_words[i1:i2]:
                result.append({"text": word, "status": "removed"})
        elif tag == "insert":
            # Words added to modified text
            for word in modified_words[j1:j2]:
                result.append({"text": word, "status": "added"})
        elif tag == "replace":
            # Words replaced - show removed words in removed and added words in added
            for word in base_words[i1:i2]:
                result.append({"text": word, "status": "removed"})
            for word in modified_words[j1:j2]:
                result.append({"text": word, "status": "added"})

    return result


def send_message_to_uuid(uuid, message, organization_id=None):
    """
    Synchronous wrapper for sending messages to a specific UUID channel
    """
    try:
        # Try using async_to_sync first
        async_to_sync(send_message_to_uuid_async)(uuid, message, organization_id)
    except RuntimeError:
        # If that fails (which can happen in Celery), use a more
        # careful approach to event loop management
        import asyncio

        # Create a new event loop
        new_loop = asyncio.new_event_loop()

        # Create a fresh channel layer within this new loop context
        async def run_with_new_channel_layer():
            if not isinstance(message, dict):
                logger.exception(f"Message is not a dictionary: {message}")
                return
            channel_name = _uuid_group(uuid, organization_id)
            if channel_name is None:
                return
            # Get a fresh channel layer in this loop's context
            channel_layer = get_channel_layer()
            try:
                event = {"type": "send_data", "data": message}
                await channel_layer.group_send(channel_name, event)
            except Exception as e:
                logger.exception(
                    f"websocket: Error sending message to channel {channel_name}: {str(e)}"
                )
                # raise e

        try:
            new_loop.run_until_complete(
                send_message_to_uuid_async(uuid, message, organization_id)
            )
        finally:
            # Clean up
            new_loop.close()


def broadcast_to_uuid(uuid, data, organization_id=None):
    """
    Synchronous wrapper for broadcasting messages to a specific UUID channel
    """
    try:
        # Try using async_to_sync first
        async_to_sync(broadcast_to_uuid_async)(uuid, data, organization_id)
    except RuntimeError:
        # If that fails (which can happen in Celery), use a more
        # careful approach to event loop management
        import asyncio

        # Create a new event loop
        new_loop = asyncio.new_event_loop()

        try:
            new_loop.run_until_complete(
                broadcast_to_uuid_async(uuid, data, organization_id)
            )
        finally:
            # Clean up
            new_loop.close()


# Function to load huggingface dataset, retrying a failed Hub call with the same token
def load_hf_dataset_with_retries(
    dataset_name,
    config_name,
    split,
    organization_id,
    max_reties=3,
    streaming=True,
    revision=None,
):
    # The organization's saved Hugging Face key, or no token. A saved key this
    # deployment cannot decrypt raises (KeyUnreadable).
    hf_token = organization_hub_token(organization_id)
    for attempt in range(max_reties):
        try:
            if revision:
                from tfc.utils.lazy_extras import load_extra

                snapshot = load_extra("datasets", "ml").load_dataset(
                    dataset_name,
                    name=config_name,
                    split=split,
                    streaming=True,
                    token=hub_client_token(hf_token),
                    revision=revision,
                )
                if streaming:
                    return snapshot
                if snapshot.features is None:
                    raise ValueError("The selected revision has no declared schema")
                return {
                    "features": [
                        {"name": name, "type": feature}
                        for name, feature in snapshot.features.to_dict().items()
                    ]
                }
            if not streaming:
                headers = hub_headers(hf_token)
                API_URL = f"https://datasets-server.huggingface.co/first-rows?dataset={dataset_name}&config={config_name}&split={split}"
                response = requests.get(API_URL, headers=headers, timeout=30)
                response.raise_for_status()
                return response.json()
            else:
                from tfc.utils.lazy_extras import load_extra

                load_dataset = load_extra("datasets", "ml").load_dataset
                hf_dataset = load_dataset(
                    dataset_name,
                    name=config_name,
                    split=split,
                    streaming=streaming,
                    token=hub_client_token(hf_token),
                )
                return hf_dataset
        except (
            HfHubHTTPError,
            requests.exceptions.ConnectionError,
            requests.exceptions.HTTPError,
        ) as e:
            if needs_access_token(e, hf_token):
                raise HubAccessTokenNeeded() from e
            logger.error(
                f"Error in loading huggingface dataset attempt({attempt + 1}). Retrying"
            )
            time.sleep(2**attempt)
        except Exception as e:
            if needs_access_token(e, hf_token):
                raise HubAccessTokenNeeded() from e
            logger.exception(f"Error fetching Huggingface Dataset: {e}")
            raise e
    return None


# Get the data type of the column
def get_data_type_huggingface(column_info):
    data_type_map = {
        "string": DataTypeChoices.TEXT.value,
        "int8": DataTypeChoices.INTEGER.value,
        "int16": DataTypeChoices.INTEGER.value,
        "int32": DataTypeChoices.INTEGER.value,
        "int64": DataTypeChoices.INTEGER.value,
        "uint8": DataTypeChoices.INTEGER.value,
        "uint16": DataTypeChoices.INTEGER.value,
        "uint32": DataTypeChoices.INTEGER.value,
        "uint64": DataTypeChoices.INTEGER.value,
        "integer": DataTypeChoices.INTEGER.value,
        "int": DataTypeChoices.INTEGER.value,
        "bigint": DataTypeChoices.INTEGER.value,
        "smallint": DataTypeChoices.INTEGER.value,
        "tinyint": DataTypeChoices.INTEGER.value,
        "decimal128": DataTypeChoices.FLOAT.value,
        "decimal256": DataTypeChoices.FLOAT.value,
        "decimal": DataTypeChoices.FLOAT.value,
        "float": DataTypeChoices.FLOAT.value,
        "float16": DataTypeChoices.FLOAT.value,
        "float32": DataTypeChoices.FLOAT.value,
        "float64": DataTypeChoices.FLOAT.value,
        "datetime": DataTypeChoices.DATETIME.value,
        "Image": DataTypeChoices.IMAGE.value,
        "Audio": DataTypeChoices.AUDIO.value,
        "Pdf": DataTypeChoices.DOCUMENT.value,
        "PDF": DataTypeChoices.DOCUMENT.value,
        "pdf": DataTypeChoices.DOCUMENT.value,
        "Document": DataTypeChoices.DOCUMENT.value,
        "document": DataTypeChoices.DOCUMENT.value,
        "date32": DataTypeChoices.DATETIME.value,
        "date64": DataTypeChoices.DATETIME.value,
        "date": DataTypeChoices.DATETIME.value,
        "duration[s]": DataTypeChoices.DATETIME.value,
        "duration[ms]": DataTypeChoices.DATETIME.value,
        "duration[us]": DataTypeChoices.DATETIME.value,
        "duration[ns]": DataTypeChoices.DATETIME.value,
        "time32[s]": DataTypeChoices.DATETIME.value,
        "time32[ms]": DataTypeChoices.DATETIME.value,
        "time64[us]": DataTypeChoices.DATETIME.value,
        "time64[ns]": DataTypeChoices.DATETIME.value,
        "timestamp": DataTypeChoices.DATETIME.value,
        "timestamp[s]": DataTypeChoices.DATETIME.value,
        "timestamp[ms]": DataTypeChoices.DATETIME.value,
        "timestamp[us]": DataTypeChoices.DATETIME.value,
        "timestamp[ns]": DataTypeChoices.DATETIME.value,
        "ClassLabel": DataTypeChoices.TEXT.value,
        "void": DataTypeChoices.TEXT.value,
        "text": DataTypeChoices.TEXT.value,
        "varchar": DataTypeChoices.TEXT.value,
        "char": DataTypeChoices.TEXT.value,
        "large_string": DataTypeChoices.TEXT.value,
        "str": DataTypeChoices.TEXT.value,
        "double": DataTypeChoices.FLOAT.value,
        "numeric": DataTypeChoices.FLOAT.value,
        "real": DataTypeChoices.FLOAT.value,
        "time": DataTypeChoices.DATETIME.value,
        "dict": DataTypeChoices.JSON.value,
        "dictionary": DataTypeChoices.JSON.value,
        "object": DataTypeChoices.JSON.value,
        "json": DataTypeChoices.JSON.value,
        "jsonb": DataTypeChoices.JSON.value,
        "list": DataTypeChoices.ARRAY.value,
        "array": DataTypeChoices.ARRAY.value,
        "vector": DataTypeChoices.ARRAY.value,
        "tensor": DataTypeChoices.ARRAY.value,
        "Value": DataTypeChoices.TEXT.value,
        "Translation": DataTypeChoices.JSON.value,
        "TranslationVariableLanguages": DataTypeChoices.JSON.value,
        "category": DataTypeChoices.TEXT.value,
        "bool": DataTypeChoices.BOOLEAN.value,
        "boolean": DataTypeChoices.BOOLEAN.value,
        "bool_": DataTypeChoices.BOOLEAN.value,
        None: DataTypeChoices.TEXT.value,
    }
    if isinstance(column_info["type"], list):
        data_type = DataTypeChoices.ARRAY.value
    else:
        if column_info["type"].get("_type") == "Sequence":
            if column_info["type"].get("feature", {}).get("dtype"):
                data_type = DataTypeChoices.ARRAY.value
            else:
                data_type = DataTypeChoices.JSON.value
        else:
            try:
                data_type = data_type_map[
                    (
                        column_info["type"].get("dtype")
                        if "dtype" in column_info["type"]
                        else column_info["type"].get("_type")
                    )
                ]
            except KeyError:
                data_type = DataTypeChoices.TEXT.value

    return data_type


FORBIDDEN_SQL_PATTERNS = {
    "execute",
    "executemany",
    "raw",
    "RawSQL",
    "cursor",
    "sql",
    "psycopg2",
    "sqlite3",
}


class SQLDetector(ast.NodeVisitor):
    def __init__(self):
        self.found_sql = False

    def visit_Attribute(self, node):
        if isinstance(node.attr, str) and node.attr.lower() in FORBIDDEN_SQL_PATTERNS:
            self.found_sql = True
        self.generic_visit(node)

    def visit_Name(self, node):
        if isinstance(node.id, str) and node.id.lower() in FORBIDDEN_SQL_PATTERNS:
            self.found_sql = True


def contains_sql(code: str) -> bool:
    try:
        tree = ast.parse(code)
        detector = SQLDetector()
        detector.visit(tree)
        return detector.found_sql
    except Exception:
        # If AST parsing fails, better to be cautious
        return True


def submit_with_retry(executor, func, *args, **kwargs):
    """
    Submit a task to the executor with retry logic for shutdown errors.

    This function wraps the task execution with proper database connection
    handling to avoid stale connections in background threads.

    Args:
        executor: The executor instance (ThreadPoolExecutor)
        func: Function to execute
        *args, **kwargs: Arguments for the function

    Returns:
        Future object from the executor
    """
    from django.db import close_old_connections, connection

    def safe_execution():
        """Wrapper that ensures proper database connection handling."""
        try:
            close_old_connections()
            connection.ensure_connection()
            return func(*args, **kwargs)
        except Exception as e:
            logger.exception(f"Background task {func.__name__} failed: {e}")
            raise
        finally:
            close_old_connections()

    max_retries = 3
    for attempt in range(max_retries):
        try:
            return executor.submit(safe_execution)
        except RuntimeError as e:
            if (
                "cannot schedule new futures after shutdown" in str(e)
                and attempt < max_retries - 1
            ):
                logger.warning(
                    f"Executor shutdown detected, retrying attempt {attempt + 1}/{max_retries}"
                )
                import time

                time.sleep(0.1 * (attempt + 1))  # Exponential backoff
                continue
            else:
                raise


def track_running_eval_count(
    prompt_config_eval_id: str,
    start: bool = False,
    operation: Literal["get", "set"] = "set",
    num=None,
):
    cache_key = f"prompt_eval_{prompt_config_eval_id}"
    existing_count = cache.get(cache_key, 0)
    if operation == "get":
        return existing_count == 0
    else:
        if start:
            if num:
                cache.set(cache_key, existing_count + num)
            else:
                cache.set(cache_key, existing_count + 1)
        else:
            cache.set(cache_key, existing_count - 1)


class AnnotationCorpusBuilder:
    def __init__(self):
        # nltk is imported lazily: it drags scipy + scikit-learn in.
        from nltk.corpus import stopwords
        from nltk.stem import WordNetLemmatizer

        from tfc.utils.nltk_data import ensure_nltk_data

        # The images bake these into NLTK_DATA (bin/install_nltk_data.py) and
        # turn run-time downloads off; a dev/CI checkout downloads them here,
        # on first use, instead of on every process start.
        ensure_nltk_data(
            "stopwords", "wordnet", "punkt_tab", "averaged_perceptron_tagger_eng"
        )
        self.lemmatizer = WordNetLemmatizer()
        self.stop_words = set(stopwords.words("english"))

    def get_wordnet_pos(self, tag):
        """Map POS tag to WordNet POS tag for lemmatization."""
        from nltk.corpus import wordnet  # lazy

        if tag.startswith("J"):
            return wordnet.ADJ
        elif tag.startswith("V"):
            return wordnet.VERB
        elif tag.startswith("N"):
            return wordnet.NOUN
        elif tag.startswith("R"):
            return wordnet.ADV
        else:
            return wordnet.NOUN  # default to noun

    def build_annotation_corpus(self, sentences):
        import nltk  # lazy: keep heavy import off the startup path

        lemmatized_words = []
        sentence_words = []

        for sent in sentences:
            tokens = nltk.word_tokenize(sent)
            pos_tags = nltk.pos_tag(tokens)

            # Lemmatize and remove stopwords
            lemmas = [
                self.lemmatizer.lemmatize(word.lower(), self.get_wordnet_pos(pos))
                for word, pos in pos_tags
                if word.lower() not in self.stop_words and word.isalpha()
            ]

            lemmatized_words.extend(lemmas)
            sentence_words.append(len(lemmas))

        # Create vocabulary
        vocab = sorted(set(lemmatized_words))

        min_sen_len = min(sentence_words)
        max_sen_len = max(sentence_words)
        avg_len = sum(sentence_words) / len(sentence_words)

        # Word counts
        word_counts = Counter(lemmatized_words)
        top_20 = [word for word, count in word_counts.most_common(20)]

        return vocab, top_20, min_sen_len, max_sen_len, avg_len


# Lazy: constructing AnnotationCorpusBuilder imports nltk (which drags in
# scipy + scikit-learn, ~80 MB RSS) and loads its corpora. Only the
# annotation-summary views use it.
corpus_builder = SimpleLazyObject(AnnotationCorpusBuilder)


def get_model_mode(model_name: str) -> str:
    """
    Determine the operational mode of a model.

    Args:
        model_name: The name of the model (e.g., 'whisper-1', 'gpt-4', 'elevenlabs/scribe_v1')

    Returns:
        str: One of 'chat', 'audio' (TTS), or 'stt'. Defaults to 'chat' if not found
            or if an error occurs.

    Examples:
        >>> get_model_mode('whisper-1')
        'stt'
        >>> get_model_mode('gpt-4')
        'chat'
        >>> get_model_mode('aura-2')
        'audio'
    """
    try:
        info = next(
            (m for m in AVAILABLE_MODELS if m.get("model_name") == model_name), None
        )
        return info.get("mode", "chat") if info else "chat"
    except Exception as e:
        logger.warning(f"Failed to determine model mode for {model_name}: {e}")
        return "chat"
