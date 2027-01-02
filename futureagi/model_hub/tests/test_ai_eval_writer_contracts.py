import re
import uuid
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status

from agent_playground.templates.code_execution import (
    CODE_LANGUAGE_LABELS,
    CODE_LANGUAGES,
    CODE_NODE_DISABLED_MESSAGE,
    MAX_CODE_CHARS,
)
from model_hub.services.ai_eval_writer_service import (
    CODE_SYSTEM_PROMPT,
    MAX_INPUT_VARIABLES,
    generate_eval_prompt,
)

URL = "/model-hub/ai-eval-writer/"


def _assert_field_error(response, field_name):
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert field_name in response.json()["details"]


def _patch_llm(content):
    """Patch the in-house LLM wrapper so _get_completion_content returns `content`.

    The service routes through agentic_eval.core.llm.llm.LLM (the Agentcc
    gateway wrapper), not litellm directly — so the mock targets the wrapper.
    """
    return patch(
        "agentic_eval.core.llm.llm.LLM",
        return_value=MagicMock(_get_completion_content=MagicMock(return_value=content)),
    )


def _sent_messages(llm_cls):
    """The messages the service sent through a `_patch_llm` mock."""
    return llm_cls.return_value._get_completion_content.call_args.kwargs["messages"]


@pytest.mark.django_db
class TestAIEvalWriterContracts:
    def test_rejects_unknown_request_fields(self, auth_client):
        response = auth_client.post(
            URL,
            {
                "description": "Check whether the response is helpful",
                "output_format": "prompt",
                "outputFormat": "legacy camel alias",
            },
            format="json",
        )

        _assert_field_error(response, "outputFormat")

    def test_rejects_invalid_output_format_before_model_call(self, auth_client):
        response = auth_client.post(
            URL,
            {
                "description": "Check whether the response is helpful",
                "output_format": "json",
            },
            format="json",
        )

        _assert_field_error(response, "output_format")


@pytest.mark.django_db
class TestAIEvalWriterGeneration:
    """Behavior of the generation path (litellm mocked — no network)."""

    def test_test_data_format_returns_parsed_object(self, auth_client):
        # test_data is parsed backend-side and returned under a typed
        # `test_data` object key — not a raw string under `prompt`.
        with _patch_llm('{"output": "Revenue grew 40%.", "context": "Flat YoY."}'):
            response = auth_client.post(
                URL,
                {
                    "description": "Generate a failing case for variables: output, context",
                    "output_format": "test_data",
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["test_data"] == {
            "output": "Revenue grew 40%.",
            "context": "Flat YoY.",
        }
        assert result.get("prompt") is None  # not under the misleading key

    def test_messages_format_returns_parsed_array(self, auth_client):
        # messages is parsed backend-side and returned as a typed `messages`
        # array (the frontend no longer JSON.parses a string).
        msgs = '[{"role": "system", "content": "Judge politeness."}, {"role": "user", "content": "{{output}}"}]'
        with _patch_llm(msgs) as llm_cls:
            response = auth_client.post(
                URL,
                {"description": "judge politeness", "output_format": "messages"},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        assert llm_cls.call_args.kwargs["max_tokens"] == 1500
        result = response.json()["result"]
        assert result["messages"] == [
            {"role": "system", "content": "Judge politeness."},
            {"role": "user", "content": "{{output}}"},
        ]

    def test_strips_markdown_fence_then_parses(self, auth_client):
        fenced = '```json\n{"output": "x", "context": "y"}\n```'
        with _patch_llm(fenced):
            response = auth_client.post(
                URL,
                {"description": "test data please", "output_format": "test_data"},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["test_data"] == {"output": "x", "context": "y"}

    def test_an_openai_key_is_enough(self, auth_client, monkeypatch):
        """A self-hosted install without Bedrock has no name for the first
        model. The model library refuses that before any request, and the
        OpenAI fallback model writes the prompt."""
        import litellm

        from agentic_eval.core.utils.model_config import ModelConfigs

        monkeypatch.setenv("OPENAI_API_KEY", "sk-test-placeholder")
        monkeypatch.setattr(
            ModelConfigs,
            "HAIKU_4_5_BEDROCK_ARN",
            replace(ModelConfigs.HAIKU_4_5_BEDROCK_ARN, model_name=""),
        )
        complete = litellm.completion
        asked = []

        def completion(**kwargs):
            asked.append(kwargs["model"])
            if kwargs["model"] == "":
                return complete(**kwargs)
            if kwargs["model"] != ModelConfigs.OPENAI_GPT_5_1.model_name:
                raise litellm.AuthenticationError(
                    message="no credentials",
                    model=kwargs["model"],
                    llm_provider="vertex_ai",
                )
            return litellm.ModelResponse(
                choices=[{"message": {"content": "Check that {{output}} is polite."}}],
                usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            )

        monkeypatch.setattr("agentic_eval.core.llm.llm.litellm.completion", completion)

        response = auth_client.post(
            URL, {"description": "check that the answer is polite"}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["result"]["prompt"] == "Check that {{output}} is polite."
        assert asked[0] == "" and len(asked) == 3

    def test_malformed_model_json_surfaces_as_5xx(self, auth_client):
        # The model returned non-JSON for a format that requires it — a model
        # failure, so 5xx, not a 200 with a broken payload.
        with _patch_llm("not json at all"):
            response = auth_client.post(
                URL,
                {"description": "test data please", "output_format": "test_data"},
                format="json",
            )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR

    def test_prompt_format_still_works(self, auth_client, settings):
        # Regression guard for the pre-existing default format after adding the
        # new branch; it does not depend on the code-node flag.
        settings.AGENT_PLAYGROUND_CODE_NODE_ENABLED = False
        generated = (
            "You are an expert evaluator. Check {{output}} against {{ground_truth}}."
        )
        with _patch_llm(generated) as llm_cls:
            response = auth_client.post(
                URL,
                {"description": "check factual accuracy"},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["prompt"] == generated
        assert llm_cls.call_args.kwargs["max_tokens"] == 1000
        assert _sent_messages(llm_cls)[1]["content"] == "check factual accuracy"

    @pytest.mark.parametrize("contents", [[], [None], [""]])
    def test_empty_upstream_is_not_a_bad_request(self, auth_client, contents):
        from agentic_eval.core.llm.llm import LLM
        from agentic_eval.core.utils.model_config import ModelConfigs

        choices = [
            SimpleNamespace(message=SimpleNamespace(content=t)) for t in contents
        ]
        upstream = SimpleNamespace(choices=choices)
        expected_model = "test-bedrock-model"
        with (
            patch.object(
                ModelConfigs,
                "HAIKU_4_5_BEDROCK_ARN",
                replace(ModelConfigs.HAIKU_4_5_BEDROCK_ARN, model_name=expected_model),
            ),
            patch.object(LLM, "_init_client"),  # no optional gateway client
            patch(
                "agentic_eval.core.llm.llm.litellm.completion", return_value=upstream
            ) as create,
            patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
            patch("agentic_eval.core.llm.llm.log_to_clickhouse"),
        ):
            response = auth_client.post(
                "/model-hub/ai-eval-writer/",
                {"description": "Check factual accuracy", "output_format": "prompt"},
                format="json",
            )
        assert create.call_args_list[0].kwargs["model"] == expected_model
        if choices:
            create.assert_called_once()
        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR

    def test_llm_failure_surfaces_as_5xx(self, auth_client):
        # An upstream model/gateway failure is not the client's fault: it must
        # surface as 5xx (not 400, not a swallowed 200) so monitoring can tell
        # "model is down" from "bad input".
        failing_llm = MagicMock(
            _get_completion_content=MagicMock(side_effect=RuntimeError("model down"))
        )
        with patch("agentic_eval.core.llm.llm.LLM", return_value=failing_llm):
            response = auth_client.post(
                URL,
                {"description": "anything", "output_format": "test_data"},
                format="json",
            )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR


@pytest.mark.django_db
class TestAIEvalWriterCodeFormat:
    @pytest.fixture(autouse=True)
    def _code_on(self, settings):
        settings.AGENT_PLAYGROUND_CODE_NODE_ENABLED = True
        settings.AGENT_PLAYGROUND_CODE_NODE_ORG_IDS = frozenset({"*"})

    def test_code_format_returns_code_without_fence(self, auth_client):
        with _patch_llm(
            "```python\ndef main(**inputs):\n    return inputs.get('a')\n```"
        ):
            response = auth_client.post(
                URL,
                {
                    "description": "return a",
                    "output_format": "code",
                    "language": "python",
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["code"] == "def main(**inputs):\n    return inputs.get('a')"
        assert result.get("prompt") is None

    def test_code_format_builds_prompt_server_side(self, auth_client):
        with _patch_llm("function main(inputs) { return 1; }") as llm_cls:
            response = auth_client.post(
                URL,
                {
                    "description": "add one",
                    "output_format": "code",
                    "language": "javascript",
                    "input_variables": {"Node1.response": {"n": 1}, "q": "hi"},
                    "current_code": "function main(inputs) { return 0; }",
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        assert llm_cls.call_args.kwargs["max_tokens"] == 2000
        messages = _sent_messages(llm_cls)
        assert messages[0] == {"role": "system", "content": CODE_SYSTEM_PROMPT}
        assert messages[1]["content"] == (
            "Language: JavaScript\n"
            "Input variables (name: sample value as JSON):\n"
            '- Node1.response: {"n": 1}\n'
            '- q: "hi"\n'
            "Current code:\n"
            "function main(inputs) { return 0; }\n"
            "Request:\n"
            "add one"
        )

    def test_code_format_without_inputs_or_current_code(self, auth_client):
        with _patch_llm("def main(**inputs):\n    return 'hi'") as llm_cls:
            response = auth_client.post(
                URL,
                {
                    "description": "say hi",
                    "output_format": "code",
                    "language": "python",
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        messages = _sent_messages(llm_cls)
        assert messages[1]["content"] == (
            "Language: Python\n"
            "Input variables (name: sample value as JSON):\n"
            "- (none)\n"
            "Request:\n"
            "say hi"
        )

    def test_code_format_requires_language(self, auth_client):
        with _patch_llm("") as llm_cls:
            response = auth_client.post(
                URL,
                {"description": "x", "output_format": "code"},
                format="json",
            )

        _assert_field_error(response, "language")
        llm_cls.assert_not_called()

    def test_code_format_rejects_unknown_language(self, auth_client):
        response = auth_client.post(
            URL,
            {
                "description": "x",
                "output_format": "code",
                "language": "typescript",
            },
            format="json",
        )

        _assert_field_error(response, "language")

    @pytest.mark.parametrize(
        ("extra_body", "expected_field"),
        [
            ({"output_format": "prompt", "language": "python"}, "language"),
            ({"language": "python"}, "language"),
            ({"output_format": "test_data", "current_code": "x"}, "current_code"),
            (
                {"output_format": "messages", "input_variables": {"a": 1}},
                "input_variables",
            ),
        ],
    )
    def test_code_fields_rejected_for_other_formats(
        self, auth_client, extra_body, expected_field
    ):
        response = auth_client.post(
            URL,
            {"description": "x", **extra_body},
            format="json",
        )

        _assert_field_error(response, expected_field)

    def test_too_many_input_variables_rejected(self, auth_client):
        response = auth_client.post(
            URL,
            {
                "description": "x",
                "output_format": "code",
                "language": "python",
                "input_variables": {f"v{i}": i for i in range(MAX_INPUT_VARIABLES + 1)},
            },
            format="json",
        )

        _assert_field_error(response, "input_variables")

    def test_current_code_too_long_rejected(self, auth_client):
        response = auth_client.post(
            URL,
            {
                "description": "x",
                "output_format": "code",
                "language": "python",
                "current_code": "x" * (MAX_CODE_CHARS + 1),
            },
            format="json",
        )

        _assert_field_error(response, "current_code")

    def test_long_sample_value_is_truncated(self, auth_client):
        with _patch_llm("def main(**inputs):\n    return None") as llm_cls:
            response = auth_client.post(
                URL,
                {
                    "description": "x",
                    "output_format": "code",
                    "language": "python",
                    "input_variables": {"big": "y" * 5000},
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        user_content = _sent_messages(llm_cls)[1]["content"]
        assert " ...(truncated)" in user_content
        assert "y" * 2500 not in user_content

    def test_sample_values_of_any_json_type_are_accepted(self, auth_client):
        with _patch_llm("def main(**inputs):\n    pass") as llm_cls:
            response = auth_client.post(
                URL,
                {
                    "description": "x",
                    "output_format": "code",
                    "language": "python",
                    "input_variables": {"a": None, "b": [1, {"c": True}]},
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        user_content = _sent_messages(llm_cls)[1]["content"]
        assert '- a: null\n- b: [1, {"c": true}]\n' in user_content

    @pytest.mark.parametrize("model_output", ["", "```\n```"])
    def test_blank_model_code_is_5xx(self, auth_client, model_output):
        with _patch_llm(model_output):
            response = auth_client.post(
                URL,
                {
                    "description": "x",
                    "output_format": "code",
                    "language": "python",
                },
                format="json",
            )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert "Model returned no code" in response.json()["message"]

    def test_code_format_disabled_when_flag_off(self, auth_client, settings):
        settings.AGENT_PLAYGROUND_CODE_NODE_ENABLED = False
        with _patch_llm("") as llm_cls:
            response = auth_client.post(
                URL,
                {
                    "description": "x",
                    "output_format": "code",
                    "language": "python",
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["message"] == CODE_NODE_DISABLED_MESSAGE
        llm_cls.assert_not_called()


@pytest.mark.django_db
def test_code_format_refused_for_an_organization_not_enabled(auth_client, settings):
    settings.AGENT_PLAYGROUND_CODE_NODE_ENABLED = True
    settings.AGENT_PLAYGROUND_CODE_NODE_ORG_IDS = frozenset({str(uuid.uuid4())})
    with _patch_llm("x = 1") as llm_cls:
        response = auth_client.post(
            URL,
            {"description": "x", "output_format": "code", "language": "python"},
            format="json",
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["message"] == CODE_NODE_DISABLED_MESSAGE
    llm_cls.assert_not_called()


def test_service_refuses_code_without_an_organization(settings):
    settings.AGENT_PLAYGROUND_CODE_NODE_ENABLED = True
    settings.AGENT_PLAYGROUND_CODE_NODE_ORG_IDS = frozenset({"*"})
    with _patch_llm("x = 1") as llm_cls:
        with pytest.raises(ValueError, match=re.escape(CODE_NODE_DISABLED_MESSAGE)):
            generate_eval_prompt(
                description="x", output_format="code", language="python"
            )
    llm_cls.assert_not_called()


def test_service_rejects_code_without_language(settings):
    settings.AGENT_PLAYGROUND_CODE_NODE_ENABLED = True
    settings.AGENT_PLAYGROUND_CODE_NODE_ORG_IDS = frozenset({"*"})
    with _patch_llm("") as llm_cls:
        with pytest.raises(ValueError, match="Invalid language"):
            generate_eval_prompt(
                description="x", output_format="code", organization="org-a"
            )
        with pytest.raises(ValueError, match="Invalid language"):
            generate_eval_prompt(
                description="x",
                output_format="code",
                language="ruby",
                organization="org-a",
            )
    llm_cls.assert_not_called()


def test_service_rejects_code_when_disabled(settings):
    settings.AGENT_PLAYGROUND_CODE_NODE_ENABLED = False
    with _patch_llm("") as llm_cls:
        with pytest.raises(ValueError, match=re.escape(CODE_NODE_DISABLED_MESSAGE)):
            generate_eval_prompt(
                description="x",
                output_format="code",
                language="python",
                organization="org-a",
            )
    llm_cls.assert_not_called()


@pytest.mark.parametrize("language", CODE_LANGUAGES)
def test_every_code_language_builds_a_request(settings, language):
    settings.AGENT_PLAYGROUND_CODE_NODE_ENABLED = True
    settings.AGENT_PLAYGROUND_CODE_NODE_ORG_IDS = frozenset({"*"})
    with _patch_llm("x = 1") as llm_cls:
        result = generate_eval_prompt(
            description="x",
            output_format="code",
            language=language,
            organization="org-a",
        )

    assert result == {"code": "x = 1"}
    assert _sent_messages(llm_cls)[1]["content"].startswith(
        f"Language: {CODE_LANGUAGE_LABELS[language]}\n"
    )
