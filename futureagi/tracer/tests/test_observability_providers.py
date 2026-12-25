"""
Tests for ObservabilityService in tracer/services/observability_providers.py.

Fixes CORE-BACKEND-WCN (VAPI 401) and CORE-BACKEND-WTW (Retell 401).

Run with: pytest tracer/tests/test_observability_providers.py -v
"""

import threading
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest
import requests
from requests.exceptions import HTTPError
from structlog.testing import capture_logs

from simulate.services import voice_binding
from tracer.models.observability_provider import ProviderChoices
from tracer.services.observability_providers import (
    RETELL_HYDRATION_WORKERS,
    RETELL_LIST_PAGE_LIMIT,
    RETELL_MAX_ATTEMPTS,
    RETELL_REQUEST_TIMEOUT_SECONDS,
    RETELL_RETRY_AFTER_CAP_SECONDS,
    ObservabilityService,
    RetellConfigurationError,
    RetellCursorRejected,
    _retell_page_digest,
    _retell_retry_after_seconds,
)
from tracer.tests.fixtures.retell_calls import (
    FAKE_AGENT_ID,
    detail,
    list_item,
    list_page,
)


class TestValidateAgentApiKey:
    """Tests for _validate_agent_api_key helper method."""

    def test_returns_api_key_when_valid(self):
        """Returns the API key when agent and api_key exist."""
        from tracer.services.observability_providers import ObservabilityService

        mock_agent = Mock()
        mock_agent.api_key = "valid-api-key-123"
        mock_provider = Mock()
        mock_provider.id = "provider-123"

        result = ObservabilityService._validate_agent_api_key(
            mock_agent, mock_provider, "TestProvider"
        )

        assert result == "valid-api-key-123"

    def test_returns_none_when_agent_is_none(self):
        """Returns None when agent is None (logs warning instead of raising)."""
        from tracer.services.observability_providers import ObservabilityService

        mock_provider = Mock()
        mock_provider.id = "provider-123"

        result = ObservabilityService._validate_agent_api_key(
            None, mock_provider, "TestProvider"
        )

        assert result is None

    def test_returns_none_when_api_key_is_none(self):
        """Returns None when api_key is None (logs warning instead of raising)."""
        from tracer.services.observability_providers import ObservabilityService

        mock_agent = Mock()
        mock_agent.api_key = None
        mock_provider = Mock()
        mock_provider.id = "provider-456"

        result = ObservabilityService._validate_agent_api_key(
            mock_agent, mock_provider, "VAPI"
        )

        assert result is None

    def test_returns_none_when_api_key_is_empty_string(self):
        """Returns None when api_key is empty string (logs warning instead of raising)."""
        from tracer.services.observability_providers import ObservabilityService

        mock_agent = Mock()
        mock_agent.api_key = ""
        mock_provider = Mock()
        mock_provider.id = "provider-789"

        result = ObservabilityService._validate_agent_api_key(
            mock_agent, mock_provider, "Retell"
        )

        assert result is None


class TestVerifyApiKey:
    """Tests for provider API key verification requests."""

    @patch("tracer.services.observability_providers.requests.get")
    def test_vapi_verification_request_uses_timeout(self, mock_requests_get):
        from tracer.constants.external_endpoints import ObservabilityRoutes
        from tracer.services.observability_providers import (
            OBSERVABILITY_VERIFY_TIMEOUT_SECONDS,
            ObservabilityService,
        )

        mock_response = Mock()
        mock_response.status_code = 204
        mock_requests_get.return_value = mock_response

        result = ObservabilityService.verify_api_key(
            ProviderChoices.VAPI,
            "vapi-api-key",
        )

        assert result == 204
        mock_requests_get.assert_called_once_with(
            f"{ObservabilityRoutes.VAPI_CALL_URL.value}?limit=0",
            headers={"Authorization": "Bearer vapi-api-key"},
            timeout=OBSERVABILITY_VERIFY_TIMEOUT_SECONDS,
        )

    @patch("tracer.services.observability_providers.requests.post")
    def test_retell_verification_request_uses_timeout(self, mock_requests_post):
        from tracer.constants.external_endpoints import ObservabilityRoutes
        from tracer.services.observability_providers import (
            OBSERVABILITY_VERIFY_TIMEOUT_SECONDS,
            ObservabilityService,
        )

        mock_response = Mock()
        mock_response.status_code = 200
        mock_requests_post.return_value = mock_response

        result = ObservabilityService.verify_api_key(
            ProviderChoices.RETELL,
            "retell-api-key",
        )

        assert result == 200
        mock_requests_post.assert_called_once_with(
            ObservabilityRoutes.RETELL_LIST_AGENTS_URL.value,
            params={"limit": 1},
            headers={"Authorization": "Bearer retell-api-key"},
            json={
                "filter_criteria": {
                    "channel": {
                        "type": "string",
                        "op": "eq",
                        "value": "voice",
                    }
                }
            },
            timeout=OBSERVABILITY_VERIFY_TIMEOUT_SECONDS,
        )

    @patch("tracer.services.observability_providers.requests.get")
    def test_bland_verification_hits_me_endpoint_with_raw_auth(self, mock_requests_get):
        # Bland takes the raw key in `authorization` (NO "Bearer " prefix) and
        # validates against its read-only /v1/me endpoint.
        from tracer.constants.external_endpoints import ObservabilityRoutes
        from tracer.services.observability_providers import (
            OBSERVABILITY_VERIFY_TIMEOUT_SECONDS,
            ObservabilityService,
        )

        mock_response = Mock()
        mock_response.status_code = 200
        mock_requests_get.return_value = mock_response

        result = ObservabilityService.verify_api_key(
            ProviderChoices.BLAND,
            "org_bland_key",
        )

        assert result == 200
        mock_requests_get.assert_called_once_with(
            ObservabilityRoutes.BLAND_ME_URL.value,
            headers={"authorization": "org_bland_key"},
            timeout=OBSERVABILITY_VERIFY_TIMEOUT_SECONDS,
        )

    @patch("tracer.services.observability_providers.requests.get")
    def test_bland_assistant_verification_hits_pathway_with_raw_auth(
        self, mock_requests_get
    ):
        # Bland's "assistant" is a pathway; verify GETs /v1/pathway/{id} with the
        # raw authorization header.
        from tracer.constants.external_endpoints import ObservabilityRoutes
        from tracer.services.observability_providers import (
            OBSERVABILITY_VERIFY_TIMEOUT_SECONDS,
            ObservabilityService,
        )

        mock_response = Mock()
        mock_response.status_code = 200
        mock_requests_get.return_value = mock_response

        result = ObservabilityService.verify_assistant_id(
            ProviderChoices.BLAND,
            "2fdd4db9-5e81-4422-b11c-168f0182d4fc",
            "org_bland_key",
        )

        assert result == 200
        mock_requests_get.assert_called_once_with(
            f"{ObservabilityRoutes.BLAND_PATHWAY_URL.value}/2fdd4db9-5e81-4422-b11c-168f0182d4fc",
            headers={"authorization": "org_bland_key"},
            timeout=OBSERVABILITY_VERIFY_TIMEOUT_SECONDS,
        )


@pytest.fixture
def vapi_connection(monkeypatch):
    from simulate.services import voice_binding

    # No database here: the resolver's answer for a definition key saved before
    # bindings, which import reads as before while re-entry is not enforced.
    monkeypatch.setattr(
        voice_binding,
        "resolve_voice_binding",
        Mock(return_value=voice_binding.Refused(voice_binding.Reason.AMBIGUOUS)),
    )
    return SimpleNamespace(
        id="vapi-provider-123",
        provider=ProviderChoices.VAPI,
        organization_id="organization-123",
        workspace=SimpleNamespace(pk="workspace-123"),
        agent_definition=SimpleNamespace(
            pk="agent-123",
            provider="vapi",
            deleted=False,
            active_version=None,
            latest_version=None,
            api_key="valid-vapi-key",
            assistant_id="assistant-123",
        ),
    )


class TestFetchVapiLogs:
    @patch("tracer.services.observability_providers.requests.get")
    def test_rejects_missing_key(self, mock_requests_get, vapi_connection):
        vapi_connection.agent_definition.api_key = ""
        with pytest.raises(ValueError, match="Vapi API key"):
            ObservabilityService.get_call_logs(vapi_connection)
        mock_requests_get.assert_not_called()

    @patch("tracer.services.observability_providers.requests.get")
    def test_makes_request_with_valid_api_key(self, mock_requests_get, vapi_connection):
        """Makes HTTP request when API key is valid."""
        from tracer.services.observability_providers import ObservabilityService

        mock_response = Mock()
        mock_response.json.return_value = []
        mock_response.raise_for_status = Mock()
        mock_requests_get.return_value = mock_response

        result = ObservabilityService.get_call_logs(vapi_connection)

        assert result == []
        mock_requests_get.assert_called_once()
        call_kwargs = mock_requests_get.call_args
        assert "Bearer valid-vapi-key" in str(call_kwargs)

    @patch("tracer.services.observability_providers.requests.get")
    def test_paginates_when_batch_is_full(self, mock_requests_get, vapi_connection):
        """Fetches multiple pages when a batch returns exactly VAPI_PAGE_LIMIT results."""
        from tracer.services.observability_providers import (
            VAPI_PAGE_LIMIT,
            ObservabilityService,
        )

        page1 = [
            {
                "id": f"call-{i}",
                "updatedAt": f"2025-01-01T{i // 60:02d}:{i % 60:02d}:00Z",
            }
            for i in range(VAPI_PAGE_LIMIT)
        ]
        page2 = [
            {
                "id": f"call-{VAPI_PAGE_LIMIT + i}",
                "updatedAt": f"2025-01-01T05:{i:02d}:00Z",
            }
            for i in range(30)
        ]

        mock_resp1 = Mock()
        mock_resp1.json.return_value = page1
        mock_resp1.raise_for_status = Mock()

        mock_resp2 = Mock()
        mock_resp2.json.return_value = page2
        mock_resp2.raise_for_status = Mock()

        mock_requests_get.side_effect = [mock_resp1, mock_resp2]

        result = ObservabilityService.get_call_logs(vapi_connection)

        assert mock_requests_get.call_count == 2
        assert len(result) == VAPI_PAGE_LIMIT + 30

    @patch("tracer.services.observability_providers.requests.get")
    def test_stops_at_max_pages(self, mock_requests_get, vapi_connection):
        """Stops fetching after VAPI_MAX_PAGES even if batches are full."""
        from tracer.services.observability_providers import (
            VAPI_MAX_PAGES,
            VAPI_PAGE_LIMIT,
            ObservabilityService,
        )

        def make_response(page_num):
            resp = Mock()
            resp.json.return_value = [
                {
                    "id": f"call-{page_num}-{i}",
                    "updatedAt": f"2025-01-{page_num + 1:02d}T{i // 60:02d}:{i % 60:02d}:00Z",
                }
                for i in range(VAPI_PAGE_LIMIT)
            ]
            resp.raise_for_status = Mock()
            return resp

        mock_requests_get.side_effect = [
            make_response(p) for p in range(VAPI_MAX_PAGES + 5)
        ]

        result = ObservabilityService.get_call_logs(vapi_connection)

        assert mock_requests_get.call_count == VAPI_MAX_PAGES
        assert len(result) == VAPI_MAX_PAGES * VAPI_PAGE_LIMIT

    @patch("tracer.services.observability_providers.requests.get")
    def test_single_page_when_under_limit(self, mock_requests_get, vapi_connection):
        """Makes only one request when results are under VAPI_PAGE_LIMIT."""
        from tracer.services.observability_providers import ObservabilityService

        mock_response = Mock()
        mock_response.json.return_value = [
            {"id": f"call-{i}", "updatedAt": f"2025-01-01T00:{i:02d}:00Z"}
            for i in range(50)
        ]
        mock_response.raise_for_status = Mock()
        mock_requests_get.return_value = mock_response

        result = ObservabilityService.get_call_logs(vapi_connection)

        mock_requests_get.assert_called_once()
        assert len(result) == 50

    @patch("tracer.services.observability_providers.requests.get")
    def test_paginates_backwards_on_newest_first_vapi_calls(
        self, mock_requests_get, vapi_connection
    ):
        """Walks backwards via createdAtLt while keeping the updatedAt window fixed."""
        from datetime import UTC, datetime, timedelta

        from tracer.services.observability_providers import (
            VAPI_PAGE_LIMIT,
            ObservabilityService,
        )

        start = datetime(2025, 1, 1, 0, 0, 0, tzinfo=UTC)
        end = datetime(2025, 1, 2, 0, 0, 0, tzinfo=UTC)
        total_calls = VAPI_PAGE_LIMIT + 50
        # Newest first, matching Vapi GET /call default ordering.
        newest_first = [
            {
                "id": f"call-{idx}",
                "createdAt": (start + timedelta(minutes=total_calls - idx))
                .isoformat()
                .replace("+00:00", "Z"),
                "updatedAt": (start + timedelta(minutes=total_calls - idx, seconds=30))
                .isoformat()
                .replace("+00:00", "Z"),
            }
            for idx in range(total_calls)
        ]

        mock_resp1 = Mock()
        mock_resp1.json.return_value = newest_first[:VAPI_PAGE_LIMIT]
        mock_resp1.raise_for_status = Mock()

        mock_resp2 = Mock()
        mock_resp2.json.return_value = newest_first[VAPI_PAGE_LIMIT:]
        mock_resp2.raise_for_status = Mock()

        mock_requests_get.side_effect = [mock_resp1, mock_resp2]

        result = ObservabilityService.get_call_logs(
            vapi_connection, start_time=start, end_time=end
        )

        assert mock_requests_get.call_count == 2
        assert len(result) == total_calls
        second_params = mock_requests_get.call_args_list[1].kwargs["params"]
        assert second_params["updatedAtGt"] == start.isoformat()
        assert second_params["updatedAtLe"] == end.isoformat()
        assert (
            second_params["createdAtLt"]
            == newest_first[VAPI_PAGE_LIMIT - 1]["createdAt"]
        )

    @patch("tracer.services.observability_providers.requests.get")
    def test_paginates_backwards_with_updated_at_when_created_at_absent(
        self, mock_requests_get, vapi_connection
    ):
        """Falls back to oldest updatedAtLt when calls omit createdAt."""
        from datetime import UTC, datetime, timedelta

        from tracer.services.observability_providers import (
            VAPI_PAGE_LIMIT,
            ObservabilityService,
        )

        start = datetime(2025, 1, 1, 0, 0, 0, tzinfo=UTC)
        end = datetime(2025, 1, 2, 0, 0, 0, tzinfo=UTC)
        total_calls = VAPI_PAGE_LIMIT + 25
        newest_first = [
            {
                "id": f"call-{idx}",
                "updatedAt": (start + timedelta(minutes=total_calls - idx))
                .isoformat()
                .replace("+00:00", "Z"),
            }
            for idx in range(total_calls)
        ]

        mock_resp1 = Mock()
        mock_resp1.json.return_value = newest_first[:VAPI_PAGE_LIMIT]
        mock_resp1.raise_for_status = Mock()

        mock_resp2 = Mock()
        mock_resp2.json.return_value = newest_first[VAPI_PAGE_LIMIT:]
        mock_resp2.raise_for_status = Mock()

        mock_requests_get.side_effect = [mock_resp1, mock_resp2]

        result = ObservabilityService.get_call_logs(
            vapi_connection, start_time=start, end_time=end
        )

        assert mock_requests_get.call_count == 2
        assert len(result) == total_calls
        second_params = mock_requests_get.call_args_list[1].kwargs["params"]
        assert second_params["updatedAtGt"] == start.isoformat()
        assert "updatedAtLe" not in second_params
        assert (
            second_params["updatedAtLt"]
            == newest_first[VAPI_PAGE_LIMIT - 1]["updatedAt"]
        )


def _end(hours: int = 0):
    """An aware UTC end_time, offset by ``hours`` (positive = later)."""
    from datetime import UTC, datetime, timedelta

    return datetime(2026, 9, 3, 12, 0, 0, tzinfo=UTC) + timedelta(hours=hours)


def _provider_with_agent(assistant_id=None, api_key="legacy-retell-key"):
    """A Mock provider whose ``.agent_definition`` resolves like a real one,
    with no ProviderCredentials rows so the legacy ``agent.api_key`` wins."""
    from tracer.tests.fixtures.retell_calls import FAKE_AGENT_ID

    provider = Mock()
    provider.id = "retell-provider-1"
    agent = Mock()
    agent.assistant_id = assistant_id or FAKE_AGENT_ID
    agent.api_key = api_key
    provider.agent_definition = agent
    return provider


@pytest.fixture
def no_extra_credentials(settings, monkeypatch):
    """Page-shape tests use a fixed listing; key selection has real DB tests."""
    settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False

    def resolved(provider):
        agent = provider.agent_definition
        return agent.api_key, agent.assistant_id, "fixture-listing"

    monkeypatch.setattr(ObservabilityService, "_resolve_retell_key", resolved)


def _list_response(items, *, has_more=False, pagination_key=None, status_code=200):
    response = Mock()
    response.status_code = status_code
    response.json.return_value = list_page(
        items, has_more=has_more, pagination_key=pagination_key
    )
    response.raise_for_status = Mock()
    return response


def _detail_response(call_id, start_ms, end_ms, *, status_code=200, **kwargs):
    response = Mock()
    response.status_code = status_code
    response.json.return_value = detail(call_id, start_ms, end_ms, **kwargs)
    response.raise_for_status = Mock()
    return response


def _http_error_response(status_code):
    response = Mock()
    response.status_code = status_code
    response.headers = {}  # F3/N4: a real dict, so the absent-header branch is exercised
    response.raise_for_status = Mock(side_effect=HTTPError(response=response))
    return response


class TestFetchRetellPageRequestBody:
    """Literal request-body assertions (§3): nesting, mode selection, cursor/skip placement."""

    def test_bootstrap_body_is_literal(self, no_extra_credentials):
        provider = _provider_with_agent()
        end = _end()

        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            mock_post.return_value = _list_response([])
            ObservabilityService.fetch_retell_page(provider, None, end)

        mock_post.assert_called_once()
        assert mock_post.call_args.args[0] == "https://api.retellai.com/v3/list-calls"
        assert mock_post.call_args.kwargs["headers"]["Authorization"] == (
            "Bearer legacy-retell-key"
        )
        assert mock_post.call_args.kwargs["timeout"] == RETELL_REQUEST_TIMEOUT_SECONDS
        body = mock_post.call_args.kwargs["json"]
        assert body == {
            "sort_order": "descending",
            "limit": RETELL_LIST_PAGE_LIMIT,
            "filter_criteria": {
                "agent": [{"agent_id": FAKE_AGENT_ID}],
                "call_status": {
                    "type": "enum",
                    "op": "in",
                    "value": ["ended", "error"],
                },
                "end_timestamp": {
                    "type": "range",
                    "op": "bt",
                    "value": [0, int(end.timestamp() * 1000)],
                },
            },
        }
        assert (
            RETELL_LIST_PAGE_LIMIT == 100
        )  # a future bump is a deliberate contract change
        assert "include_total" not in body
        assert "pagination_key" not in body
        assert "skip" not in body

    def test_windowed_body_page_one_has_no_cursor_or_skip(self, no_extra_credentials):
        provider = _provider_with_agent()
        start = _end(-1)
        end = _end()

        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            mock_post.return_value = _list_response([])
            ObservabilityService.fetch_retell_page(provider, start, end)

        body = mock_post.call_args.kwargs["json"]
        assert "pagination_key" not in body
        assert "skip" not in body
        assert body == {
            "sort_order": "ascending",
            "limit": RETELL_LIST_PAGE_LIMIT,
            "filter_criteria": {
                "agent": [{"agent_id": FAKE_AGENT_ID}],
                "call_status": {
                    "type": "enum",
                    "op": "in",
                    "value": ["ended", "error"],
                },
                "end_timestamp": {
                    "type": "range",
                    "op": "bt",
                    "value": [
                        int(start.timestamp() * 1000) - 1,
                        int(end.timestamp() * 1000),
                    ],
                },
            },
        }

    def test_windowed_body_carries_pagination_key(self, no_extra_credentials):
        provider = _provider_with_agent()
        start = _end(-1)
        end = _end()

        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            mock_post.return_value = _list_response([])
            ObservabilityService.fetch_retell_page(
                provider, start, end, pagination_key="cursor-1"
            )

        body = mock_post.call_args.kwargs["json"]
        assert body["pagination_key"] == "cursor-1"
        assert "skip" not in body

    def test_windowed_body_carries_skip_zero(self, no_extra_credentials):
        """skip=0 is a valid offset and must still be sent (falsy but not None)."""
        provider = _provider_with_agent()
        start = _end(-1)
        end = _end()

        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            mock_post.return_value = _list_response([])
            ObservabilityService.fetch_retell_page(provider, start, end, skip=0)

        body = mock_post.call_args.kwargs["json"]
        assert body["skip"] == 0
        assert "pagination_key" not in body

    def test_never_sends_both_pagination_key_and_skip(self, no_extra_credentials):
        provider = _provider_with_agent()
        start = _end(-1)
        end = _end()

        with patch("tracer.services.observability_providers.requests.post"):
            with pytest.raises(RetellConfigurationError):
                ObservabilityService.fetch_retell_page(
                    provider, start, end, pagination_key="k", skip=0
                )

    def test_one_list_request_per_call(self, no_extra_credentials):
        """fetch_retell_page never loops; it returns exactly one page."""
        provider = _provider_with_agent()
        end = _end()

        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            mock_post.return_value = _list_response(
                [], has_more=True, pagination_key="k"
            )
            ObservabilityService.fetch_retell_page(provider, None, end)

        mock_post.assert_called_once()

    def test_bootstrap_body_carries_pagination_key(self, no_extra_credentials):
        """A2: bootstrap pages under the same one-of pagination_key/skip rule
        as windowed mode; body shape (sort_order/limit/filter) is unchanged."""
        provider = _provider_with_agent()
        end = _end()

        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            mock_post.return_value = _list_response([])
            ObservabilityService.fetch_retell_page(
                provider, None, end, pagination_key="cursor-1"
            )

        body = mock_post.call_args.kwargs["json"]
        assert body["sort_order"] == "descending"
        assert body["limit"] == RETELL_LIST_PAGE_LIMIT
        assert body["pagination_key"] == "cursor-1"
        assert "skip" not in body

    def test_bootstrap_body_carries_skip_zero(self, no_extra_credentials):
        """skip=0 is a valid offset and must still be sent (falsy but not None)."""
        provider = _provider_with_agent()
        end = _end()

        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            mock_post.return_value = _list_response([])
            ObservabilityService.fetch_retell_page(provider, None, end, skip=0)

        body = mock_post.call_args.kwargs["json"]
        assert body["sort_order"] == "descending"
        assert body["skip"] == 0
        assert "pagination_key" not in body

    def test_bootstrap_never_sends_both_pagination_key_and_skip(
        self, no_extra_credentials
    ):
        provider = _provider_with_agent()
        end = _end()

        with patch("tracer.services.observability_providers.requests.post"):
            with pytest.raises(RetellConfigurationError):
                ObservabilityService.fetch_retell_page(
                    provider, None, end, pagination_key="k", skip=0
                )


class TestFetchRetellPageConfigurationErrors:
    """§3: end_time naive/missing; start_time naive; start_time >= end_time.

    Bootstrap mode accepting pagination_key/skip (amendment v1.14 A2) is
    covered under TestFetchRetellPageRequestBody and TestFetchRetellPageEnvelope;
    only the shared "never both" rule is a configuration error, tested there.
    """

    def test_missing_end_time_raises(self, no_extra_credentials):
        provider = _provider_with_agent()
        with pytest.raises(RetellConfigurationError):
            ObservabilityService.fetch_retell_page(provider, None, None)

    def test_naive_end_time_raises(self, no_extra_credentials):
        from datetime import datetime

        provider = _provider_with_agent()
        with pytest.raises(RetellConfigurationError):
            ObservabilityService.fetch_retell_page(
                provider, None, datetime(2026, 9, 3, 12, 0, 0)
            )

    def test_naive_start_time_raises(self, no_extra_credentials):
        from datetime import datetime

        provider = _provider_with_agent()
        end = _end()
        with pytest.raises(RetellConfigurationError):
            ObservabilityService.fetch_retell_page(
                provider, datetime(2026, 9, 3, 10, 0, 0), end
            )

    def test_start_after_end_raises(self, no_extra_credentials):
        provider = _provider_with_agent()
        end = _end()
        with pytest.raises(RetellConfigurationError):
            ObservabilityService.fetch_retell_page(
                provider, end + timedelta(hours=1), end
            )

    def test_start_equal_end_raises(self, no_extra_credentials):
        provider = _provider_with_agent()
        end = _end()
        with pytest.raises(RetellConfigurationError):
            ObservabilityService.fetch_retell_page(provider, end, end)


class TestFetchRetellPageEnvelope:
    """§3 modes: has_more / next_key pass-through, cursor page 1 included."""

    def test_cursor_mode_page_one_has_more_returns_key(self, no_extra_credentials):
        provider = _provider_with_agent()
        start = _end(-1)
        end = _end()

        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            mock_post.return_value = _list_response(
                [], has_more=True, pagination_key="next-key"
            )
            page = ObservabilityService.fetch_retell_page(provider, start, end)

        assert page.has_more is True
        assert page.next_key == "next-key"

    def test_cursor_mode_no_more_pages_next_key_none(self, no_extra_credentials):
        provider = _provider_with_agent()
        start = _end(-1)
        end = _end()

        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            mock_post.return_value = _list_response([], has_more=False)
            page = ObservabilityService.fetch_retell_page(provider, start, end)

        assert page.has_more is False
        assert page.next_key is None

    def test_bootstrap_page_one_has_more_returns_key(self, no_extra_credentials):
        """A3: bootstrap with no pagination_key/skip (page 1) behaves like
        cursor mode — it is no longer hardwired to discard next_key."""
        provider = _provider_with_agent()
        end = _end()

        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            mock_post.return_value = _list_response(
                [], has_more=True, pagination_key="next-key"
            )
            page = ObservabilityService.fetch_retell_page(provider, None, end)

        assert page.has_more is True
        assert page.next_key == "next-key"

    def test_bootstrap_cursor_mode_has_more_without_key_raises_missing_key(
        self, no_extra_credentials
    ):
        provider = _provider_with_agent()
        end = _end()

        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            mock_post.return_value = _list_response([], has_more=True)
            with pytest.raises(RetellCursorRejected) as exc_info:
                ObservabilityService.fetch_retell_page(
                    provider, None, end, pagination_key="cursor-1"
                )

        assert exc_info.value.cause == "missing_key"

    def test_bootstrap_offset_mode_has_more_returns_next_key_none(
        self, no_extra_credentials
    ):
        provider = _provider_with_agent()
        end = _end()

        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            # A real key in the envelope proves offset mode discards it, not
            # that the response happened to carry none.
            mock_post.return_value = _list_response(
                [], has_more=True, pagination_key="should-not-surface"
            )
            page = ObservabilityService.fetch_retell_page(provider, None, end, skip=0)

        assert page.has_more is True
        assert page.next_key is None

    def test_cursor_mode_has_more_without_key_raises_missing_key(
        self, no_extra_credentials
    ):
        provider = _provider_with_agent()
        start = _end(-1)
        end = _end()

        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            mock_post.return_value = _list_response([], has_more=True)
            with pytest.raises(RetellCursorRejected) as exc_info:
                ObservabilityService.fetch_retell_page(provider, start, end)

        assert exc_info.value.cause == "missing_key"

    def test_offset_mode_has_more_without_key_does_not_raise(
        self, no_extra_credentials
    ):
        provider = _provider_with_agent()
        start = _end(-1)
        end = _end()

        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            # A real key in the envelope proves offset mode discards it, not
            # that the response happened to carry none.
            mock_post.return_value = _list_response(
                [], has_more=True, pagination_key="should-not-surface"
            )
            page = ObservabilityService.fetch_retell_page(provider, start, end, skip=0)

        assert page.has_more is True
        assert page.next_key is None


class TestFetchRetellPageListFailures:
    """§3 HTTP failure table for the LIST request."""

    def test_400_with_pagination_key_raises_cursor_rejected(self, no_extra_credentials):
        provider = _provider_with_agent()
        start = _end(-1)
        end = _end()

        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            mock_post.return_value = _http_error_response(400)
            with pytest.raises(RetellCursorRejected) as exc_info:
                ObservabilityService.fetch_retell_page(
                    provider, start, end, pagination_key="k"
                )

        assert exc_info.value.cause == "http_400"

    def test_404_with_skip_raises_cursor_rejected(self, no_extra_credentials):
        provider = _provider_with_agent()
        start = _end(-1)
        end = _end()

        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            mock_post.return_value = _http_error_response(404)
            with pytest.raises(RetellCursorRejected) as exc_info:
                ObservabilityService.fetch_retell_page(provider, start, end, skip=0)

        assert exc_info.value.cause == "http_404"

    def test_422_with_pagination_key_raises_cursor_rejected(self, no_extra_credentials):
        provider = _provider_with_agent()
        start = _end(-1)
        end = _end()

        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            mock_post.return_value = _http_error_response(422)
            with pytest.raises(RetellCursorRejected) as exc_info:
                ObservabilityService.fetch_retell_page(
                    provider, start, end, pagination_key="k"
                )

        assert exc_info.value.cause == "http_422"

    @pytest.mark.parametrize("status_code", [400, 404, 422])
    def test_4xx_without_cursor_or_skip_raises_plain_http_error(
        self, no_extra_credentials, status_code
    ):
        provider = _provider_with_agent()
        start = _end(-1)
        end = _end()

        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            mock_post.return_value = _http_error_response(status_code)
            with pytest.raises(HTTPError) as exc_info:
                ObservabilityService.fetch_retell_page(provider, start, end)

        assert exc_info.value.response.status_code == status_code

    def test_bootstrap_400_with_pagination_key_raises_cursor_rejected(
        self, no_extra_credentials
    ):
        """A3: the cursor-rejected mapping applies to a bootstrap request
        carrying a cursor/offset exactly as it does for windowed requests."""
        provider = _provider_with_agent()
        end = _end()

        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            mock_post.return_value = _http_error_response(400)
            with pytest.raises(RetellCursorRejected) as exc_info:
                ObservabilityService.fetch_retell_page(
                    provider, None, end, pagination_key="k"
                )

        assert exc_info.value.cause == "http_400"

    def test_list_500_x3_raises_and_sleeps_1_then_2(self, no_extra_credentials):
        provider = _provider_with_agent()
        end = _end()

        # F3: every retry sleep now adds random.uniform(0, 0.5) jitter; pin it
        # to 0 here so the base backoff (1s, 2s) stays exactly assertable —
        # the jitter itself is covered by its own dedicated test below.
        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers._sleep") as mock_sleep,
            patch(
                "tracer.services.observability_providers.random.uniform", return_value=0
            ),
        ):
            mock_post.return_value = _http_error_response(500)
            with pytest.raises(HTTPError):
                ObservabilityService.fetch_retell_page(provider, None, end)

        assert mock_post.call_count == RETELL_MAX_ATTEMPTS
        assert mock_sleep.call_args_list == [call(1), call(2)]

    def test_list_429_x3_raises(self, no_extra_credentials):
        provider = _provider_with_agent()
        end = _end()

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers._sleep"),
        ):
            mock_post.return_value = _http_error_response(429)
            with pytest.raises(HTTPError):
                ObservabilityService.fetch_retell_page(provider, None, end)

        assert mock_post.call_count == RETELL_MAX_ATTEMPTS

    def test_list_401_raises_at_once_no_retry(self, no_extra_credentials):
        provider = _provider_with_agent()
        end = _end()

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers._sleep") as mock_sleep,
        ):
            mock_post.return_value = _http_error_response(401)
            with pytest.raises(HTTPError):
                ObservabilityService.fetch_retell_page(provider, None, end)

        mock_post.assert_called_once()
        mock_sleep.assert_not_called()

    def test_list_403_raises_at_once_no_retry(self, no_extra_credentials):
        provider = _provider_with_agent()
        end = _end()

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers._sleep") as mock_sleep,
        ):
            mock_post.return_value = _http_error_response(403)
            with pytest.raises(HTTPError):
                ObservabilityService.fetch_retell_page(provider, None, end)

        mock_post.assert_called_once()
        mock_sleep.assert_not_called()

    def test_list_connection_error_then_success_sleeps_once(self, no_extra_credentials):
        provider = _provider_with_agent()
        end = _end()

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers._sleep") as mock_sleep,
            patch(
                "tracer.services.observability_providers.random.uniform", return_value=0
            ),
        ):
            mock_post.side_effect = [
                requests.ConnectionError("connection reset"),
                _list_response([]),
            ]
            page = ObservabilityService.fetch_retell_page(provider, None, end)

        assert page.calls == []
        assert mock_post.call_count == 2
        mock_sleep.assert_called_once_with(1)

    def test_list_timeout_x3_raises(self, no_extra_credentials):
        provider = _provider_with_agent()
        end = _end()

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers._sleep") as mock_sleep,
            patch(
                "tracer.services.observability_providers.random.uniform", return_value=0
            ),
        ):
            mock_post.side_effect = requests.Timeout("timed out")
            with pytest.raises(requests.Timeout):
                ObservabilityService.fetch_retell_page(provider, None, end)

        assert mock_post.call_count == RETELL_MAX_ATTEMPTS
        assert mock_sleep.call_args_list == [call(1), call(2)]

    def test_list_429_with_retry_after_header_sleeps_at_least_that_many_seconds(
        self, no_extra_credentials
    ):
        """F3: a 429's Retry-After header (seconds) is honoured instead of the
        base 1s/2s backoff — jitter only ever adds on top, never subtracts."""
        provider = _provider_with_agent()
        end = _end()

        response = _http_error_response(429)
        response.headers = {"Retry-After": "2"}

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers._sleep") as mock_sleep,
        ):
            mock_post.return_value = response
            with pytest.raises(HTTPError):
                ObservabilityService.fetch_retell_page(provider, None, end)

        assert mock_post.call_count == RETELL_MAX_ATTEMPTS
        for (delay,), _kwargs in mock_sleep.call_args_list:
            assert delay >= 2

    def test_list_429_without_retry_after_header_keeps_old_backoff(
        self, no_extra_credentials
    ):
        """F3: absent Retry-After, the original 1s/2s backoff (plus jitter) applies."""
        provider = _provider_with_agent()
        end = _end()

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers._sleep") as mock_sleep,
        ):
            mock_post.return_value = _http_error_response(429)  # no Retry-After header
            with pytest.raises(HTTPError):
                ObservabilityService.fetch_retell_page(provider, None, end)

        assert mock_post.call_count == RETELL_MAX_ATTEMPTS
        delays = [c.args[0] for c in mock_sleep.call_args_list]
        assert 1 <= delays[0] < 1.5  # base 1s + jitter in [0, 0.5)
        assert 2 <= delays[1] < 2.5  # base 2s + jitter in [0, 0.5)

    def test_list_429_retry_after_is_capped_at_30_seconds(self, no_extra_credentials):
        provider = _provider_with_agent()
        end = _end()

        response = _http_error_response(429)
        response.headers = {"Retry-After": "9999"}

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers._sleep") as mock_sleep,
            patch(
                "tracer.services.observability_providers.random.uniform", return_value=0
            ),
        ):
            mock_post.return_value = response
            with pytest.raises(HTTPError):
                ObservabilityService.fetch_retell_page(provider, None, end)

        assert mock_sleep.call_args_list == [call(30), call(30)]

    def test_retry_sleep_adds_jitter_on_top_of_the_base_backoff(
        self, no_extra_credentials
    ):
        """F3: every retry sleep (429/5xx/connection/timeout) adds
        random.uniform(0, 0.5) jitter on top of the base backoff."""
        provider = _provider_with_agent()
        end = _end()

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers._sleep") as mock_sleep,
            patch(
                "tracer.services.observability_providers.random.uniform",
                return_value=0.33,
            ) as mock_jitter,
        ):
            mock_post.return_value = _http_error_response(500)
            with pytest.raises(HTTPError):
                ObservabilityService.fetch_retell_page(provider, None, end)

        assert mock_sleep.call_args_list == [call(1 + 0.33), call(2 + 0.33)]
        assert mock_jitter.call_args_list == [call(0, 0.5), call(0, 0.5)]


class TestRetellRetryAfterSecondsParser:
    """F3/N4: direct unit tests of _retell_retry_after_seconds, independent of
    any retry loop. N3: nan/inf must not escape as a value time.sleep() rejects."""

    @staticmethod
    def _response(headers):
        response = Mock()
        response.headers = headers
        return response

    def test_absent_header_returns_none(self):
        assert _retell_retry_after_seconds(self._response({})) is None

    def test_plain_integer_seconds(self):
        assert _retell_retry_after_seconds(self._response({"Retry-After": "2"})) == 2

    def test_negative_seconds_returns_none(self):
        assert (
            _retell_retry_after_seconds(self._response({"Retry-After": "-5"})) is None
        )

    def test_non_numeric_returns_none(self):
        assert (
            _retell_retry_after_seconds(self._response({"Retry-After": "abc"})) is None
        )

    def test_large_value_capped(self):
        assert (
            _retell_retry_after_seconds(self._response({"Retry-After": "9999"}))
            == RETELL_RETRY_AFTER_CAP_SECONDS
        )

    def test_nan_returns_none(self):
        """N3: float('nan') parses but is not finite; must not reach time.sleep()."""
        assert (
            _retell_retry_after_seconds(self._response({"Retry-After": "nan"})) is None
        )

    def test_infinity_is_not_finite_returns_none(self):
        """N3: `inf` parses as a float but is not finite; `min(inf, cap)` would
        silently pass the cap through unbounded, so it must be rejected like nan."""
        assert (
            _retell_retry_after_seconds(self._response({"Retry-After": "inf"})) is None
        )

    def test_http_date_string_treated_as_absent(self):
        """A6 says seconds only; an HTTP-date Retry-After is not numeric and is
        treated as absent rather than parsed as a date (not implemented)."""
        assert (
            _retell_retry_after_seconds(
                self._response({"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"})
            )
            is None
        )


class TestFetchRetellPageHydration:
    """§3 hydration: non-null merge, dropped_no_end, get-call failure table, dedup."""

    def test_null_detail_fields_do_not_overwrite_list_values(
        self, no_extra_credentials
    ):
        provider = _provider_with_agent()
        end = _end()
        item = list_item("c1", 1_000, 2_000)

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers.requests.get") as mock_get,
        ):
            mock_post.return_value = _list_response([item])
            mock_get.return_value = _detail_response(
                "c1", 1_000, 2_000, null_fields=("end_timestamp",)
            )
            page = ObservabilityService.fetch_retell_page(provider, None, end)

        assert page.dropped_no_end == 0
        assert page.calls[0]["end_timestamp"] == 2_000
        assert page.calls[0]["call_id"] == "c1"

    def test_dropped_no_end_excludes_item_and_skips_hydration(
        self, no_extra_credentials
    ):
        provider = _provider_with_agent()
        end = _end()
        item = list_item("c1", 1_000, None)

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers.requests.get") as mock_get,
        ):
            mock_post.return_value = _list_response([item])
            page = ObservabilityService.fetch_retell_page(provider, None, end)

        assert page.calls == []
        assert page.dropped_no_end == 1
        mock_get.assert_not_called()

    def test_get_call_404_counts_as_dropped_missing(self, no_extra_credentials):
        provider = _provider_with_agent()
        end = _end()
        item = list_item("c1", 1_000, 2_000)

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers.requests.get") as mock_get,
            patch("tracer.services.observability_providers._sleep") as mock_sleep,
            capture_logs() as logs,
        ):
            mock_post.return_value = _list_response([item])
            mock_get.return_value = _http_error_response(404)
            page = ObservabilityService.fetch_retell_page(provider, None, end)

        assert page.calls == []
        assert page.dropped_missing == 1
        assert page.dropped_failed == 0
        mock_sleep.assert_not_called()

        missing_events = [e for e in logs if e["event"] == "retell_call_detail_missing"]
        assert len(missing_events) == 1
        fields = {
            k: v
            for k, v in missing_events[0].items()
            if k not in ("event", "log_level")
        }
        assert set(fields) == {"provider_id", "count"}
        assert fields["count"] == 1

    def test_get_call_422_counts_as_dropped_missing(self, no_extra_credentials):
        provider = _provider_with_agent()
        end = _end()
        item = list_item("c1", 1_000, 2_000)

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers.requests.get") as mock_get,
        ):
            mock_post.return_value = _list_response([item])
            mock_get.return_value = _http_error_response(422)
            page = ObservabilityService.fetch_retell_page(provider, None, end)

        assert page.dropped_missing == 1

    def test_get_call_400_counts_as_dropped_missing(self, no_extra_credentials):
        """The get-call HTTP failure table only excepts 401/403 from being counted."""
        provider = _provider_with_agent()
        end = _end()
        item = list_item("c1", 1_000, 2_000)

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers.requests.get") as mock_get,
        ):
            mock_post.return_value = _list_response([item])
            mock_get.return_value = _http_error_response(400)
            page = ObservabilityService.fetch_retell_page(provider, None, end)

        assert page.dropped_missing == 1

    def test_get_call_500_x3_counts_as_dropped_failed_other_calls_hydrated(
        self, no_extra_credentials
    ):
        provider = _provider_with_agent()
        end = _end()
        items = [list_item("c1", 1_000, 2_000), list_item("c2", 1_000, 2_000)]

        def get_side_effect(url, **kwargs):
            if url.endswith("/c1"):
                return _http_error_response(500)
            return _detail_response("c2", 1_000, 2_000)

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers.requests.get") as mock_get,
            patch("tracer.services.observability_providers._sleep") as mock_sleep,
            patch(
                "tracer.services.observability_providers.random.uniform", return_value=0
            ),
            capture_logs() as logs,
        ):
            mock_post.return_value = _list_response(items)
            mock_get.side_effect = get_side_effect
            page = ObservabilityService.fetch_retell_page(provider, None, end)

        assert page.dropped_failed == 1
        assert page.dropped_missing == 0
        assert [c["call_id"] for c in page.calls] == ["c2"]
        assert mock_sleep.call_args_list == [call(1), call(2)]

        failed_events = [e for e in logs if e["event"] == "retell_call_detail_failed"]
        assert len(failed_events) == 1
        fields = {
            k: v for k, v in failed_events[0].items() if k not in ("event", "log_level")
        }
        assert set(fields) == {"provider_id", "count"}
        assert fields["count"] == 1

    def test_get_call_429_x3_counts_as_dropped_failed_other_calls_hydrated(
        self, no_extra_credentials
    ):
        provider = _provider_with_agent()
        end = _end()
        items = [list_item("c1", 1_000, 2_000), list_item("c2", 1_000, 2_000)]

        def get_side_effect(url, **kwargs):
            if url.endswith("/c1"):
                return _http_error_response(429)
            return _detail_response("c2", 1_000, 2_000)

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers.requests.get") as mock_get,
            patch("tracer.services.observability_providers._sleep") as mock_sleep,
            patch(
                "tracer.services.observability_providers.random.uniform", return_value=0
            ),
        ):
            mock_post.return_value = _list_response(items)
            mock_get.side_effect = get_side_effect
            page = ObservabilityService.fetch_retell_page(provider, None, end)

        assert page.dropped_failed == 1
        assert page.dropped_missing == 0
        assert [c["call_id"] for c in page.calls] == ["c2"]
        # No Retry-After header on this 429: falls back to the base 1s/2s backoff.
        assert mock_sleep.call_args_list == [call(1), call(2)]

    def test_get_call_401_raises_at_once_no_retry(self, no_extra_credentials):
        provider = _provider_with_agent()
        end = _end()
        item = list_item("c1", 1_000, 2_000)

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers.requests.get") as mock_get,
            patch("tracer.services.observability_providers._sleep") as mock_sleep,
        ):
            mock_post.return_value = _list_response([item])
            mock_get.return_value = _http_error_response(401)
            with pytest.raises(HTTPError):
                ObservabilityService.fetch_retell_page(provider, None, end)

        mock_get.assert_called_once()
        mock_sleep.assert_not_called()

    def test_get_call_timeout_x3_counts_as_dropped_failed(self, no_extra_credentials):
        provider = _provider_with_agent()
        end = _end()
        item = list_item("c1", 1_000, 2_000)

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers.requests.get") as mock_get,
            patch("tracer.services.observability_providers._sleep") as mock_sleep,
            patch(
                "tracer.services.observability_providers.random.uniform", return_value=0
            ),
        ):
            mock_post.return_value = _list_response([item])
            mock_get.side_effect = requests.Timeout("timed out")
            page = ObservabilityService.fetch_retell_page(provider, None, end)

        assert page.calls == []
        assert page.dropped_failed == 1
        assert mock_get.call_count == RETELL_MAX_ATTEMPTS
        assert mock_sleep.call_args_list == [call(1), call(2)]

    def test_get_call_non_json_body_counts_as_dropped_failed_others_hydrated(
        self, no_extra_credentials
    ):
        """response.json() is inside the guarded region — a non-JSON 200
        never propagates and never fails the page."""
        provider = _provider_with_agent()
        end = _end()
        items = [list_item("c1", 1_000, 2_000), list_item("c2", 1_000, 2_000)]

        def get_side_effect(url, **kwargs):
            if url.endswith("/c1"):
                response = Mock()
                response.status_code = 200
                response.raise_for_status = Mock()
                response.json.side_effect = ValueError("not JSON")
                return response
            return _detail_response("c2", 1_000, 2_000)

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers.requests.get") as mock_get,
        ):
            mock_post.return_value = _list_response(items)
            mock_get.side_effect = get_side_effect
            page = ObservabilityService.fetch_retell_page(provider, None, end)

        assert page.dropped_failed == 1
        assert page.dropped_missing == 0
        assert [c["call_id"] for c in page.calls] == ["c2"]

    def test_get_call_non_dict_body_counts_as_dropped_failed(
        self, no_extra_credentials
    ):
        """A detail body that parses but isn't a dict is a failed
        hydration, not a silently un-hydrated success."""
        provider = _provider_with_agent()
        end = _end()
        item = list_item("c1", 1_000, 2_000)

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers.requests.get") as mock_get,
        ):
            mock_post.return_value = _list_response([item])
            response = Mock()
            response.status_code = 200
            response.raise_for_status = Mock()
            response.json.return_value = ["not", "a", "dict"]
            mock_get.return_value = response
            page = ObservabilityService.fetch_retell_page(provider, None, end)

        assert page.calls == []
        assert page.dropped_failed == 1
        assert page.dropped_missing == 0

    def test_missing_call_id_excluded_before_any_get_call(self, no_extra_credentials):
        """No call_id means no get-call is ever attempted (never
        ``.../get-call/None``, never a KeyError) — counted as dropped_missing:
        permanent, like a Retell-confirmed unknown id, since no request can
        ever make this item retrievable."""
        provider = _provider_with_agent()
        end = _end()
        item = list_item("c1", 1_000, 2_000)
        del item["call_id"]

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers.requests.get") as mock_get,
        ):
            mock_post.return_value = _list_response([item])
            page = ObservabilityService.fetch_retell_page(provider, None, end)

        assert page.calls == []
        assert page.dropped_missing == 1
        assert page.dropped_failed == 0
        mock_get.assert_not_called()

    def test_unhashable_call_id_excluded_before_any_get_call(
        self, no_extra_credentials
    ):
        """A call_id that isn't a plain string (so it could later collide with
        the dedup dict, or simply isn't hashable) is guarded the same way as a
        missing one: excluded before any request, counted as dropped_missing."""
        provider = _provider_with_agent()
        end = _end()
        item = list_item("c1", 1_000, 2_000)
        item["call_id"] = ["not", "hashable"]

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers.requests.get") as mock_get,
        ):
            mock_post.return_value = _list_response([item])
            page = ObservabilityService.fetch_retell_page(provider, None, end)

        assert page.calls == []
        assert page.dropped_missing == 1
        assert page.dropped_failed == 0
        mock_get.assert_not_called()

    def test_non_dict_list_item_excluded_without_raising(self, no_extra_credentials):
        """A malformed envelope entry (not a dict) is counted and skipped
        rather than raising AttributeError mid-hydration; well-formed items
        around it still hydrate."""
        provider = _provider_with_agent()
        end = _end()
        items = ["not-a-dict", list_item("c1", 1_000, 2_000)]

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers.requests.get") as mock_get,
        ):
            mock_post.return_value = _list_response(items)
            mock_get.return_value = _detail_response("c1", 1_000, 2_000)
            page = ObservabilityService.fetch_retell_page(provider, None, end)

        assert page.dropped_failed == 1
        assert [c["call_id"] for c in page.calls] == ["c1"]

    def test_dedup_by_call_id_last_wins(self, no_extra_credentials):
        provider = _provider_with_agent()
        end = _end()
        items = [list_item("c1", 1_000, 2_000), list_item("c1", 1_000, 2_000)]

        # Both list items hit the identical get-call URL, so a plain
        # positional side_effect list only maps to "first item, second item"
        # deterministically when hydration is single-threaded.
        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers.requests.get") as mock_get,
            patch(
                "tracer.services.observability_providers.RETELL_HYDRATION_WORKERS", 1
            ),
        ):
            mock_post.return_value = _list_response(items)
            mock_get.side_effect = [
                _detail_response("c1", 1_000, 2_000, with_recording=False),
                _detail_response("c1", 1_000, 2_000, with_recording=True),
            ]
            page = ObservabilityService.fetch_retell_page(provider, None, end)

        assert len(page.calls) == 1
        assert page.calls[0].get("recording_url") is not None

    def test_hydration_bounded_concurrency(self, no_extra_credentials):
        """A4: per-item get-call requests for one page run through a pool of
        at most RETELL_HYDRATION_WORKERS; this proves the bound is reached
        (not just never exceeded, which the pool size alone guarantees)."""
        provider = _provider_with_agent()
        end = _end()
        n = RETELL_HYDRATION_WORKERS
        items = [list_item(f"c{i}", 1_000, 2_000) for i in range(n)]

        lock = threading.Lock()
        in_flight = 0
        max_in_flight = 0
        # A barrier, not a sleep: it only releases once all n callers have
        # arrived, which proves they were genuinely concurrent.
        barrier = threading.Barrier(n)

        def get_side_effect(url, **kwargs):
            nonlocal in_flight, max_in_flight
            with lock:
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
            barrier.wait(timeout=5)
            with lock:
                in_flight -= 1
            call_id = url.rsplit("/", 1)[-1]
            return _detail_response(call_id, 1_000, 2_000)

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers.requests.get") as mock_get,
        ):
            mock_post.return_value = _list_response(items)
            mock_get.side_effect = get_side_effect
            page = ObservabilityService.fetch_retell_page(provider, None, end)

        assert max_in_flight == RETELL_HYDRATION_WORKERS
        assert [c["call_id"] for c in page.calls] == [f"c{i}" for i in range(n)]

    def test_hydration_preserves_list_order_regardless_of_completion_order(
        self, no_extra_credentials
    ):
        """A4: results are placed in the order Retell returned the items,
        which is not necessarily the order the requests complete in."""
        provider = _provider_with_agent()
        end = _end()
        items = [list_item(f"c{i}", 1_000, 2_000) for i in range(3)]
        finished = {i: threading.Event() for i in range(3)}
        # Deliberately finish out of list order: c2, then c0, then c1.
        finish_order = [2, 0, 1]

        def get_side_effect(url, **kwargs):
            call_id = url.rsplit("/", 1)[-1]
            idx = int(call_id[1:])
            for earlier in finish_order[: finish_order.index(idx)]:
                assert finished[earlier].wait(timeout=5)
            response = _detail_response(call_id, 1_000, 2_000)
            finished[idx].set()
            return response

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers.requests.get") as mock_get,
        ):
            mock_post.return_value = _list_response(items)
            mock_get.side_effect = get_side_effect
            page = ObservabilityService.fetch_retell_page(provider, None, end)

        assert [c["call_id"] for c in page.calls] == ["c0", "c1", "c2"]

    def test_hydration_auth_error_raises_after_pool_drains(self, no_extra_credentials):
        """A4: a 401/403 from any item still fails the whole page, but only
        once every request the pool started has actually run — never abort
        the others mid-flight."""
        provider = _provider_with_agent()
        end = _end()
        n = RETELL_HYDRATION_WORKERS
        items = [list_item(f"c{i}", 1_000, 2_000) for i in range(n)]
        barrier = threading.Barrier(n)
        # F4/R1 M4: `Mock.call_count` is a plain, non-atomic read-modify-write
        # (`self.call_count += 1` plus list appends) — releasing all `n`
        # threads through the barrier at once maximises contention on exactly
        # that counter, so a lost update can make `mock_get.call_count < n`
        # intermittently. Count arrivals under our own lock instead, the same
        # discipline test_hydration_bounded_concurrency already uses.
        lock = threading.Lock()
        arrivals = 0

        def get_side_effect(url, **kwargs):
            nonlocal arrivals
            with lock:
                arrivals += 1
            # Every item must actually reach the pool before any of them
            # returns, so the auth error can only surface once all have run.
            barrier.wait(timeout=5)
            if url.endswith("/c0"):
                return _http_error_response(401)
            call_id = url.rsplit("/", 1)[-1]
            return _detail_response(call_id, 1_000, 2_000)

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers.requests.get") as mock_get,
        ):
            mock_post.return_value = _list_response(items)
            mock_get.side_effect = get_side_effect
            with pytest.raises(HTTPError) as exc_info:
                ObservabilityService.fetch_retell_page(provider, None, end)

        assert exc_info.value.response.status_code == 401
        assert arrivals == n


class TestFetchRetellPageResumeAndDeadline:
    """v1.15 A1-A3: the listed page's digest, how far a response got into it,
    and resuming the rest of it under a deadline."""

    def test_digest_is_over_the_listed_ids_in_order_and_none_when_empty(
        self, no_extra_credentials
    ):
        """v1.15.1 F2: the digest pins the ids AND their order. A resume skips
        items [:k] by position, so a page whose members were re-shuffled must
        read as a different page or that prefix skips the wrong calls."""
        provider = _provider_with_agent()
        end = _end()
        items = [
            list_item("call_zulu", 1_000, 2_000),
            list_item("call_alpha", 1_000, 2_000),
        ]

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers.requests.get") as mock_get,
        ):
            mock_post.return_value = _list_response(items)
            mock_get.side_effect = lambda url, **kw: _detail_response(
                url.rsplit("/", 1)[-1], 1_000, 2_000
            )
            page = ObservabilityService.fetch_retell_page(provider, None, end)

        assert page.digest == _retell_page_digest(
            [{"call_id": "call_zulu"}, {"call_id": "call_alpha"}]
        )
        assert page.digest != _retell_page_digest(
            [{"call_id": "call_alpha"}, {"call_id": "call_zulu"}]
        )  # same members, new order: a different page
        assert "call_alpha" not in page.digest and len(page.digest) == 64

        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            mock_post.return_value = _list_response([])
            empty = ObservabilityService.fetch_retell_page(provider, None, end)
        assert empty.digest is None
        assert empty.listed == 0 and empty.consumed == 0 and empty.indices == ()

    def test_a_re_ordered_page_is_not_resumed_against_its_old_prefix(
        self, no_extra_credentials
    ):
        """The loss F2 prevents: the same five calls come back re-ordered, so
        the remembered digest no longer matches and the whole page is hydrated
        again instead of skipping two calls that are no longer at the front."""
        provider = _provider_with_agent()
        end = _end()
        items = [list_item(f"c{i}", 1_000, 2_000) for i in range(5)]
        old_digest = _retell_page_digest(items)
        reordered = items[3:] + items[:3]

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers.requests.get") as mock_get,
        ):
            mock_post.return_value = _list_response(reordered)
            mock_get.side_effect = lambda url, **kw: _detail_response(
                url.rsplit("/", 1)[-1], 1_000, 2_000
            )
            page = ObservabilityService.fetch_retell_page(
                provider, None, end, resume_from=2, resume_digest=old_digest
            )

        assert page.digest != old_digest
        assert mock_get.call_count == 5  # hydrated from 0, not from 2
        assert page.indices == (0, 1, 2, 3, 4)

    def test_listed_consumed_and_indices_with_drops_interleaved(
        self, no_extra_credentials
    ):
        """A1/A3: every listed item's fate is decided, so `consumed == listed`
        on a page that hydrated to the end however many items it dropped, and
        `indices` names the LIST position of each returned call."""
        provider = _provider_with_agent()
        end = _end()
        no_id = list_item("c1", 1_000, 2_000)
        del no_id["call_id"]
        items = [
            list_item("c0", 1_000, 2_000),  # 0: hydrates
            list_item("c1", 1_000, None),  # 1: no end_timestamp
            list_item("c2", 1_000, 2_000),  # 2: hydrates
            no_id,  # 3: no id
            list_item("c4", 1_000, 2_000),  # 4: 422
            list_item("c5", 1_000, 2_000),  # 5: 500 x3
        ]

        def get_side_effect(url, **kwargs):
            call_id = url.rsplit("/", 1)[-1]
            if call_id == "c4":
                return _http_error_response(422)
            if call_id == "c5":
                return _http_error_response(500)
            return _detail_response(call_id, 1_000, 2_000)

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers.requests.get") as mock_get,
            patch("tracer.services.observability_providers._sleep"),
            patch(
                "tracer.services.observability_providers.random.uniform", return_value=0
            ),
        ):
            mock_post.return_value = _list_response(items)
            mock_get.side_effect = get_side_effect
            page = ObservabilityService.fetch_retell_page(provider, None, end)

        assert page.listed == 6
        assert page.consumed == 6  # every item's fate decided
        assert [c["call_id"] for c in page.calls] == ["c0", "c2"]
        assert page.indices == (0, 2)
        assert page.dropped_no_end == 1
        assert page.dropped_missing == 2  # the id-less item and the 422
        assert page.dropped_failed == 1
        # v1.15.2 F8: each drop also names the list index it happened at, in
        # list order, so a caller resuming this page can tell which drops are
        # behind its resume point and which it is about to be told about again.
        assert page.drops == ((1, 3), (3, 4), (4, 4), (5, 5))

    def test_resume_from_with_the_matching_digest_hydrates_only_the_tail(
        self, no_extra_credentials
    ):
        provider = _provider_with_agent()
        end = _end()
        items = [list_item(f"c{i}", 1_000, 2_000) for i in range(5)]
        digest = _retell_page_digest(items)

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers.requests.get") as mock_get,
        ):
            mock_post.return_value = _list_response(items)
            mock_get.side_effect = lambda url, **kw: _detail_response(
                url.rsplit("/", 1)[-1], 1_000, 2_000
            )
            page = ObservabilityService.fetch_retell_page(
                provider, None, end, resume_from=2, resume_digest=digest
            )

        assert mock_get.call_count == 3  # listed - resume_from
        assert [c["call_id"] for c in page.calls] == ["c2", "c3", "c4"]
        assert page.indices == (2, 3, 4)
        assert page.consumed == 5  # the skipped items count as consumed

    def test_mismatched_resume_digest_hydrates_from_zero(self, no_extra_credentials):
        provider = _provider_with_agent()
        end = _end()
        items = [list_item(f"c{i}", 1_000, 2_000) for i in range(3)]

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers.requests.get") as mock_get,
        ):
            mock_post.return_value = _list_response(items)
            mock_get.side_effect = lambda url, **kw: _detail_response(
                url.rsplit("/", 1)[-1], 1_000, 2_000
            )
            page = ObservabilityService.fetch_retell_page(
                provider, None, end, resume_from=2, resume_digest="not-this-page"
            )

        assert mock_get.call_count == 3
        assert page.indices == (0, 1, 2)
        assert page.digest != "not-this-page"  # the caller sees the mismatch

    def test_a_deadline_already_past_submits_nothing(self, no_extra_credentials):
        """A2: nothing is submitted once the deadline has gone; `consumed`
        stops at the first candidate, and drops decided before it still count."""
        provider = _provider_with_agent()
        end = _end()
        items = [
            list_item("c0", 1_000, None),  # 0: dropped before the first candidate
            list_item("c1", 1_000, 2_000),  # 1: the first candidate
            list_item("c2", 1_000, 2_000),
        ]
        now = _end(hours=5)

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers.requests.get") as mock_get,
            patch(
                "tracer.services.observability_providers.timezone.now", return_value=now
            ),
        ):
            mock_post.return_value = _list_response(items)
            page = ObservabilityService.fetch_retell_page(
                provider, None, end, deadline=now - timedelta(seconds=1)
            )

        mock_get.assert_not_called()
        assert page.calls == [] and page.indices == ()
        assert page.consumed == 1
        assert page.listed == 3
        assert page.dropped_no_end == 1
        assert page.drops == ((0, 3),)  # decided before consumption stopped

    def test_a_deadline_passing_mid_page_stops_further_submissions(
        self, no_extra_credentials
    ):
        """A2/A3: the requests already submitted finish and stay in list order;
        `consumed` is the index of the first candidate never submitted."""
        provider = _provider_with_agent()
        end = _end()
        items = [list_item(f"c{i}", 1_000, 2_000) for i in range(5)]
        start = _end(hours=5)
        tick = timedelta(seconds=10)
        clock = {"t": start}

        def get_side_effect(url, **kwargs):
            clock["t"] = clock["t"] + tick  # each detail fetch costs `tick`
            return _detail_response(url.rsplit("/", 1)[-1], 1_000, 2_000)

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers.requests.get") as mock_get,
            patch(
                "tracer.services.observability_providers.timezone.now",
                side_effect=lambda: clock["t"],
            ),
            # One worker keeps the interleaving of fetch and clock deterministic;
            # the submission gate itself is worker-count independent.
            patch(
                "tracer.services.observability_providers.RETELL_HYDRATION_WORKERS", 1
            ),
        ):
            mock_post.return_value = _list_response(items)
            mock_get.side_effect = get_side_effect
            page = ObservabilityService.fetch_retell_page(
                provider, None, end, deadline=start + 3 * tick
            )

        assert mock_get.call_count == 3
        assert [c["call_id"] for c in page.calls] == ["c0", "c1", "c2"]
        assert page.indices == (0, 1, 2)
        assert page.consumed == 3
        assert page.listed == 5

    def test_duplicate_call_id_keeps_the_last_occurrence_and_its_index(
        self, no_extra_credentials
    ):
        """A1: last wins, as before — and `indices` reports THAT occurrence, so
        storing in index order can never skip an earlier item."""
        provider = _provider_with_agent()
        end = _end()
        items = [
            list_item("c1", 1_000, 2_000),
            list_item("c2", 1_000, 2_000),
            list_item("c1", 1_000, 2_000),
        ]

        with (
            patch("tracer.services.observability_providers.requests.post") as mock_post,
            patch("tracer.services.observability_providers.requests.get") as mock_get,
            patch(
                "tracer.services.observability_providers.RETELL_HYDRATION_WORKERS", 1
            ),
        ):
            mock_post.return_value = _list_response(items)
            mock_get.side_effect = [
                _detail_response("c1", 1_000, 2_000, with_recording=False),
                _detail_response("c2", 1_000, 2_000),
                _detail_response("c1", 1_000, 2_000, with_recording=True),
            ]
            page = ObservabilityService.fetch_retell_page(provider, None, end)

        assert [c["call_id"] for c in page.calls] == ["c2", "c1"]  # ordered by index
        assert page.indices == (1, 2)
        assert page.calls[1].get("recording_url") is not None  # the LAST occurrence
        assert page.consumed == 3


_OWNER_REFUSED = "Retell import credentials refused: credential_owner_mismatch"
_MOVED_REFUSED = "Retell import credentials refused: credential_destination_changed"
_REENTRY_REFUSED = "Retell import credentials refused: credentials_need_reentry"


def _retell_refusal_id(binding):
    if isinstance(binding, voice_binding.Refused):
        return binding.reason.value
    return "keyless"


def _retell_bind(selected, *, key, assistant, provider="retell"):
    """A credential saved with its binding marker, as the writer saves it."""
    from simulate.models import AgentVersion
    from simulate.models.agent_definition import ProviderCredentials

    row = ProviderCredentials.objects.create(
        agent_version=selected,
        provider_type=provider,
        api_key="" if isinstance(key, str) and key.startswith("enc::") else key,
        assistant_id=assistant,
    )
    if isinstance(key, str) and key.startswith("enc::"):
        ProviderCredentials.no_workspace_objects.filter(pk=row.pk).update(api_key=key)
    row.refresh_from_db()
    snapshot = {
        **selected.configuration_snapshot,
        "provider": provider,
        "assistant_id": assistant,
        voice_binding.MARKER: voice_binding.marker(
            selected, row, provider, assistant, ""
        ),
    }
    AgentVersion.no_workspace_objects.filter(pk=selected.pk).update(
        configuration_snapshot=snapshot
    )
    selected.refresh_from_db()
    return row


def _retell_place(provider, connection_workspace, agent_workspace):
    """The connection and its agent in the given workspaces, the agent in its
    workspace's organization. Read as a worker reads them: with no request
    workspace in scope."""
    from simulate.models.agent_definition import AgentDefinition
    from tfc.middleware.workspace_context import clear_workspace_context
    from tracer.models.observability_provider import ObservabilityProvider

    clear_workspace_context()
    ObservabilityProvider.all_objects.filter(pk=provider.pk).update(
        workspace=connection_workspace
    )
    agents = AgentDefinition.no_workspace_objects.filter(
        observability_provider_id=provider.pk
    )
    agents.update(organization=agent_workspace.organization, workspace=agent_workspace)
    return ObservabilityProvider.all_objects.get(pk=provider.pk)


@pytest.fixture
def retell_second_workspace(organization, user):
    from accounts.models import Workspace

    return Workspace.objects.create(
        name="Second workspace",
        organization=organization,
        is_active=True,
        created_by=user,
    )


@pytest.fixture
def retell_foreign_workspace(user):
    from accounts.models import Workspace
    from accounts.models.organization import Organization

    return Workspace.objects.create(
        name="Foreign workspace",
        organization=Organization.objects.create(name="Another organization"),
        is_active=True,
        created_by=user,
    )


@pytest.mark.django_db
class TestRetellKeyResolution:
    """§3 key resolution, transcribed literally; verified against real models."""

    @pytest.fixture(autouse=True)
    def _reentry_not_enforced(self, settings):
        # Keys saved before bindings are read only while re-entry is off; a case
        # about enforcement sets it itself, never the runner's environment.
        settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False

    def _agent(
        self,
        test_project,
        organization,
        workspace,
        *,
        legacy_api_key="",
        assistant_id="agent-real-1",
    ):
        from simulate.models.agent_definition import AgentDefinition
        from tracer.models.observability_provider import ObservabilityProvider

        provider = ObservabilityProvider.objects.create(
            project=test_project,
            provider=ProviderChoices.RETELL,
            enabled=True,
            organization=organization,
            workspace=workspace,
        )
        agent = AgentDefinition.objects.create(
            agent_name="Retell Key Ranking Agent",
            agent_type="voice",
            inbound=True,
            description="test agent for key ranking",
            api_key=legacy_api_key,
            assistant_id=assistant_id,
            provider="retell",
            organization=organization,
            workspace=workspace,
            observability_provider=provider,
        )
        return provider, agent

    def test_versioned_credential_beats_legacy_row(
        self, test_project, organization, workspace
    ):
        from simulate.models.agent_definition import ProviderCredentials

        provider, agent = self._agent(test_project, organization, workspace)
        ProviderCredentials.objects.create(
            agent_definition=agent,
            provider_type=ProviderCredentials.ProviderType.RETELL,
            api_key="legacy-row-key",
        )
        version = agent.create_version(description="v1", commit_message="v1")
        ProviderCredentials.objects.create(
            agent_version=version,
            provider_type=ProviderCredentials.ProviderType.RETELL,
            api_key="versioned-key",
        )
        end = _end()

        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            mock_post.return_value = _list_response([])
            ObservabilityService.fetch_retell_page(provider, None, end)

        assert mock_post.call_args.kwargs["headers"]["Authorization"] == (
            "Bearer versioned-key"
        )

    def test_resolves_exactly_one_decrypt_with_multiple_candidate_rows(
        self, test_project, organization, workspace
    ):
        """§5 forbids decrypting more than the chosen row — pin the count."""
        from simulate.models.agent_definition import ProviderCredentials

        provider, agent = self._agent(test_project, organization, workspace)
        ProviderCredentials.objects.create(
            agent_definition=agent,
            provider_type=ProviderCredentials.ProviderType.RETELL,
            api_key="legacy-row-key",
        )
        v1 = agent.create_version(description="v1", commit_message="v1")
        ProviderCredentials.objects.create(
            agent_version=v1,
            provider_type=ProviderCredentials.ProviderType.RETELL,
            api_key="v1-key",
        )
        v2 = agent.create_version(description="v2", commit_message="v2")
        ProviderCredentials.objects.create(
            agent_version=v2,
            provider_type=ProviderCredentials.ProviderType.RETELL,
            api_key="v2-key",
        )
        end = _end()

        with (
            patch.object(
                ProviderCredentials, "get_api_key", return_value="decrypted-key"
            ) as mock_get_api_key,
            patch("tracer.services.observability_providers.requests.post") as mock_post,
        ):
            mock_post.return_value = _list_response([])
            ObservabilityService.fetch_retell_page(provider, None, end)

        assert mock_get_api_key.call_count == 1
        assert mock_post.call_args.kwargs["headers"]["Authorization"] == (
            "Bearer decrypted-key"
        )

    def test_latest_version_wins_without_an_active_one(
        self, test_project, organization, workspace
    ):
        from simulate.models.agent_definition import ProviderCredentials

        provider, agent = self._agent(test_project, organization, workspace)
        v1 = agent.create_version(description="v1", commit_message="v1")
        ProviderCredentials.objects.create(
            agent_version=v1,
            provider_type=ProviderCredentials.ProviderType.RETELL,
            api_key="v1-key",
        )
        v2 = agent.create_version(description="v2", commit_message="v2")
        ProviderCredentials.objects.create(
            agent_version=v2,
            provider_type=ProviderCredentials.ProviderType.RETELL,
            api_key="v2-key",
        )
        end = _end()

        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            mock_post.return_value = _list_response([])
            ObservabilityService.fetch_retell_page(provider, None, end)

        assert mock_post.call_args.kwargs["headers"]["Authorization"] == "Bearer v2-key"

    def _active_v1_and_newer_v2(self, agent, newer_status):
        from simulate.models.agent_definition import ProviderCredentials

        v1 = agent.create_version(
            description="v1", commit_message="v1", status="active"
        )
        ProviderCredentials.objects.create(
            agent_version=v1,
            provider_type=ProviderCredentials.ProviderType.RETELL,
            api_key="v1-key",
        )
        v2 = agent.create_version(
            description="v2", commit_message="v2", status=newer_status
        )
        ProviderCredentials.objects.create(
            agent_version=v2,
            provider_type=ProviderCredentials.ProviderType.RETELL,
            api_key="v2-key",
        )

    @pytest.mark.parametrize("newer_status", ["draft", "deprecated"])
    def test_active_version_key_beats_a_newer_draft_or_discarded_one(
        self, test_project, organization, workspace, newer_status
    ):
        provider, agent = self._agent(test_project, organization, workspace)
        self._active_v1_and_newer_v2(agent, newer_status)

        assert ObservabilityService._resolve_retell_key(provider)[:2] == (
            "v1-key",
            "agent-real-1",
        )
        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            mock_post.return_value = _list_response([])
            ObservabilityService.fetch_retell_page(provider, None, _end())

        assert mock_post.call_args.kwargs["headers"]["Authorization"] == "Bearer v1-key"

    def test_pre_binding_key_is_read_from_the_active_version(
        self, test_project, organization, workspace, monkeypatch
    ):
        from simulate.services import voice_binding

        monkeypatch.setattr(
            voice_binding,
            "resolve_voice_binding",
            Mock(return_value=voice_binding.Refused(voice_binding.Reason.AMBIGUOUS)),
        )
        provider, agent = self._agent(test_project, organization, workspace)
        self._active_v1_and_newer_v2(agent, "draft")

        assert ObservabilityService._resolve_retell_key(provider)[:2] == (
            "v1-key",
            "agent-real-1",
        )

    def test_rowless_active_version_reads_the_replaced_version_not_a_draft(
        self, test_project, organization, workspace
    ):
        from simulate.models.agent_definition import ProviderCredentials

        provider, agent = self._agent(test_project, organization, workspace)
        self._active_v1_and_newer_v2(agent, "draft")
        agent.versions.filter(version_number=1).update(status="archived")
        agent.create_version(description="v3", commit_message="v3", status="active")
        draft = agent.create_version(description="v4", commit_message="v4")
        ProviderCredentials.objects.create(
            agent_version=draft,
            provider_type=ProviderCredentials.ProviderType.RETELL,
            api_key="v4-key",
        )

        assert ObservabilityService._resolve_retell_key(provider)[0] == "v1-key"

    # "passed": a draft that passed its check but was never made production is
    # archived by the activation all the same; it is not a version v3 replaced.
    @pytest.mark.parametrize("preflight", ["pending", "failed", "discarded", "passed"])
    def test_a_draft_archived_by_activation_never_supplies_the_key(
        self, test_project, organization, workspace, monkeypatch, preflight
    ):
        from simulate.models import HarnessAgentVersionRuntime
        from simulate.services import voice_binding

        monkeypatch.setattr(
            voice_binding,
            "resolve_voice_binding",
            Mock(return_value=voice_binding.Refused(voice_binding.Reason.KEY)),
        )
        provider, agent = self._agent(test_project, organization, workspace)
        self._active_v1_and_newer_v2(agent, "draft")
        v2 = agent.versions.get(version_number=2)
        HarnessAgentVersionRuntime.objects.create(
            agent_version=v2,
            agent_definition=agent,
            organization=organization,
            hash="sha256:" + "2" * 64,
            source_kind="provider",
            trigger="credentials",
            preflight_status=preflight,
        )
        # A settings-only copy: the new production version has no row of its own,
        # and activating it archives v1 and the draft alike.
        v3 = agent.create_version(description="v3", commit_message="v3")
        v3.activate()

        assert agent.versions.get(version_number=2).status == "archived"
        if preflight == "passed":
            # Old data cannot distinguish a passed draft from prior production.
            self._assert_refused_before_listing(provider, _REENTRY_REFUSED)
        else:
            assert ObservabilityService._resolve_retell_key(provider)[0] == "v1-key"

    # "passed" is the known limit: no field records which archived version was
    # production, so a passed predecessor reads like a draft archived with it.
    @pytest.mark.parametrize(
        "preflight,expected", [("legacy", "v1-key"), ("passed", "plain-key")]
    )
    def test_an_archived_predecessor_is_read_only_if_never_or_legacy_checked(
        self, test_project, organization, workspace, monkeypatch, preflight, expected
    ):
        from simulate.models import HarnessAgentVersionRuntime
        from simulate.models.agent_definition import ProviderCredentials

        monkeypatch.setattr(
            voice_binding,
            "resolve_voice_binding",
            Mock(return_value=voice_binding.Refused(voice_binding.Reason.KEY)),
        )
        provider, agent = self._agent(
            test_project, organization, workspace, legacy_api_key="plain-key"
        )
        v1 = agent.create_version(
            description="v1", commit_message="v1", status="active"
        )
        ProviderCredentials.objects.create(
            agent_version=v1,
            provider_type=ProviderCredentials.ProviderType.RETELL,
            api_key="v1-key",
        )
        HarnessAgentVersionRuntime.objects.create(
            agent_version=v1,
            agent_definition=agent,
            organization=organization,
            hash="sha256:" + "1" * 64,
            source_kind="provider",
            trigger="credentials",
            preflight_status=preflight,
        )
        # A settings-only copy replaced v1 and has no row of its own.
        agent.versions.filter(version_number=1).update(status="archived")
        agent.create_version(description="v2", commit_message="v2", status="active")

        assert ObservabilityService._resolve_retell_key(provider)[:2] == (
            expected,
            "agent-real-1",
        )

    def test_a_marked_predecessors_key_is_not_read_as_a_pre_binding_one(
        self, test_project, organization, workspace, monkeypatch
    ):
        monkeypatch.setattr(
            voice_binding,
            "resolve_voice_binding",
            Mock(return_value=voice_binding.Refused(voice_binding.Reason.AMBIGUOUS)),
        )
        provider, agent = self._agent(
            test_project, organization, workspace, legacy_api_key="plain-key"
        )
        v1 = agent.create_version(
            description="v1", commit_message="v1", status="active"
        )
        _retell_bind(v1, key="bound-key", assistant="bound-agent")
        # A settings-only copy replaced v1: no row and no marker of its own.
        agent.versions.filter(version_number=1).update(status="archived")
        v2 = agent.create_version(
            description="v2", commit_message="v2", status="active"
        )
        assert voice_binding.MARKER not in v2.configuration_snapshot

        assert ObservabilityService._resolve_retell_key(provider)[:2] == (
            "plain-key",
            "agent-real-1",
        )

    def test_a_rolled_back_version_never_reads_a_newer_versions_key(
        self, test_project, organization, workspace
    ):
        from simulate.models.agent_definition import ProviderCredentials

        provider, agent = self._agent(
            test_project, organization, workspace, legacy_api_key="plain-key"
        )
        v1 = agent.create_version(
            description="v1", commit_message="v1", status="active"
        )
        v2 = agent.create_version(description="v2", commit_message="v2")
        ProviderCredentials.objects.create(
            agent_version=v2,
            provider_type=ProviderCredentials.ProviderType.RETELL,
            api_key="v2-key",
            assistant_id="v2-agent",
        )
        # Rolled back: v1, with no row of its own, is production again and the
        # newer v2 is archived.
        v2.activate()
        v1.activate()
        assert agent.active_version.version_number == 1
        self._settings_only_copy(agent, v1)
        assert agent.active_version.version_number == 3
        with patch("tracer.services.observability_providers.requests.post") as post:
            post.return_value = _list_response([])
            ObservabilityService.fetch_retell_page(provider, None, _end())
        assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer plain-key"
        assert post.call_args.kwargs["json"]["filter_criteria"]["agent"] == [
            {"agent_id": "agent-real-1"}
        ]

    @pytest.mark.parametrize(
        "source,expected",
        [
            ("own-row", ("v1-key", "agent-real-1")),
            ("own-row-named", ("v1-key", "row-agent")),
            ("earlier-row", ("v1-key", "agent-real-1")),
            # A definition-level key goes with the definition's own id.
            ("definition-key", ("plain-key", "moved-agent")),
        ],
    )
    def test_pre_binding_agent_id_is_read_where_the_key_was(
        self, test_project, organization, workspace, monkeypatch, source, expected
    ):
        from simulate.models import AgentVersion
        from simulate.models.agent_definition import (
            AgentDefinition,
            ProviderCredentials,
        )
        from tracer.models.observability_provider import ObservabilityProvider

        monkeypatch.setattr(
            voice_binding,
            "resolve_voice_binding",
            Mock(return_value=voice_binding.Refused(voice_binding.Reason.AMBIGUOUS)),
        )
        provider, agent = self._agent(
            test_project, organization, workspace, legacy_api_key="plain-key"
        )
        v1 = agent.create_version(
            description="v1", commit_message="v1", status="active"
        )
        if source != "definition-key":
            ProviderCredentials.objects.create(
                agent_version=v1,
                provider_type=ProviderCredentials.ProviderType.RETELL,
                api_key="v1-key",
                assistant_id="row-agent" if source == "own-row-named" else "",
            )
        if source == "earlier-row":
            # A settings-only copy replaced v1 and has no row of its own. Its
            # snapshot names another agent, so the id is told to come from the
            # row owner's snapshot, not production's.
            agent.versions.filter(version_number=1).update(status="archived")
            v2 = agent.create_version(
                description="v2", commit_message="v2", status="active"
            )
            AgentVersion.no_workspace_objects.filter(pk=v2.pk).update(
                configuration_snapshot={
                    **v2.configuration_snapshot,
                    "assistant_id": "v2-agent",
                }
            )
        # The definition has since moved on to another Retell agent.
        AgentDefinition.no_workspace_objects.filter(pk=agent.pk).update(
            assistant_id="moved-agent"
        )
        provider = ObservabilityProvider.all_objects.get(pk=provider.pk)
        assert provider.agent_definition.assistant_id == "moved-agent"

        assert ObservabilityService._resolve_retell_key(provider)[:2] == expected
        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            mock_post.return_value = _list_response([])
            ObservabilityService.fetch_retell_page(provider, None, _end())

        assert mock_post.call_args.kwargs["headers"]["Authorization"] == (
            f"Bearer {expected[0]}"
        )
        assert mock_post.call_args.kwargs["json"]["filter_criteria"]["agent"] == [
            {"agent_id": expected[1]}
        ]

    # "marked": the draft's row is no candidate, so neither is its marker; only
    # the selected version's, or the owner of a row actually read, stops a page.
    @pytest.mark.parametrize("marked", [False, True], ids=["unmarked", "marked"])
    def test_a_newer_drafts_row_is_not_read_as_the_definitions_own(
        self, test_project, organization, workspace, marked
    ):
        from simulate.models.agent_definition import ProviderCredentials

        provider, agent = self._agent(
            test_project, organization, workspace, legacy_api_key="plain-key"
        )
        agent.create_version(description="v1", commit_message="v1", status="active")
        draft = agent.create_version(description="v2", commit_message="v2")
        # Linked to both, as some older rows are: the draft owns it.
        if marked:
            row = _retell_bind(draft, key="draft-key", assistant="draft-agent")
            rows = ProviderCredentials.objects.filter(pk=row.pk)
            rows.update(agent_definition=agent)
        else:
            ProviderCredentials.objects.create(
                agent_definition=agent,
                agent_version=draft,
                provider_type=ProviderCredentials.ProviderType.RETELL,
                api_key="draft-key",
                assistant_id="draft-agent",
            )

        assert ObservabilityService._resolve_retell_key(provider)[:2] == (
            "plain-key",
            "agent-real-1",
        )

    def test_the_definitions_own_row_is_still_read(
        self, test_project, organization, workspace, monkeypatch
    ):
        from simulate.models.agent_definition import ProviderCredentials

        monkeypatch.setattr(
            voice_binding,
            "resolve_voice_binding",
            Mock(return_value=voice_binding.Refused(voice_binding.Reason.AMBIGUOUS)),
        )
        provider, agent = self._agent(
            test_project, organization, workspace, legacy_api_key="plain-key"
        )
        agent.create_version(description="v1", commit_message="v1", status="active")
        ProviderCredentials.objects.create(
            agent_definition=agent,
            provider_type=ProviderCredentials.ProviderType.RETELL,
            api_key="definition-row-key",
        )

        assert ObservabilityService._resolve_retell_key(provider)[:2] == (
            "definition-row-key",
            "agent-real-1",
        )

    @pytest.mark.parametrize(
        "gate,reason",
        [
            # A stamped key rotated outside the writer: refused for re-entry, a
            # reason a key saved before bindings is read for; only the marker
            # keeps it out.
            ("stamped", "credentials_need_reentry"),
            ("enforced", "credentials_need_reentry"),
            ("moved", "credential_destination_changed"),
            ("owner", "credential_owner_mismatch"),
            ("target", "provider_agent_id_missing"),
            # Never named: the message is fixed, like a pre-binding decrypt failure.
            ("unreadable", None),
            ("keyless", "keyless"),
        ],
    )
    def test_each_hard_refusal_stops_the_page_before_listing(
        self, test_project, organization, workspace, settings, gate, reason
    ):
        from accounts.models.organization import Organization
        from simulate.models import AgentVersionSetup
        from simulate.models.agent_definition import AgentDefinition

        settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = gate == "enforced"
        provider, agent = self._agent(
            test_project,
            organization,
            workspace,
            legacy_api_key="" if gate == "keyless" else "plain-key",
        )
        selected = agent.create_version(
            description="v1", commit_message="v1", status="active"
        )
        if gate == "stamped":
            row = _retell_bind(selected, key="bound-key", assistant="agent-real-1")
            row.api_key = "rotated-key"
            row.save()
        elif gate == "moved":
            _retell_bind(
                selected, key="bound-key", assistant="agent-real-1", provider="vapi"
            )
        elif gate == "owner":
            other = Organization.objects.create(name="Another organization")
            AgentDefinition.no_workspace_objects.filter(pk=agent.pk).update(
                organization=other
            )
        elif gate == "target":
            _retell_bind(selected, key="bound-key", assistant="")
        elif gate == "unreadable":
            _retell_bind(selected, key="enc::invalid", assistant="agent-real-1")
        elif gate == "keyless":
            AgentVersionSetup.objects.create(
                agent_version=selected, status="stored", agent_kind="source"
            )
        # "enforced": only the definition's own key, saved before bindings.

        message = (
            f"Retell import credentials refused: {reason}"
            if reason is not None
            else "Retell credential could not be decrypted"
        )
        self._assert_refused_before_listing(provider, message)

    @pytest.mark.parametrize(
        "stamped,enforced", [(False, False), (False, True), (True, False)]
    )
    @pytest.mark.parametrize(
        "binding",
        [*map(voice_binding.Refused, voice_binding.Reason), voice_binding.Keyless()],
        ids=_retell_refusal_id,
    )
    def test_only_a_reentry_or_missing_key_refusal_reads_a_key_saved_before_bindings(
        self,
        test_project,
        organization,
        workspace,
        settings,
        monkeypatch,
        binding,
        stamped,
        enforced,
    ):
        settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = enforced
        provider, agent = self._agent(
            test_project, organization, workspace, legacy_api_key="plain-key"
        )
        selected = agent.create_version(
            description="v1", commit_message="v1", status="active"
        )
        if stamped:
            _retell_bind(selected, key="bound-key", assistant="agent-real-1")
        monkeypatch.setattr(
            voice_binding, "resolve_voice_binding", Mock(return_value=binding)
        )
        # Written out here, not taken from the code under test.
        allowed = {voice_binding.Reason.AMBIGUOUS, voice_binding.Reason.KEY}
        if (
            isinstance(binding, voice_binding.Refused)
            and binding.reason in allowed
            and not stamped
            and not enforced
        ):
            assert ObservabilityService._resolve_retell_key(provider)[:2] == (
                "plain-key",
                "agent-real-1",
            )
            return
        if binding == voice_binding.Refused(voice_binding.Reason.UNREADABLE):
            message = "Retell credential could not be decrypted"
        else:
            reason = _retell_refusal_id(binding)
            message = f"Retell import credentials refused: {reason}"
        self._assert_refused_before_listing(provider, message)

    def _source(self, agent, kind):
        """A production version, in the agent's scope, and the key for it."""
        from simulate.models.agent_definition import ProviderCredentials

        selected = agent.create_version(
            description="v1", commit_message="v1", status="active"
        )
        if kind == "bound":
            _retell_bind(selected, key="bound-key", assistant="agent-real-1")
        elif kind == "version-row":
            # Saved on the version before bindings: no marker.
            ProviderCredentials.objects.create(
                agent_version=selected,
                provider_type=ProviderCredentials.ProviderType.RETELL,
                api_key="row-key",
            )
        # "definition-key": only the agent's own key.

    def _assert_refused_before_listing(self, provider, message):
        """Refused with exactly *message*: nothing listed, no key in the error."""
        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            mock_post.return_value = _list_response([])
            with pytest.raises(RetellConfigurationError) as exc_info:
                ObservabilityService.fetch_retell_page(provider, None, _end())

        mock_post.assert_not_called()
        assert str(exc_info.value) == message
        for key in ("plain-key", "bound-key", "rotated-key", "row-key"):
            assert key not in str(exc_info.value)

    @pytest.mark.parametrize("enforced", [False, True])
    @pytest.mark.parametrize("kind", ["bound", "version-row", "definition-key"])
    @pytest.mark.parametrize("named", [True, False], ids=["named", "no-workspace"])
    def test_an_agent_in_another_organization_is_never_imported(
        self,
        test_project,
        organization,
        workspace,
        retell_foreign_workspace,
        settings,
        named,
        kind,
        enforced,
    ):
        settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = enforced
        provider, _ = self._agent(
            test_project, organization, workspace, legacy_api_key="plain-key"
        )
        # The agent and its version sit wholly in the other organization, so only
        # the comparison with the connection's organization can refuse them; a
        # connection saved without a workspace is held to its organization too.
        provider = _retell_place(
            provider, workspace if named else None, retell_foreign_workspace
        )
        self._source(provider.agent_definition, kind)

        self._assert_refused_before_listing(provider, _OWNER_REFUSED)

    @pytest.mark.parametrize("enforced", [False, True])
    @pytest.mark.parametrize("kind", ["bound", "version-row", "definition-key"])
    @pytest.mark.parametrize("moved", ["agent", "connection"])
    def test_an_agent_outside_the_connections_workspace_is_not_imported(
        self,
        test_project,
        organization,
        workspace,
        retell_second_workspace,
        settings,
        moved,
        kind,
        enforced,
    ):
        settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = enforced
        provider, _ = self._agent(
            test_project, organization, workspace, legacy_api_key="plain-key"
        )
        if moved == "agent":
            provider = _retell_place(provider, workspace, retell_second_workspace)
        else:
            provider = _retell_place(provider, retell_second_workspace, workspace)
        self._source(provider.agent_definition, kind)

        self._assert_refused_before_listing(provider, _OWNER_REFUSED)

    @pytest.mark.parametrize(
        "kind,enforced,key",
        [
            ("bound", False, "bound-key"),
            ("bound", True, "bound-key"),
            ("version-row", False, "row-key"),
            ("definition-key", False, "plain-key"),
        ],
    )
    def test_a_connection_saved_without_a_workspace_imports_its_projects_agent(
        self,
        test_project,
        organization,
        workspace,
        retell_second_workspace,
        settings,
        kind,
        enforced,
        key,
    ):
        """A connection saved without a workspace reads its agent in its project's
        workspace, where the calls are stored: here both are in the second one."""
        from tracer.models.project import Project

        settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = enforced
        provider, _ = self._agent(
            test_project, organization, workspace, legacy_api_key="plain-key"
        )
        projects = Project.no_workspace_objects.filter(pk=test_project.pk)
        projects.update(workspace=retell_second_workspace)
        # Re-read, so the connection's project is the moved one.
        provider = _retell_place(provider, None, retell_second_workspace)
        self._source(provider.agent_definition, kind)

        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            mock_post.return_value = _list_response([])
            ObservabilityService.fetch_retell_page(provider, None, _end())

        assert mock_post.call_args.kwargs["headers"]["Authorization"] == (
            f"Bearer {key}"
        )
        assert mock_post.call_args.kwargs["json"]["filter_criteria"]["agent"] == [
            {"agent_id": "agent-real-1"}
        ]

    @pytest.mark.parametrize("enforced", [False, True])
    @pytest.mark.parametrize("kind", ["bound", "version-row", "definition-key"])
    def test_a_connection_saved_without_a_workspace_never_imports_another_one(
        self,
        test_project,
        organization,
        workspace,
        retell_second_workspace,
        settings,
        kind,
        enforced,
    ):
        """The calls would be stored in the project, in the first workspace, so
        an agent in the second one is not read for it, whatever key it holds."""
        settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = enforced
        provider, _ = self._agent(
            test_project, organization, workspace, legacy_api_key="plain-key"
        )
        provider = _retell_place(provider, None, retell_second_workspace)
        self._source(provider.agent_definition, kind)
        assert provider.project.workspace_id == workspace.pk

        self._assert_refused_before_listing(provider, _OWNER_REFUSED)

    @pytest.mark.parametrize(
        "switched", ["version", "definition", "no-version", "unset"]
    )
    def test_a_key_saved_for_another_provider_is_never_sent_to_retell(
        self, test_project, organization, workspace, switched
    ):
        """The connection still says Retell, but the agent has moved to another
        provider and holds only that provider's plain key: the real resolver
        asks for re-entry before comparing providers, so the fallback must."""
        from simulate.models.agent_definition import AgentDefinition
        from tracer.models.observability_provider import ObservabilityProvider

        provider, agent = self._agent(
            test_project, organization, workspace, legacy_api_key="plain-key"
        )
        definitions = AgentDefinition.no_workspace_objects.filter(pk=agent.pk)
        if switched == "definition":
            # Production still names Retell; only the definition moved on.
            agent.create_version(description="v1", commit_message="v1", status="active")
        definitions.update(provider=None if switched == "unset" else "vapi")
        if switched == "version":
            # Saved after the move: production names the other provider too.
            agent.create_version(description="v1", commit_message="v1", status="active")
        provider = ObservabilityProvider.all_objects.get(pk=provider.pk)

        self._assert_refused_before_listing(provider, _MOVED_REFUSED)

    @staticmethod
    def _settings_only_copy(agent, base):
        from simulate.services.types.agent_definition import ProviderCredentialsInput
        from simulate.services.voice_binding_writer import plan_write

        source = voice_binding.lock_source(agent, base)
        data = ProviderCredentialsInput(provider="retell")
        plan = plan_write(source, data, copying=True)
        version = agent.create_version(
            description="settings", commit_message="settings"
        )
        plan.apply(version)
        version.activate()
        # The real copy endpoint rebuilds the snapshot after updating the switch.
        version.configuration_snapshot = version.create_snapshot("settings")
        version.save(update_fields=["configuration_snapshot"])
        return version

    @pytest.mark.parametrize("recorded_base", [False, True])
    def test_an_unchecked_draft_archived_by_activation_is_never_guessed_at(
        self, test_project, organization, workspace, recorded_base
    ):
        from simulate.models.agent_definition import ProviderCredentials

        provider, agent = self._agent(test_project, organization, workspace)
        v1 = agent.create_version(
            description="v1", commit_message="v1", status="active"
        )
        ProviderCredentials.objects.create(
            agent_version=v1,
            provider_type=ProviderCredentials.ProviderType.RETELL,
            api_key="v1-key",
            assistant_id="v1-agent",
        )
        # Never checked, never stamped, never production: no runtime row.
        v2 = agent.create_version(description="v2", commit_message="v2")
        ProviderCredentials.objects.create(
            agent_version=v2,
            provider_type=ProviderCredentials.ProviderType.RETELL,
            api_key="v2-key",
            assistant_id="v2-agent",
        )
        if recorded_base:
            self._settings_only_copy(agent, v1)
        else:
            v3 = agent.create_version(description="v3", commit_message="v3")
            v3.activate()
        assert {v.version_number: v.status for v in agent.versions.all()} == {
            1: "archived",
            2: "archived",
            3: "active",
        }

        if not recorded_base:
            self._assert_refused_before_listing(provider, _REENTRY_REFUSED)
            return
        assert ObservabilityService._resolve_retell_key(provider)[:2] == (
            "v1-key",
            "v1-agent",
        )

    @pytest.mark.parametrize("invalid", ["workspace", "definition", "deleted"])
    def test_invalid_archived_owner_never_supplies_a_credential(
        self, test_project, organization, workspace, retell_second_workspace, invalid
    ):
        from simulate.models import AgentVersion
        from simulate.models.agent_definition import ProviderCredentials

        provider, agent = self._agent(test_project, organization, workspace)
        earlier = agent.create_version(
            description="v1", commit_message="v1", status="archived"
        )
        row = ProviderCredentials.objects.create(
            agent_version=earlier, provider_type="retell", api_key="historical-key"
        )
        agent.create_version(description="v2", commit_message="v2", status="active")
        versions = AgentVersion.no_workspace_objects.filter(pk=earlier.pk)
        message = _OWNER_REFUSED
        if invalid == "workspace":
            versions.update(workspace=retell_second_workspace)
        elif invalid == "definition":
            _, other = self._agent(test_project, organization, workspace)
            ProviderCredentials.objects.filter(pk=row.pk).update(agent_definition=other)
        else:
            earlier.delete()
            assert ProviderCredentials.objects.filter(pk=row.pk).exists()
            message = "Retell API key is not configured for this agent"
        with patch.object(ProviderCredentials, "get_api_key") as decrypt:
            self._assert_refused_before_listing(provider, message)
            decrypt.assert_not_called()

    def test_a_bound_import_lists_the_bound_agent_not_the_definitions(
        self, test_project, organization, workspace
    ):
        from simulate.models.agent_definition import AgentDefinition
        from tracer.models.observability_provider import ObservabilityProvider

        provider, agent = self._agent(test_project, organization, workspace)
        selected = agent.create_version(
            description="v1", commit_message="v1", status="active"
        )
        _retell_bind(selected, key="bound-key", assistant="bound-agent")
        AgentDefinition.no_workspace_objects.filter(pk=agent.pk).update(
            assistant_id="definition-agent"
        )
        provider = ObservabilityProvider.all_objects.get(pk=provider.pk)

        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            mock_post.return_value = _list_response([])
            page = ObservabilityService.fetch_retell_page(provider, None, _end())

        assert mock_post.call_args.kwargs["headers"]["Authorization"] == (
            "Bearer bound-key"
        )
        assert mock_post.call_args.kwargs["json"]["filter_criteria"]["agent"] == [
            {"agent_id": "bound-agent"}
        ]
        assert page.listing_id

    @pytest.mark.parametrize("next_target", ["agent-one", "agent-two"])
    def test_an_offset_is_refused_once_another_binding_is_production(
        self, test_project, organization, workspace, next_target
    ):
        """A version naming another Retell agent is activated between two offset
        pages: the second page is not listed with the first agent's offset."""
        provider, agent = self._agent(test_project, organization, workspace)
        v1 = agent.create_version(
            description="v1", commit_message="v1", status="active"
        )
        _retell_bind(v1, key="v1-key", assistant="agent-one")

        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            mock_post.return_value = _list_response([])
            first = ObservabilityService.fetch_retell_page(
                provider, None, _end(), skip=0
            )
            v2 = agent.create_version(description="v2", commit_message="v2")
            _retell_bind(v2, key="v2-key", assistant=next_target)
            v2.activate()
            with pytest.raises(RetellCursorRejected) as exc_info:
                ObservabilityService.fetch_retell_page(
                    provider,
                    None,
                    _end(),
                    skip=RETELL_LIST_PAGE_LIMIT,
                    expected_listing_id=first.listing_id,
                )

        assert first.listing_id
        assert exc_info.value.cause == "target_changed"
        mock_post.assert_called_once()
        assert mock_post.call_args.kwargs["json"]["skip"] == 0

    def test_named_definition_row_does_not_preempt_the_only_predecessor(
        self, test_project, organization, workspace
    ):
        from simulate.models.agent_definition import ProviderCredentials

        provider, agent = self._agent(test_project, organization, workspace)
        first = agent.create_version(
            description="v1", commit_message="v1", status="active"
        )
        ProviderCredentials.objects.create(
            agent_version=first, provider_type="retell", api_key="version-key"
        )
        ProviderCredentials.objects.create(
            agent_definition=agent,
            assistant_id=agent.assistant_id,
            provider_type="retell",
            api_key="definition-key",
        )
        second = agent.create_version(description="v2", commit_message="v2")
        second.activate()
        assert ObservabilityService._resolve_retell_key(provider)[:2] == (
            "version-key",
            agent.assistant_id,
        )

    def test_named_definition_row_cannot_replace_the_definitions_target(
        self, test_project, organization, workspace
    ):
        from simulate.models.agent_definition import ProviderCredentials

        provider, agent = self._agent(test_project, organization, workspace)
        ProviderCredentials.objects.create(
            agent_definition=agent,
            assistant_id="other-agent",
            provider_type="retell",
            api_key="definition-key",
        )
        self._assert_refused_before_listing(provider, _MOVED_REFUSED)

    @pytest.mark.parametrize("preflight", ["failed", "discarded"])
    def test_no_active_version_cannot_select_a_rejected_latest_binding(
        self, test_project, organization, workspace, preflight
    ):
        from simulate.models import HarnessAgentVersionRuntime

        provider, agent = self._agent(test_project, organization, workspace)
        version = agent.create_version(description="v1", commit_message="v1")
        _retell_bind(version, key="bound-key", assistant="bound-agent")
        HarnessAgentVersionRuntime.objects.create(
            agent_version=version,
            agent_definition=agent,
            organization=organization,
            hash="sha256:" + "1" * 64,
            source_kind="provider",
            trigger="credentials",
            preflight_status=preflight,
        )
        self._assert_refused_before_listing(
            provider, "Retell import credentials refused: source_not_found"
        )

    def test_clearing_definition_key_stops_next_page_on_same_connection(
        self, test_project, organization, workspace
    ):
        provider, agent = self._agent(
            test_project, organization, workspace, legacy_api_key="plain-key"
        )
        assert provider.agent_definition.api_key == "plain-key"
        with patch("tracer.services.observability_providers.requests.post") as post:
            post.return_value = _list_response([])
            ObservabilityService.fetch_retell_page(provider, None, _end())
            type(agent).no_workspace_objects.filter(pk=agent.pk).update(api_key="")
            with pytest.raises(RetellConfigurationError, match="key is not configured"):
                ObservabilityService.fetch_retell_page(provider, None, _end())
            post.assert_called_once()

    def test_replica_active_version_cannot_pin_the_first_page(
        self, test_project, organization, workspace, monkeypatch
    ):
        provider, agent = self._agent(test_project, organization, workspace)
        old = agent.create_version(
            description="v1", commit_message="v1", status="active"
        )
        _retell_bind(old, key="v1-key", assistant="old-agent")
        current = agent.create_version(description="v2", commit_message="v2")
        _retell_bind(current, key="v2-key", assistant="new-agent")
        current.activate()
        # The ordinary, replica-routed accessor still sees v1 as active.
        monkeypatch.setattr(type(agent), "active_version", property(lambda _: old))
        with patch("tracer.services.observability_providers.requests.post") as post:
            post.return_value = _list_response([])
            ObservabilityService.fetch_retell_page(provider, None, _end())
        assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer v2-key"
        assert post.call_args.kwargs["json"]["filter_criteria"]["agent"] == [
            {"agent_id": "new-agent"}
        ]

    def test_vapi_credential_row_is_ignored(
        self, test_project, organization, workspace
    ):
        from simulate.models.agent_definition import ProviderCredentials

        provider, agent = self._agent(
            test_project, organization, workspace, legacy_api_key="legacy-plaintext"
        )
        version = agent.create_version(description="v1", commit_message="v1")
        ProviderCredentials.objects.create(
            agent_version=version,
            provider_type=ProviderCredentials.ProviderType.VAPI,
            api_key="vapi-key",
        )
        end = _end()

        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            mock_post.return_value = _list_response([])
            ObservabilityService.fetch_retell_page(provider, None, end)

        assert mock_post.call_args.kwargs["headers"]["Authorization"] == (
            "Bearer legacy-plaintext"
        )

    def test_legacy_plaintext_field_is_last_resort(
        self, test_project, organization, workspace
    ):
        provider, agent = self._agent(
            test_project, organization, workspace, legacy_api_key="plain-legacy-field"
        )
        end = _end()

        with patch(
            "tracer.services.observability_providers.requests.post"
        ) as mock_post:
            mock_post.return_value = _list_response([])
            ObservabilityService.fetch_retell_page(provider, None, end)

        assert mock_post.call_args.kwargs["headers"]["Authorization"] == (
            "Bearer plain-legacy-field"
        )

    def test_decrypt_failure_raises_fixed_message_and_never_leaks_key(
        self, test_project, organization, workspace
    ):
        from simulate.models.agent_definition import ProviderCredentials

        provider, agent = self._agent(test_project, organization, workspace)
        ProviderCredentials.objects.create(
            agent_definition=agent,
            provider_type=ProviderCredentials.ProviderType.RETELL,
            api_key="never-should-appear-in-error",
        )
        end = _end()

        with patch.object(
            ProviderCredentials,
            "get_api_key",
            side_effect=ValueError("Failed to decrypt credentials."),
        ):
            with pytest.raises(RetellConfigurationError) as exc_info:
                ObservabilityService.fetch_retell_page(provider, None, end)

        assert str(exc_info.value) == "Retell credential could not be decrypted"
        assert "never-should-appear-in-error" not in str(exc_info.value)

    def test_missing_assistant_id_raises(self, test_project, organization, workspace):
        provider, agent = self._agent(
            test_project,
            organization,
            workspace,
            legacy_api_key="some-key",
            assistant_id="",
        )
        end = _end()

        with pytest.raises(RetellConfigurationError, match="agent id"):
            ObservabilityService.fetch_retell_page(provider, None, end)

    def test_missing_key_raises_and_key_never_in_message(
        self, test_project, organization, workspace
    ):
        provider, agent = self._agent(
            test_project, organization, workspace, legacy_api_key=""
        )
        end = _end()

        with pytest.raises(RetellConfigurationError) as exc_info:
            ObservabilityService.fetch_retell_page(provider, None, end)

        assert "key" in str(exc_info.value).lower()

    def test_missing_linked_agent_raises_configuration_error(
        self, test_project, organization, workspace
    ):
        from tracer.models.observability_provider import ObservabilityProvider

        provider = ObservabilityProvider.objects.create(
            project=test_project,
            provider=ProviderChoices.RETELL,
            enabled=True,
            organization=organization,
            workspace=workspace,
        )
        end = _end()

        with pytest.raises(RetellConfigurationError, match="linked agent"):
            ObservabilityService.fetch_retell_page(provider, None, end)


class TestGetCallLogsNoLongerServesRetell:
    def test_raises_not_implemented(self):
        provider = Mock()
        provider.provider = ProviderChoices.RETELL
        with pytest.raises(NotImplementedError):
            ObservabilityService.get_call_logs(provider, None, None)


class TestFetchElevenLabsLogs:
    """Tests for ElevenLabs fetch methods."""

    @patch("tracer.services.observability_providers.requests.get")
    @patch.object(
        __import__(
            "tracer.services.observability_providers", fromlist=["ObservabilityService"]
        ).ObservabilityService,
        "_get_agent_definition",
    )
    def test_list_conversations_returns_empty_when_no_api_key(
        self, mock_get_agent, mock_requests_get
    ):
        """Returns empty list when agent has no API key (graceful handling)."""
        from tracer.services.observability_providers import ObservabilityService

        mock_get_agent.return_value = None
        mock_provider = Mock()
        mock_provider.id = "eleven-labs-provider-123"

        result = ObservabilityService._list_eleven_labs_conversations(mock_provider)

        assert result == []
        # Should not make HTTP request when validation fails
        mock_requests_get.assert_not_called()

    @patch("tracer.services.observability_providers.requests.get")
    @patch.object(
        __import__(
            "tracer.services.observability_providers", fromlist=["ObservabilityService"]
        ).ObservabilityService,
        "_get_agent_definition",
    )
    def test_fetch_details_returns_none_when_no_api_key(
        self, mock_get_agent, mock_requests_get
    ):
        """Returns None when agent has no API key for conversation details (graceful handling)."""
        from tracer.services.observability_providers import ObservabilityService

        mock_get_agent.return_value = None
        mock_provider = Mock()
        mock_provider.id = "eleven-labs-provider-456"

        result = ObservabilityService._fetch_eleven_labs_conversation_details(
            mock_provider, "conv-123"
        )

        assert result is None
        # Should not make HTTP request when validation fails
        mock_requests_get.assert_not_called()

    @patch("tracer.services.observability_providers.requests.get")
    @patch.object(
        __import__(
            "tracer.services.observability_providers", fromlist=["ObservabilityService"]
        ).ObservabilityService,
        "_get_agent_definition",
    )
    def test_list_conversations_with_valid_api_key(
        self, mock_get_agent, mock_requests_get
    ):
        """Makes HTTP request when API key is valid."""
        from tracer.services.observability_providers import ObservabilityService

        mock_agent = Mock()
        mock_agent.api_key = "valid-eleven-labs-key"
        mock_agent.assistant_id = "agent-123"
        mock_get_agent.return_value = mock_agent

        mock_response = Mock()
        mock_response.json.return_value = {"conversations": []}
        mock_response.raise_for_status = Mock()
        mock_requests_get.return_value = mock_response

        mock_provider = Mock()
        mock_provider.id = "eleven-labs-provider-123"

        result = ObservabilityService._list_eleven_labs_conversations(mock_provider)

        assert result == []
        mock_requests_get.assert_called_once()
        call_kwargs = mock_requests_get.call_args
        # ElevenLabs uses xi-api-key header
        assert "valid-eleven-labs-key" in str(call_kwargs)

    @patch("tracer.services.observability_providers.requests.get")
    @patch.object(
        __import__(
            "tracer.services.observability_providers", fromlist=["ObservabilityService"]
        ).ObservabilityService,
        "_get_agent_definition",
    )
    def test_list_eleven_labs_conversations_follows_cursor(
        self, mock_get_agent, mock_requests_get
    ):
        from tracer.services.observability_providers import ObservabilityService

        mock_agent = Mock()
        mock_agent.api_key = "valid-eleven-labs-key"
        mock_agent.assistant_id = "agent-123"
        mock_get_agent.return_value = mock_agent

        resp1 = Mock()
        resp1.raise_for_status = Mock()
        resp1.json.return_value = {
            "conversations": [{"conversation_id": "c1", "start_time_unix_secs": 100}],
            "has_more": True,
            "next_cursor": "c2",
        }
        resp2 = Mock()
        resp2.raise_for_status = Mock()
        resp2.json.return_value = {
            "conversations": [{"conversation_id": "c2", "start_time_unix_secs": 200}],
            "has_more": False,
            "next_cursor": None,
        }
        mock_requests_get.side_effect = [resp1, resp2]

        mock_provider = Mock()
        mock_provider.id = "eleven-labs-provider-123"

        result = ObservabilityService._list_eleven_labs_conversations(mock_provider)

        assert [c["conversation_id"] for c in result] == ["c1", "c2"]
        assert mock_requests_get.call_count == 2
        second_params = mock_requests_get.call_args_list[1].kwargs["params"]
        assert second_params["cursor"] == "c2"
        assert second_params["page_size"] == 100
        assert second_params["sort_direction"] == "asc"

    @patch("tracer.services.observability_providers.requests.get")
    @patch.object(
        __import__(
            "tracer.services.observability_providers", fromlist=["ObservabilityService"]
        ).ObservabilityService,
        "_get_agent_definition",
    )
    def test_list_eleven_labs_newest_first_response_keeps_watermark(
        self, mock_get_agent, mock_requests_get
    ):
        from tracer.services.observability_providers import (
            PULL_PROVIDER_MAX_PAGES,
            ObservabilityService,
            ProviderFetchTruncated,
        )

        mock_agent = Mock()
        mock_agent.api_key = "valid-eleven-labs-key"
        mock_agent.assistant_id = "agent-123"
        mock_get_agent.return_value = mock_agent

        def make_page(idx):
            resp = Mock()
            resp.raise_for_status = Mock()
            resp.json.return_value = {
                "conversations": [
                    {
                        "conversation_id": f"c-{idx}-0",
                        "start_time_unix_secs": 5000 - idx * 10,
                    },
                    {
                        "conversation_id": f"c-{idx}-1",
                        "start_time_unix_secs": 4999 - idx * 10,
                    },
                ],
                "has_more": True,
                "next_cursor": f"cur-{idx + 1}",
            }
            return resp

        mock_requests_get.side_effect = [
            make_page(i) for i in range(PULL_PROVIDER_MAX_PAGES)
        ]

        mock_provider = Mock()
        mock_provider.id = "eleven-labs-provider-123"

        with pytest.raises(ProviderFetchTruncated) as exc_info:
            ObservabilityService._list_eleven_labs_conversations(mock_provider)

        assert exc_info.value.resume_at is None
        assert len(exc_info.value.logs) == PULL_PROVIDER_MAX_PAGES * 2


# ============================================================================
# Integration Tests with Django Models
# ============================================================================


@pytest.fixture
def test_project(organization, workspace, db):
    """Create a test project for observability provider."""
    from tracer.models.project import Project

    project = Project.objects.create(
        name="Test Voice Project",
        organization=organization,
        workspace=workspace,
        model_type="Numeric",  # Required field
        trace_type="observe",  # Required field
    )
    return project


@pytest.fixture
def vapi_provider_without_agent(test_project, organization, workspace, db):
    """Create VAPI provider WITHOUT an associated AgentDefinition."""
    from tracer.models.observability_provider import ObservabilityProvider

    provider = ObservabilityProvider.objects.create(
        project=test_project,
        provider=ProviderChoices.VAPI,
        enabled=True,
        organization=organization,
        workspace=workspace,
    )
    return provider


@pytest.fixture
def vapi_provider_with_agent(test_project, organization, workspace, db):
    """Create VAPI provider WITH an associated AgentDefinition that has an API key."""
    from simulate.models.agent_definition import AgentDefinition
    from tracer.models.observability_provider import ObservabilityProvider

    provider = ObservabilityProvider.objects.create(
        project=test_project,
        provider=ProviderChoices.VAPI,
        enabled=True,
        organization=organization,
        workspace=workspace,
    )

    AgentDefinition.objects.create(
        agent_name="Test VAPI Agent",
        agent_type="voice",
        inbound=True,
        description="Test agent for VAPI",
        api_key="test-vapi-api-key-12345",
        assistant_id="asst_vapi_123",
        provider="vapi",
        organization=organization,
        workspace=workspace,
        observability_provider=provider,
    )

    return provider


@pytest.fixture
def retell_provider_without_agent(test_project, organization, workspace, db):
    """Create Retell provider WITHOUT an associated AgentDefinition."""
    from tracer.models.observability_provider import ObservabilityProvider

    provider = ObservabilityProvider.objects.create(
        project=test_project,
        provider=ProviderChoices.RETELL,
        enabled=True,
        organization=organization,
        workspace=workspace,
    )
    return provider


@pytest.fixture
def retell_provider_with_agent(test_project, organization, workspace, db):
    """Create Retell provider WITH an associated AgentDefinition that has an API key."""
    from simulate.models.agent_definition import AgentDefinition
    from tracer.models.observability_provider import ObservabilityProvider

    provider = ObservabilityProvider.objects.create(
        project=test_project,
        provider=ProviderChoices.RETELL,
        enabled=True,
        organization=organization,
        workspace=workspace,
    )

    AgentDefinition.objects.create(
        agent_name="Test Retell Agent",
        agent_type="voice",
        inbound=True,
        description="Test agent for Retell",
        api_key="test-retell-api-key-67890",
        assistant_id="agent_retell_456",
        provider="retell",
        organization=organization,
        workspace=workspace,
        observability_provider=provider,
    )

    return provider


@pytest.fixture
def vapi_provider_with_agent_no_api_key(test_project, organization, workspace, db):
    """Create VAPI provider WITH AgentDefinition but WITHOUT API key."""
    from simulate.models.agent_definition import AgentDefinition
    from tracer.models.observability_provider import ObservabilityProvider

    provider = ObservabilityProvider.objects.create(
        project=test_project,
        provider=ProviderChoices.VAPI,
        enabled=True,
        organization=organization,
        workspace=workspace,
    )

    AgentDefinition.objects.create(
        agent_name="Agent Without API Key",
        agent_type="voice",
        inbound=True,
        description="Test agent without API key",
        api_key=None,  # No API key!
        assistant_id="asst_no_key",
        provider="vapi",
        organization=organization,
        workspace=workspace,
        observability_provider=provider,
    )

    return provider


@pytest.mark.integration
@pytest.mark.django_db
class TestObservabilityServiceIntegration:
    """Integration tests using actual Django models."""

    def test_get_agent_definition_returns_agent(self, vapi_provider_with_agent):
        """Verify _get_agent_definition returns the linked agent."""
        from tracer.services.observability_providers import ObservabilityService

        agent = ObservabilityService._get_agent_definition(vapi_provider_with_agent)

        assert agent is not None
        assert agent.api_key == "test-vapi-api-key-12345"
        assert agent.assistant_id == "asst_vapi_123"

    def test_get_agent_definition_returns_none_when_no_agent(
        self, vapi_provider_without_agent
    ):
        """Verify _get_agent_definition returns None when no agent linked."""
        from tracer.services.observability_providers import ObservabilityService

        agent = ObservabilityService._get_agent_definition(vapi_provider_without_agent)

        assert agent is None

    def test_validate_returns_none_when_provider_has_no_agent(
        self, vapi_provider_without_agent
    ):
        """Verify validation returns None when provider has no agent (logs warning instead)."""
        from tracer.services.observability_providers import ObservabilityService

        agent = ObservabilityService._get_agent_definition(vapi_provider_without_agent)

        result = ObservabilityService._validate_agent_api_key(
            agent, vapi_provider_without_agent, "VAPI"
        )

        assert result is None

    def test_validate_returns_none_when_agent_has_no_api_key(
        self, vapi_provider_with_agent_no_api_key
    ):
        """Verify validation returns None when agent has no API key (logs warning instead)."""
        from tracer.services.observability_providers import ObservabilityService

        agent = ObservabilityService._get_agent_definition(
            vapi_provider_with_agent_no_api_key
        )

        assert agent is not None  # Agent exists
        assert agent.api_key is None  # But has no API key

        result = ObservabilityService._validate_agent_api_key(
            agent, vapi_provider_with_agent_no_api_key, "VAPI"
        )

        assert result is None

    def test_validate_succeeds_when_agent_has_api_key(self, vapi_provider_with_agent):
        """Verify validation returns API key when agent has one."""
        from tracer.services.observability_providers import ObservabilityService

        agent = ObservabilityService._get_agent_definition(vapi_provider_with_agent)
        api_key = ObservabilityService._validate_agent_api_key(
            agent, vapi_provider_with_agent, "VAPI"
        )

        assert api_key == "test-vapi-api-key-12345"

    @patch("tracer.services.observability_providers.requests.get")
    def test_fetch_vapi_logs_requires_linked_agent(
        self, mock_get, vapi_provider_without_agent
    ):
        with pytest.raises(ValueError, match="linked agent"):
            ObservabilityService.get_call_logs(vapi_provider_without_agent)
        mock_get.assert_not_called()

    @patch("tracer.services.observability_providers.requests.get")
    def test_fetch_vapi_logs_makes_request_with_valid_agent(
        self, mock_get, vapi_provider_with_agent
    ):
        """Verify _fetch_vapi_logs makes request when agent has API key."""
        from tracer.services.observability_providers import ObservabilityService

        mock_response = Mock()
        mock_response.json.return_value = []
        mock_response.raise_for_status = Mock()
        mock_get.return_value = mock_response

        result = ObservabilityService.get_call_logs(vapi_provider_with_agent)

        assert result == []
        mock_get.assert_called_once()
        # Verify the Authorization header contains the API key
        call_args = mock_get.call_args
        headers = call_args.kwargs.get("headers", {})
        assert headers.get("Authorization") == "Bearer test-vapi-api-key-12345"

    @patch("tracer.services.observability_providers.requests.post")
    def test_fetch_retell_page_raises_when_no_agent(
        self, mock_post, retell_provider_without_agent
    ):
        """fetch_retell_page raises a typed configuration error with no linked agent."""
        from datetime import UTC, datetime

        from tracer.services.observability_providers import (
            ObservabilityService,
            RetellConfigurationError,
        )

        end = datetime(2026, 9, 3, 12, 0, 0, tzinfo=UTC)
        with pytest.raises(RetellConfigurationError, match="linked agent"):
            ObservabilityService.fetch_retell_page(
                retell_provider_without_agent, None, end
            )

        # Should not make HTTP request when key resolution fails
        mock_post.assert_not_called()

    @patch("tracer.services.observability_providers.requests.post")
    def test_fetch_retell_page_makes_request_with_valid_agent(
        self, mock_post, retell_provider_with_agent, settings
    ):
        """fetch_retell_page makes an HTTP request when the agent has a key."""
        from datetime import UTC, datetime

        from tracer.services.observability_providers import ObservabilityService

        # The agent's own key was saved before bindings: read only while
        # re-entry is not enforced, whatever the runner's environment says.
        settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False

        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = list_page([], has_more=False)
        mock_response.raise_for_status = Mock()
        mock_post.return_value = mock_response

        end = datetime(2026, 9, 3, 12, 0, 0, tzinfo=UTC)
        page = ObservabilityService.fetch_retell_page(
            retell_provider_with_agent, None, end
        )

        mock_post.assert_called_once()
        # Verify the Authorization header contains the API key
        call_args = mock_post.call_args
        headers = call_args.kwargs.get("headers", {})
        assert headers.get("Authorization") == "Bearer test-retell-api-key-67890"
        assert page.calls == []


class TestGetCallLogsForRowsWithoutHostedHistory:
    """A row that names no hosted provider has no call history to poll."""

    @patch("tracer.services.observability_providers.requests.post")
    @patch("tracer.services.observability_providers.requests.get")
    def test_get_call_logs_answers_empty_for_an_others_row(self, mock_get, mock_post):
        provider = Mock()
        provider.provider = ProviderChoices.OTHERS

        assert ObservabilityService.get_call_logs(provider) == []

        # No request is made, so nothing is fetched or exported for the row.
        mock_get.assert_not_called()
        mock_post.assert_not_called()

        # LiveKit answers the same way.
        provider.provider = ProviderChoices.LIVEKIT
        assert ObservabilityService.get_call_logs(provider) == []
        mock_get.assert_not_called()
        mock_post.assert_not_called()

    @patch("tracer.services.observability_providers.requests.get")
    def test_a_vapi_row_is_still_fetched(self, get, vapi_connection):
        get.return_value.json.return_value = [{"id": "call-1"}]
        assert ObservabilityService.get_call_logs(vapi_connection) == [{"id": "call-1"}]
        get.assert_called_once()

    def test_an_unlisted_provider_still_raises(self):
        provider = Mock()
        provider.provider = "unknown-provider"

        with pytest.raises(NotImplementedError):
            ObservabilityService.get_call_logs(provider)


@pytest.mark.django_db
class TestRetellCopyBaseOnUiSave:
    """Copy-base recording when a UI copy resends provider without credentials."""

    def test_copy_resending_provider_without_credentials_records_retell_copy_base(
        self, organization, workspace, settings
    ):
        from simulate.models.agent_definition import (
            AgentDefinition,
            ProviderCredentials,
        )
        from simulate.services.types.agent_definition import ProviderCredentialsInput
        from simulate.services.voice_binding import lock_source
        from simulate.services.voice_binding_writer import plan_write

        settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
        agent = AgentDefinition.objects.create(
            agent_name="Retell UI Copy Agent",
            agent_type="voice",
            inbound=True,
            description="test retell ui copy",
            organization=organization,
            workspace=workspace,
            provider="retell",
            assistant_id="retell-agent-1",
        )
        v1 = agent.create_version(
            description="v1", commit_message="v1", status="archived"
        )
        ProviderCredentials.objects.create(
            agent_version=v1,
            provider_type=ProviderCredentials.ProviderType.RETELL,
            api_key="v1-key",
            assistant_id="retell-agent-1",
        )
        v2 = agent.create_version(
            description="v2", commit_message="v2", status="active"
        )

        data = ProviderCredentialsInput.from_request(
            {"provider": "retell"}, {"provider"}, "retell"
        )
        plan = plan_write(lock_source(agent, v2), data, copying=True)

        assert plan.row_values == {}
        assert plan.retell_copy_base == v2.version_number

    def test_copy_switching_provider_to_retell_without_credentials_omits_copy_base(
        self, organization, workspace, settings
    ):
        from simulate.models.agent_definition import AgentDefinition
        from simulate.services.types.agent_definition import ProviderCredentialsInput
        from simulate.services.voice_binding import lock_source
        from simulate.services.voice_binding_writer import plan_write

        settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
        agent = AgentDefinition.objects.create(
            agent_name="Vapi To Retell Agent",
            agent_type="voice",
            inbound=True,
            description="test vapi to retell switch",
            organization=organization,
            workspace=workspace,
            provider="vapi",
            assistant_id="vapi-agent-1",
        )
        v1 = agent.create_version(
            description="v1", commit_message="v1", status="active"
        )

        data = ProviderCredentialsInput.from_request(
            {"provider": "retell"}, {"provider"}, "vapi"
        )
        plan = plan_write(lock_source(agent, v1), data, copying=True)

        assert plan.row_values == {}
        assert plan.retell_copy_base is None
