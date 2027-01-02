import json
import time

from openai import OpenAI
from retrying import retry

import structlog
from agentic_eval.core.llm.completion_result import (
    EmptyCompletionError,
    is_blank,
    require_choice,
)
from agentic_eval.core.llm.judge_text_sanitizer import sanitize_judge_messages

logger = structlog.get_logger(__name__)
from agentic_eval.core_evals.fi_utils.fi_model import Model
from agentic_eval.core_evals.fi_utils.json import JsonHelper
from agentic_eval.core_evals.fi_utils.token_count_helper import calculate_total_cost
from agentic_eval.core_evals.llm_services.abstract_llm import AbstractLlmService

DEFAULT_TEMPERATURE = 0.0
retry_chat = retry(
    stop_max_attempt_number=3,
    wait_fixed=2000,
    retry_on_exception=lambda exc: not isinstance(exc, ValueError),
)


class OpenAiService(AbstractLlmService):
    _instance = None

    # def __new__(cls):
    #     if not cls._instance:
    #         cls._instance = super(OpenAiService, cls).__new__(cls)
    #     return cls._instance

    def __init__(self, openai_api_key):
        # openai_api_key = OpenAiApiKey.get_key()
        # if openai_api_key is None:
        #     raise NoOpenAiApiKeyException()
        self.openai = OpenAI(api_key=openai_api_key)

    def embeddings(self, text: str, model: str) -> list:  # type: ignore[override]
        """
        Fetches response from OpenAI's Embeddings API.
        """
        try:
            response = self.openai.embeddings.create(
                model=model, input=text, encoding_format="float"
            )
            return response.data[0].embedding
        except Exception as e:
            logger.error(f"Error in Embeddings: {e}")
            raise e

    @retry_chat
    def chat_completion(self, messages, model, **kwargs) -> str:
        """
        Fetches response from OpenAI's ChatCompletion API.
        """
        if "temperature" not in kwargs:
            kwargs["temperature"] = DEFAULT_TEMPERATURE
        try:
            start_time = time.time()
            response = self.openai.chat.completions.create(
                model=model,
                messages=sanitize_judge_messages(messages, say_what=True),
                **kwargs,
            )
            require_choice(response, allow_tools=bool(kwargs.get("tools")))
            end_time = time.time()
            completion_time = (end_time - start_time) * 1000
            usage = getattr(response, "usage", None)
            if usage is None:
                raise ValueError("OpenAI chat_completion returned no usage")
            metadata = {
                "usage": {
                    "completion_tokens": usage.completion_tokens,
                    "prompt_tokens": usage.prompt_tokens,
                    "total_tokens": usage.total_tokens,
                },
                "cost": calculate_total_cost(model, dict(usage)),
                "response_time": completion_time,
            }
            if response.choices[0].finish_reason == "tool_calls":
                tool_calls = [
                    call.model_dump() for call in response.choices[0].message.tool_calls
                ]
                tool_calls_data = [
                    {
                        "arguments": call["function"]["arguments"],
                        "name": call["function"]["name"],
                    }
                    for call in tool_calls
                ]
                return {"value": json.dumps(tool_calls_data), "metadata": metadata}
            else:
                prompt_response = response.choices[0].message.content

                if is_blank(prompt_response):
                    if response.choices[0].message.tool_calls:
                        tool_calls = [
                            call.model_dump()
                            for call in response.choices[0].message.tool_calls
                        ]
                        tool_calls_data = [
                            {
                                "arguments": call["function"]["arguments"],
                                "name": call["function"]["name"],
                            }
                            for call in tool_calls
                        ]
                        return {
                            "value": json.dumps(tool_calls_data),
                            "metadata": metadata,
                        }
                    raise EmptyCompletionError()
                return {"value": prompt_response, "metadata": metadata}
        except Exception as e:
            logger.error(f"Error in ChatCompletion: {e}")
            raise e

    # @retry(stop_max_attempt_number=3, wait_fixed=2000)
    def log_probs(
        self,
        messages: list[dict[str, str]],
        model: str = "gpt-4",
        max_tokens=512,
        temperature=0,
        stop=None,
        seed=123,
        tools=None,
        logprobs=None,
        top_logprobs=None,
    ) -> str:
        params = {
            "model": model,
            "messages": sanitize_judge_messages(messages, say_what=True),
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stop": stop,
            "seed": seed,
            "logprobs": logprobs,
            "top_logprobs": top_logprobs,
        }
        if tools:
            params["tools"] = tools

        response = self.openai.chat.completions.create(**params)

        choice = require_choice(response)
        choice_logprobs = getattr(choice, "logprobs", None)
        content = getattr(choice_logprobs, "content", None)
        if content is None:
            raise ValueError("OpenAI log_probs returned no logprobs content")

        top_1_raw_logprobs = [token.logprob for token in content]

        return top_1_raw_logprobs

    @retry_chat
    def chat_completion_json(self, messages, model, **kwargs) -> str:
        """
        Fetches response from OpenAI's ChatCompletion API using JSON mode.
        """
        if "temperature" not in kwargs:
            kwargs["temperature"] = DEFAULT_TEMPERATURE
        try:
            response = self.openai.chat.completions.create(
                model=model,
                messages=sanitize_judge_messages(messages, say_what=True),
                response_format={"type": "json_object"},
                **kwargs,
            )
            return require_choice(response).message.content
        except Exception as e:
            logger.error(f"Error in ChatCompletion: {e}")
            raise e

    def json_completion(self, messages, model, **kwargs):
        """
        Fetches response from OpenAI's ChatCompletion API using JSON mode.
        """
        completion_response = None
        if "temperature" not in kwargs:
            kwargs["temperature"] = DEFAULT_TEMPERATURE
        try:
            if Model.supports_json_mode(model):
                chat_completion_response = self.chat_completion(
                    model=model,
                    messages=messages,
                    **kwargs,
                )
            else:
                chat_completion_response = self.chat_completion(
                    model=model,
                    messages=messages,
                    **kwargs,
                )
            completion_response = chat_completion_response["value"]
            # Extract JSON object from LLM response
            response = JsonHelper.extract_json_from_text(completion_response)

            response["metadata"] = chat_completion_response.get("metadata")
            return response

        except EmptyCompletionError:
            raise
        except Exception as e:
            logger.error(f"Error in ChatCompletion: {e}")
            raise ValueError(
                f"Failed to parse response from LLM, Response data format is not valid -REASON: {completion_response}"
            ) from e
