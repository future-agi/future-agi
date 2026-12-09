"""GatewayClient chat calls forward response_format for structured judge output."""

import json
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import httpx

from agentcc.services import delegated_calls
from agentcc.services.delegated_calls import Delegation
from agentcc.services.gateway_client import PLAYGROUND_PARAMS, GatewayClient

JUDGE_RESPONSE_FORMAT = {
    "type": "json_schema",
    "json_schema": {
        "name": "eval_result",
        "schema": {
            "type": "object",
            "properties": {
                "result": {"type": "string", "enum": ["Pass", "Fail"]},
                "explanation": {"type": "string"},
            },
            "required": ["result", "explanation"],
        },
        "strict": True,
    },
}

STRUCTURED_VERDICT = {"result": "Pass", "explanation": "Matches the rubric."}


def _mock_httpx_client(post_side_effect=None, stream_response=None):
    client_instance = MagicMock()
    client_instance.__enter__ = MagicMock(return_value=client_instance)
    client_instance.__exit__ = MagicMock(return_value=False)
    if post_side_effect is not None:
        client_instance.post.side_effect = post_side_effect
    if stream_response is not None:
        stream_cm = MagicMock()
        stream_cm.__enter__ = MagicMock(return_value=stream_response)
        stream_cm.__exit__ = MagicMock(return_value=False)
        client_instance.stream.return_value = stream_cm
    return client_instance


def _gateway_judge_reply(payload):
    """Return structured JSON only when the request asks for the judge schema."""
    if payload.get("response_format") == JUDGE_RESPONSE_FORMAT:
        content = json.dumps(STRUCTURED_VERDICT)
    else:
        content = "Looks good to me."
    return {
        "choices": [{"message": {"role": "assistant", "content": content}}],
    }


class TestGatewayClientResponseFormat:
    def test_playground_params_includes_response_format(self):
        assert "response_format" in PLAYGROUND_PARAMS

    def test_chat_body_forwards_response_format_from_params(self):
        body = GatewayClient.chat_body(
            prompt="Grade the answer.",
            model="openai/gpt-4o-mini",
            system_prompt="You are a judge.",
            params={
                "temperature": 0,
                "response_format": JUDGE_RESPONSE_FORMAT,
                "seed": 7,
            },
        )
        assert body == {
            "model": "openai/gpt-4o-mini",
            "messages": [
                {"role": "system", "content": "You are a judge."},
                {"role": "user", "content": "Grade the answer."},
            ],
            "temperature": 0,
            "response_format": JUDGE_RESPONSE_FORMAT,
        }
        empty_body = GatewayClient.chat_body(
            prompt="Grade the answer.",
            model="openai/gpt-4o-mini",
            params={"response_format": {}},
        )
        assert "response_format" not in empty_body

    def test_chat_body_forwards_explicit_response_format_argument(self):
        body = GatewayClient.chat_body(
            prompt="Grade the answer.",
            model="openai/gpt-4o-mini",
            response_format=JUDGE_RESPONSE_FORMAT,
        )
        assert body["response_format"] == JUDGE_RESPONSE_FORMAT

        override = {"type": "json_object"}
        overridden = GatewayClient.chat_body(
            prompt="Grade the answer.",
            model="openai/gpt-4o-mini",
            params={"response_format": JUDGE_RESPONSE_FORMAT},
            response_format=override,
        )
        assert overridden["response_format"] == override

        preserved = GatewayClient.chat_body(
            prompt="Grade the answer.",
            model="openai/gpt-4o-mini",
            params={"response_format": JUDGE_RESPONSE_FORMAT},
            response_format=None,
        )
        assert preserved["response_format"] == JUDGE_RESPONSE_FORMAT

        omitted = GatewayClient.chat_body(
            prompt="Grade the answer.",
            model="openai/gpt-4o-mini",
            response_format={},
        )
        assert "response_format" not in omitted

    @patch("agentcc.services.gateway_client.httpx.Client")
    def test_send_chat_completion_forwards_json_schema_for_judge_output(
        self, mock_client_cls
    ):
        sent = []

        def fake_post(url, **kwargs):
            body_arg = kwargs.get("json")
            sent.append((url, body_arg, kwargs.get("headers")))
            return httpx.Response(200, json=_gateway_judge_reply(body_arg or {}))

        mock_client_cls.return_value = _mock_httpx_client(post_side_effect=fake_post)

        client = GatewayClient("http://localhost:8080", "admin-token")
        status_code, body, _headers = client.send_chat_completion(
            prompt="Evaluate: 2 + 2 = 4",
            model="openai/gpt-4o-mini",
            api_key="sk-judge-test",
            system_prompt="Return a structured verdict.",
            params={"temperature": 0, "response_format": JUDGE_RESPONSE_FORMAT},
        )

        assert status_code == 200
        assert len(sent) == 1
        url, sent_body, _sent_headers = sent[0]
        assert url == "http://localhost:8080/v1/chat/completions"
        assert sent_body["response_format"] == JUDGE_RESPONSE_FORMAT
        verdict = json.loads(body["choices"][0]["message"]["content"])
        assert verdict == STRUCTURED_VERDICT

    @patch("agentcc.services.gateway_client.httpx.Client")
    def test_send_chat_completion_accepts_explicit_response_format_keyword(
        self, mock_client_cls
    ):
        sent = []

        def fake_post(url, **kwargs):
            body_arg = kwargs.get("json")
            sent.append(body_arg)
            return httpx.Response(200, json=_gateway_judge_reply(body_arg or {}))

        mock_client_cls.return_value = _mock_httpx_client(post_side_effect=fake_post)

        client = GatewayClient("http://localhost:8080", "admin-token")
        status_code, body, _headers = client.send_chat_completion(
            prompt="Evaluate: 2 + 2 = 4",
            model="openai/gpt-4o-mini",
            api_key="sk-judge-test",
            response_format=JUDGE_RESPONSE_FORMAT,
        )

        assert status_code == 200
        assert sent[0]["response_format"] == JUDGE_RESPONSE_FORMAT
        verdict = json.loads(body["choices"][0]["message"]["content"])
        assert verdict == STRUCTURED_VERDICT

    @patch("agentcc.services.gateway_client.httpx.Client")
    def test_stream_chat_completion_forwards_response_format(self, mock_client_cls):
        stream_resp = httpx.Response(200, headers={"content-type": "text/event-stream"})
        client_instance = _mock_httpx_client(stream_response=stream_resp)
        mock_client_cls.return_value = client_instance

        client = GatewayClient("http://localhost:8080", "admin-token")
        with client.stream_chat_completion(
            prompt="Evaluate: 2 + 2 = 4",
            model="openai/gpt-4o-mini",
            api_key="sk-judge-test",
            params={"response_format": JUDGE_RESPONSE_FORMAT},
        ) as resp:
            assert resp.status_code == 200

        first_body = client_instance.stream.call_args.kwargs["json"]
        assert first_body["response_format"] == JUDGE_RESPONSE_FORMAT
        assert first_body["stream"] is True

        with client.stream_chat_completion(
            prompt="Evaluate: 2 + 2 = 4",
            model="openai/gpt-4o-mini",
            api_key="sk-judge-test",
            response_format=JUDGE_RESPONSE_FORMAT,
        ) as resp:
            assert resp.status_code == 200

        second_body = client_instance.stream.call_args.kwargs["json"]
        assert second_body["response_format"] == JUDGE_RESPONSE_FORMAT

    def test_delegated_chat_completion_forwards_response_format_for_judge(self):
        sent_bodies = []

        @contextmanager
        def transport(url, raw, headers, deadline):
            headers()
            payload = json.loads(raw)
            sent_bodies.append((url, payload))
            yield httpx.Response(200, json=_gateway_judge_reply(payload))

        delegation = Delegation(
            "test_only_grant",
            {"org": "o", "workspace": "w", "user": "u", "id": "g", "kind": "chat"},
        )
        client = GatewayClient("http://gateway.test", admin_token="test_only")

        with (
            patch.object(delegated_calls, "current_kid", return_value="test_kid"),
            patch.object(
                delegated_calls, "sign_request", return_value="test_envelope"
            ),
            patch(
                "agentcc.services.delegated_http.bounded_response",
                side_effect=transport,
            ),
        ):
            status_code, body, _headers = client.send_delegated_chat_completion(
                delegation,
                prompt="Evaluate: 2 + 2 = 4",
                model="openai/gpt-4o-mini",
                params={"response_format": JUDGE_RESPONSE_FORMAT},
            )
            assert status_code == 200
            assert (
                sent_bodies[0][0]
                == "http://gateway.test/-/delegated/v1/chat/completions"
            )
            assert sent_bodies[0][1]["response_format"] == JUDGE_RESPONSE_FORMAT
            verdict = json.loads(body["choices"][0]["message"]["content"])
            assert verdict == STRUCTURED_VERDICT

            status_code, body, _headers = client.send_delegated_chat_completion(
                delegation,
                prompt="Evaluate: 2 + 2 = 4",
                model="openai/gpt-4o-mini",
                response_format=JUDGE_RESPONSE_FORMAT,
            )
            assert status_code == 200
            assert sent_bodies[1][1]["response_format"] == JUDGE_RESPONSE_FORMAT
            verdict = json.loads(body["choices"][0]["message"]["content"])
            assert verdict == STRUCTURED_VERDICT

    def test_delegated_stream_chat_completion_forwards_response_format(self):
        sent_bodies = []

        @contextmanager
        def transport(url, raw, headers, deadline):
            headers()
            sent_bodies.append(json.loads(raw))
            yield httpx.Response(200, headers={"content-type": "text/event-stream"})

        delegation = Delegation(
            "test_only_grant",
            {"org": "o", "workspace": "w", "user": "u", "id": "g", "kind": "chat"},
        )
        client = GatewayClient("http://gateway.test", admin_token="test_only")

        with (
            patch.object(delegated_calls, "current_kid", return_value="test_kid"),
            patch.object(
                delegated_calls, "sign_request", return_value="test_envelope"
            ),
            patch(
                "agentcc.services.delegated_http.bounded_response",
                side_effect=transport,
            ),
        ):
            with client.stream_delegated_chat_completion(
                delegation,
                prompt="Evaluate: 2 + 2 = 4",
                model="openai/gpt-4o-mini",
                response_format=JUDGE_RESPONSE_FORMAT,
            ) as resp:
                assert resp.status_code == 200

        assert sent_bodies[0]["response_format"] == JUDGE_RESPONSE_FORMAT
        assert sent_bodies[0]["stream"] is True
