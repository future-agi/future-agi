import pytest

from agentcc.models import AgentccRequestLog
from agentcc.views.request_log import _parse_bool

FLAG_FIELDS = [
    "is_error",
    "cache_hit",
    "fallback_used",
    "guardrail_triggered",
    "is_stream",
]
TRUE_SPELLINGS = ["true", "True", "1", "yes", "on", "y", "t"]


@pytest.mark.unit
class TestParseBool:
    @pytest.mark.parametrize("value", TRUE_SPELLINGS)
    def test_true_spellings(self, value):
        assert _parse_bool(value) is True

    @pytest.mark.parametrize("value", ["false", "0", "no", "off", "n", "f"])
    def test_false_spellings(self, value):
        assert _parse_bool(value) is False

    def test_none_stays_none(self):
        assert _parse_bool(None) is None


@pytest.mark.integration
@pytest.mark.api
class TestRequestLogBooleanFilters:
    @pytest.fixture
    def rows(self, organization, workspace):
        flagged = AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-flagged",
            model="gpt-4",
            status_code=500,
            **{field: True for field in FLAG_FIELDS},
        )
        plain = AgentccRequestLog.objects.create(
            organization=organization,
            workspace=workspace,
            request_id="req-plain",
            model="gpt-4",
            status_code=200,
            **{field: False for field in FLAG_FIELDS},
        )
        return flagged, plain

    @staticmethod
    def _ids(response):
        assert response.status_code == 200
        body = response.content.decode()
        return {rid for rid in ("req-flagged", "req-plain") if rid in body}

    @pytest.mark.parametrize("field", FLAG_FIELDS)
    @pytest.mark.parametrize("value", TRUE_SPELLINGS)
    def test_true_spellings_select_flagged_row(self, auth_client, rows, field, value):
        response = auth_client.get(f"/agentcc/request-logs/?{field}={value}")
        assert self._ids(response) == {"req-flagged"}

    @pytest.mark.parametrize("field", FLAG_FIELDS)
    def test_false_selects_plain_row(self, auth_client, rows, field):
        response = auth_client.get(f"/agentcc/request-logs/?{field}=false")
        assert self._ids(response) == {"req-plain"}

    def test_omitted_filters_return_both_rows(self, auth_client, rows):
        response = auth_client.get("/agentcc/request-logs/")
        assert self._ids(response) == {"req-flagged", "req-plain"}
