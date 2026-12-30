"""Unit tests for OpenRouter BYOK credential testing against /api/v1/key."""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests as http_requests
from rest_framework.test import APIRequestFactory
from structlog.testing import capture_logs

from agentcc.views.provider_credential import (
    AgentccProviderCredentialViewSet,
    _openrouter_key_url,
)
from integrations.services.credentials import CredentialManager

TEST_KEY = "sk-or-v1-" + "AbCdEf1234567890" + "XyZaBc"


def _make_stub_cred(
    *,
    provider_name: str = "openrouter",
    base_url: str = "https://openrouter.ai/api",
    api_format: str = "openai",
    api_key: str = TEST_KEY,
    extra_config: dict[str, str] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        pk=42,
        provider_name=provider_name,
        base_url=base_url,
        api_format=api_format,
        encrypted_credentials=CredentialManager.encrypt({"api_key": api_key}),
        extra_config=extra_config
        if extra_config is not None
        else {"api_path_prefix": "/v1"},
    )


def _call_test_action(cred: SimpleNamespace):
    factory = APIRequestFactory()
    raw_request = factory.post(
        f"/agentcc/provider-credentials/{cred.pk}/test/",
        {},
        format="json",
    )
    view = AgentccProviderCredentialViewSet()
    view.action = "test"
    view.action_map = {"post": "test"}
    view.format_kwarg = None
    request = view.initialize_request(raw_request)
    view.request = request
    with patch.object(view, "get_object", return_value=cred):
        return view.test(request, pk=cred.pk)


def test_openrouter_test_connected_on_200_key_probe():
    cred = _make_stub_cred()
    session = MagicMock()
    ok_response = MagicMock(status_code=200)
    ok_response.raise_for_status.return_value = None
    session.get.return_value = ok_response

    with (
        patch("agentcc.views.provider_credential.ensure_public_http_url"),
        patch(
            "agentcc.views.provider_credential.build_ssrf_safe_session",
            return_value=session,
        ),
        capture_logs() as logs,
    ):
        response = _call_test_action(cred)

    assert response.status_code == 200
    assert response.data["result"] == {
        "outcome": "connected",
        "message": "Connected.",
        "code": None,
    }
    session.get.assert_called_once_with(
        "https://openrouter.ai/api/v1/key",
        headers={"Authorization": f"Bearer {TEST_KEY}"},
        timeout=(3.05, 15),
        allow_redirects=False,
    )
    assert TEST_KEY not in json.dumps(response.data)
    assert TEST_KEY not in json.dumps(logs)


def test_openrouter_test_refused_on_401_without_logging_key():
    cred = _make_stub_cred()
    session = MagicMock()
    bad_response = http_requests.Response()
    bad_response.status_code = 401
    session.get.return_value = MagicMock(status_code=401)
    session.get.return_value.raise_for_status.side_effect = http_requests.HTTPError(
        f"401 Unauthorized for {TEST_KEY}", response=bad_response
    )

    with (
        patch("agentcc.views.provider_credential.ensure_public_http_url"),
        patch(
            "agentcc.views.provider_credential.build_ssrf_safe_session",
            return_value=session,
        ),
        capture_logs() as logs,
    ):
        response = _call_test_action(cred)

    assert response.status_code == 200
    assert response.data["result"]["outcome"] == "refused"
    assert response.data["result"]["code"] == "provider_authentication_failed"
    session.get.assert_called_once_with(
        "https://openrouter.ai/api/v1/key",
        headers={"Authorization": f"Bearer {TEST_KEY}"},
        timeout=(3.05, 15),
        allow_redirects=False,
    )
    assert TEST_KEY not in json.dumps(response.data)
    assert TEST_KEY not in json.dumps(logs)


def test_openrouter_test_refuses_redirects():
    cred = _make_stub_cred()
    session = MagicMock()
    session.get.return_value = MagicMock(status_code=302)

    with (
        patch("agentcc.views.provider_credential.ensure_public_http_url"),
        patch(
            "agentcc.views.provider_credential.build_ssrf_safe_session",
            return_value=session,
        ),
    ):
        response = _call_test_action(cred)

    assert response.status_code == 400
    assert response.data["code"] == "PROVIDER_REDIRECT_REFUSED"


@pytest.mark.parametrize(
    "base_url,api_path_prefix",
    [
        ("", None),
        ("https://openrouter.ai", None),
        ("https://openrouter.ai/", "/v1"),
        ("https://openrouter.ai/api", "/v1"),
        ("https://openrouter.ai/api", None),
        ("https://openrouter.ai/api/v1", "/v1"),
        ("https://openrouter.ai/api/v1/", None),
        ("https://openrouter.ai/api", "/v2"),
        ("https://openrouter.ai/api", ""),
        ("https://openrouter.ai/api/alpha", "/alpha"),
    ],
)
def test_openrouter_key_url_normalizes_base_variants(
    base_url: str, api_path_prefix: str | None
):
    assert (
        _openrouter_key_url(base_url, api_path_prefix)
        == "https://openrouter.ai/api/v1/key"
    )


def test_custom_named_openrouter_host_uses_key_probe():
    cred = _make_stub_cred(
        provider_name="openrouter-prod",
        base_url="https://openrouter.ai/api/v1",
        extra_config={},
    )
    session = MagicMock()
    ok_response = MagicMock(status_code=200)
    ok_response.raise_for_status.return_value = None
    session.get.return_value = ok_response

    with (
        patch("agentcc.views.provider_credential.ensure_public_http_url"),
        patch(
            "agentcc.views.provider_credential.build_ssrf_safe_session",
            return_value=session,
        ),
    ):
        response = _call_test_action(cred)

    assert response.status_code == 200
    assert response.data["result"]["outcome"] == "connected"
    assert session.get.call_args.args[0] == "https://openrouter.ai/api/v1/key"


def test_non_openrouter_provider_still_uses_model_listing_probe():
    cred = _make_stub_cred(
        provider_name="openai",
        base_url="https://api.openai.com/v1",
        extra_config={},
    )
    with patch.object(
        AgentccProviderCredentialViewSet,
        "_fetch_models_from_provider",
        return_value=["gpt-4o"],
    ) as fetch_mock:
        response = _call_test_action(cred)

    assert response.status_code == 200
    assert response.data["result"]["outcome"] == "connected"
    fetch_mock.assert_called_once()


@pytest.mark.parametrize(
    "base_url,api_path_prefix,expected_url",
    [
        (
            "https://openrouter.ai/api",
            "/v2",
            "https://openrouter.ai/api/v1/key",
        ),
        (
            "https://openrouter.ai/api/beta",
            "/beta",
            "https://openrouter.ai/api/v1/key",
        ),
    ],
)
def test_openrouter_test_probes_fixed_key_path_with_non_default_prefix(
    base_url: str, api_path_prefix: str, expected_url: str
):
    cred = _make_stub_cred(
        base_url=base_url,
        extra_config={"api_path_prefix": api_path_prefix},
    )
    session = MagicMock()
    ok_response = MagicMock(status_code=200)
    ok_response.raise_for_status.return_value = None
    session.get.return_value = ok_response

    with (
        patch("agentcc.views.provider_credential.ensure_public_http_url") as ssrf_check,
        patch(
            "agentcc.views.provider_credential.build_ssrf_safe_session",
            return_value=session,
        ),
        capture_logs() as logs,
    ):
        response = _call_test_action(cred)

    assert response.status_code == 200
    assert response.data["result"] == {
        "outcome": "connected",
        "message": "Connected.",
        "code": None,
    }
    ssrf_check.assert_called_once()
    session.get.assert_called_once_with(
        expected_url,
        headers={"Authorization": f"Bearer {TEST_KEY}"},
        timeout=(3.05, 15),
        allow_redirects=False,
    )
    assert TEST_KEY not in json.dumps(response.data)
    assert TEST_KEY not in json.dumps(logs)


def _call_fetch_models(
    body: dict[str, str], session: MagicMock, organization: object = None
):
    raw_request = APIRequestFactory().post(
        "/agentcc/provider-credentials/fetch_models/", body, format="json"
    )
    view = AgentccProviderCredentialViewSet()
    view.action = "fetch_models"
    view.action_map = {"post": "fetch_models"}
    view.format_kwarg = None
    request = view.initialize_request(raw_request)
    request.organization = organization
    view.request = request
    with (
        patch("agentcc.views.provider_credential.ensure_public_http_url"),
        patch(
            "agentcc.views.provider_credential.build_ssrf_safe_session",
            return_value=session,
        ),
    ):
        return view.fetch_models(request)


def _saved_row(cred: SimpleNamespace):
    cred.models_list = []
    rows = MagicMock()
    rows.filter.return_value.first.return_value = cred
    return patch.object(
        AgentccProviderCredentialViewSet, "get_queryset", return_value=rows
    )


def _openrouter_session(key_status: int | Exception) -> MagicMock:
    """OpenRouter's public model list, and its answer about the key itself."""

    def get(url, **_kwargs):
        if url.endswith("/api/v1/key"):
            if isinstance(key_status, Exception):
                raise key_status
            answer = MagicMock(status_code=key_status)
            if key_status >= 400:
                raw = http_requests.Response()
                raw.status_code = key_status
                answer.raise_for_status.side_effect = http_requests.HTTPError(
                    f"{key_status} for {TEST_KEY}", response=raw
                )
            return answer
        listing = MagicMock(status_code=200)
        listing.raise_for_status.return_value = None
        listing.json.return_value = {"data": [{"id": "openai/gpt-4o-mini"}]}
        return listing

    session = MagicMock()
    session.get.side_effect = get
    return session


_RAW_OPENROUTER_LOOKUP = {
    "api_key": TEST_KEY,
    "base_url": "https://openrouter.ai/api",
    "api_format": "openai",
    "api_path_prefix": "/v1",
}


@pytest.mark.parametrize("status", [401, 403])
def test_a_typed_key_openrouter_rejects_lists_no_models(status):
    with capture_logs() as logs:
        response = _call_fetch_models(
            _RAW_OPENROUTER_LOOKUP, _openrouter_session(status)
        )

    assert response.status_code == 502
    assert response.data["code"] == "provider_auth_rejected"
    assert TEST_KEY not in json.dumps(response.data)
    assert TEST_KEY not in json.dumps(logs)


@pytest.mark.parametrize(
    "answer",
    [200, 302, 404, 500, http_requests.ConnectTimeout("no answer")],
    ids=["accepted", "redirect", "not-found", "server-error", "timeout"],
)
def test_a_typed_openrouter_key_with_no_refusal_still_lists_models(answer):
    response = _call_fetch_models(_RAW_OPENROUTER_LOOKUP, _openrouter_session(answer))

    assert response.status_code == 200
    assert response.data["result"] == {"models": ["openai/gpt-4o-mini"]}


def test_an_own_address_named_openrouter_is_not_asked_about_the_key():
    """Another server may answer an unknown path with 401 for a key that works."""
    session = _openrouter_session(401)
    with _saved_row(_make_stub_cred(base_url="https://llm.example.com/team")):
        response = _call_fetch_models(
            {
                **_RAW_OPENROUTER_LOOKUP,
                "provider_name": "openrouter",
                "base_url": "https://llm.example.com/team",
            },
            session,
            organization=MagicMock(pk=1),
        )

    assert response.status_code == 200
    assert response.data["result"] == {"models": ["openai/gpt-4o-mini"]}
    assert [call.args[0] for call in session.get.call_args_list] == [
        "https://llm.example.com/team/v1/models"
    ]


def test_the_connection_test_of_an_own_address_named_openrouter_lists_its_models():
    session = _openrouter_session(401)
    cred = _make_stub_cred(base_url="https://llm.example.com/team")
    with (
        patch("agentcc.views.provider_credential.ensure_public_http_url"),
        patch(
            "agentcc.views.provider_credential.build_ssrf_safe_session",
            return_value=session,
        ),
    ):
        response = _call_test_action(cred)

    assert response.data["result"]["outcome"] == "connected"
    assert [call.args[0] for call in session.get.call_args_list] == [
        "https://llm.example.com/team/v1/models"
    ]


def test_a_saved_key_is_not_checked_when_its_own_models_are_listed():
    session = _openrouter_session(401)
    with (
        _saved_row(_make_stub_cred()),
        patch("agentcc.views.provider_credential.record_discovery_result"),
    ):
        response = _call_fetch_models(
            {"provider_name": "openrouter"}, session, organization=MagicMock(pk=1)
        )

    assert response.status_code == 200
    assert response.data["result"] == {"models": ["openai/gpt-4o-mini"]}
    assert [call.args[0] for call in session.get.call_args_list] == [
        "https://openrouter.ai/api/v1/models"
    ]


_RAW_HUGGING_FACE_LOOKUP = {
    "api_key": TEST_KEY,
    "base_url": "https://router.huggingface.co",
    "api_format": "openai",
    "api_path_prefix": "/v1",
}


_PLAIN_GET = "agentcc.views.provider_credential.http_requests.get"


def _key_check_answer(answer: int | Exception):
    """The provider's answer about the key itself, at its fixed address."""
    if isinstance(answer, Exception):
        return patch(_PLAIN_GET, side_effect=answer)
    raw = http_requests.Response()
    raw.status_code = answer
    return patch(_PLAIN_GET, return_value=raw)


def test_a_typed_key_hugging_face_rejects_lists_no_models():
    session = _openrouter_session(200)
    with capture_logs() as logs, _key_check_answer(401) as asked:
        response = _call_fetch_models(_RAW_HUGGING_FACE_LOOKUP, session)

    assert response.status_code == 502
    assert response.data["code"] == "provider_auth_rejected"
    assert asked.call_args.args == ("https://huggingface.co/api/whoami-v2",)
    assert asked.call_args.kwargs["allow_redirects"] is False
    session.get.assert_not_called()
    assert TEST_KEY not in json.dumps(response.data)
    assert TEST_KEY not in json.dumps(logs)


@pytest.mark.parametrize(
    "answer",
    [200, 302, 403, 429, 500, http_requests.ConnectTimeout("no answer")],
    ids=["accepted", "redirect", "blocked", "too-many", "server-error", "timeout"],
)
def test_a_typed_hugging_face_key_with_no_refusal_still_lists_models(answer):
    with _key_check_answer(answer):
        response = _call_fetch_models(
            _RAW_HUGGING_FACE_LOOKUP, _openrouter_session(200)
        )

    assert response.status_code == 200
    assert response.data["result"] == {"models": ["openai/gpt-4o-mini"]}


@pytest.mark.parametrize("answer,outcome", [(401, "refused"), (200, "connected")])
def test_the_connection_test_asks_hugging_face_about_the_key(answer, outcome):
    cred = _make_stub_cred(
        provider_name="huggingface", base_url="https://router.huggingface.co"
    )
    with (
        _key_check_answer(answer),
        patch("agentcc.views.provider_credential.ensure_public_http_url"),
        patch(
            "agentcc.views.provider_credential.build_ssrf_safe_session",
            return_value=_openrouter_session(200),
        ),
    ):
        response = _call_test_action(cred)

    assert response.data["result"]["outcome"] == outcome


def test_a_key_check_without_an_answer_does_not_hold_the_models_back():
    """The limits of requests count for each address of a host, so the call
    itself can take several times as long."""
    end = threading.Event()

    def silent(*_args, **_kwargs):
        end.wait(30)
        raise http_requests.ConnectTimeout("no answer")

    try:
        with (
            patch(_PLAIN_GET, side_effect=silent),
            patch("agentcc.views.provider_credential._KEY_CHECK_SECONDS", 0.05),
        ):
            response = _call_fetch_models(
                _RAW_HUGGING_FACE_LOOKUP, _openrouter_session(200)
            )
        assert not end.is_set()
    finally:
        end.set()

    assert response.status_code == 200
    assert response.data["result"] == {"models": ["openai/gpt-4o-mini"]}


# The address and the empty prefix of the product's own preset.
_RAW_PERPLEXITY_LOOKUP = {
    "api_key": TEST_KEY,
    "base_url": "https://api.perplexity.ai",
    "api_format": "openai",
    "api_path_prefix": "",
}


def _perplexity_session() -> MagicMock:
    """Perplexity has no model list under the address of its chat calls."""
    raw = http_requests.Response()
    raw.status_code = 404
    session = MagicMock()
    session.get.return_value = raw
    return session


def test_a_typed_key_perplexity_rejects_is_called_refused():
    session = _perplexity_session()
    with _key_check_answer(401) as asked:
        response = _call_fetch_models(_RAW_PERPLEXITY_LOOKUP, session)

    assert response.status_code == 502
    assert response.data["code"] == "provider_auth_rejected"
    assert asked.call_args.args == ("https://api.perplexity.ai/orchestrator/v1/models",)
    session.get.assert_not_called()


@pytest.mark.parametrize("answer", [200, 403, 500], ids=["accepted", "scope", "error"])
def test_a_perplexity_key_with_no_refusal_reads_as_before(answer):
    with _key_check_answer(answer):
        response = _call_fetch_models(_RAW_PERPLEXITY_LOOKUP, _perplexity_session())

    assert response.status_code == 502
    assert response.data["code"] != "provider_auth_rejected"
    assert "Model list not found" in json.dumps(response.data)


@pytest.mark.parametrize("answer,outcome", [(200, "connected"), (401, "refused")])
def test_the_connection_test_asks_perplexity_about_the_key(answer, outcome):
    session = _perplexity_session()
    cred = _make_stub_cred(
        provider_name="perplexity",
        base_url="https://api.perplexity.ai",
        extra_config={"api_path_prefix": ""},
    )
    with (
        _key_check_answer(answer),
        patch("agentcc.views.provider_credential.ensure_public_http_url"),
        patch(
            "agentcc.views.provider_credential.build_ssrf_safe_session",
            return_value=session,
        ),
    ):
        response = _call_test_action(cred)

    assert response.data["result"]["outcome"] == outcome
    session.get.assert_not_called()


def _xai_session(body: dict[str, object]) -> MagicMock:
    raw = http_requests.Response()
    raw.status_code = 400
    raw._content = json.dumps(body).encode()
    session = MagicMock()
    session.get.return_value = raw
    return session


@pytest.mark.parametrize(
    "error,code",
    [
        (
            "Incorrect API key provided. You can obtain an API key from "
            "https://console.x.ai.",
            "provider_auth_rejected",
        ),
        ("The model list is not available.", "error"),
    ],
    ids=["wrong-key", "another-reason"],
)
def test_a_400_of_xai_is_a_refusal_only_when_it_names_the_key(error, code):
    response = _call_fetch_models(
        {**_RAW_OPENROUTER_LOOKUP, "base_url": "https://api.x.ai"},
        _xai_session({"code": "invalid-argument", "error": error}),
    )

    assert response.status_code == 502
    assert response.data["code"] == code
    assert "console.x.ai" not in json.dumps(response.data)
