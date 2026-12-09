"""A refused MCP tool call keeps only a withheld marker, keyed digest at most."""

import hashlib
import hmac
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from agentcc.models import AgentccAPIKey, AgentccToolCall
from agentcc.services.log_ingestion import ingest_request_logs
from agentcc.services.mcp_refused_arguments import (
    arguments_hmac,
    canonical_arguments_json,
    is_withheld_marker,
    withheld_marker,
)

GATEWAY_DIR = Path(__file__).resolve().parents[3] / "api_contracts" / "gateway"
GOLDEN_KEY_ID = "key_7f3a"

ARGUMENTS = {"q": "synthetic refused argument", "n": 2, "z": {"b": True, "a": None}}
# The canonical JSON of ARGUMENTS, written out by hand.
CANONICAL = '{"n":2,"q":"synthetic refused argument","z":{"a":null,"b":true}}'
KEY = b"synthetic-test-digest-key"
BARE = {"withheld": "refused"}
SEED = "mcp-refused-arguments-v1"


def _digest(canonical, key=KEY):
    subkey = hmac.new(key, SEED.encode(), hashlib.sha256).digest()
    return hmac.new(subkey, canonical.encode(), hashlib.sha256).hexdigest()


DIGEST = _digest(CANONICAL)
KEYED = {"withheld": "refused", "hmac_sha256": DIGEST}
# What commit 19fbe7fe (refused calls withhold their arguments) stored: an
# unkeyed SHA-256 of the canonical arguments.
LEGACY = {
    "withheld": "refused",
    "sha256": hashlib.sha256(CANONICAL.encode()).hexdigest(),
}


def _doc():
    return json.loads(
        (GATEWAY_DIR / "mcp-refused-arguments-hash-cases.json").read_text("utf-8")
    )


def _cases():
    return _doc()["cases"]


@pytest.fixture
def keyed():
    with patch("agentcc.services.mcp_refused_arguments._digest_key", return_value=KEY):
        yield


@pytest.mark.parametrize("case", _cases(), ids=lambda case: case["name"])
def test_golden_vectors_match_the_gateway(case):
    raw = case["arguments"]
    value = json.loads(raw) if raw.strip() else {}
    assert canonical_arguments_json(value) == case["canonical"]
    doc = _doc()
    assert doc["purpose"] == SEED
    key = doc["test_key"].encode("utf-8")
    assert arguments_hmac(value, key) == case["hmac_sha256"]
    assert _digest(case["canonical"], key) == case["hmac_sha256"]


def test_a_value_that_is_not_json_has_no_digest():
    assert arguments_hmac({1: "x"}, KEY) is None
    assert arguments_hmac(object(), KEY) is None


def refused_entry(organization, event_id, **changes):
    record = json.loads(
        (GATEWAY_DIR / "examples" / "mcp-tool-call-v1.json").read_text()
    )
    record.update(
        org_id=str(organization.id),
        event_id=event_id,
        tool_call_id=event_id,
        outcome="denied",
        denied_by="policy",
        is_error=True,
        error_class="denied",
        error_origin="gateway",
        error_code="tool_denied",
        dispatched=False,
        content_mode="full",
        arguments=ARGUMENTS,
    )
    record.pop("result", None)
    record.pop("approval_id", None)
    record.update(changes)
    return record


@pytest.fixture
def gateway_key(organization):
    return AgentccAPIKey.objects.create(
        gateway_key_id=GOLDEN_KEY_ID, name="golden-key", organization=organization
    )


def stored(organization, event_id, **changes):
    ingest_request_logs([refused_entry(organization, event_id, **changes)])
    return AgentccToolCall.objects.get(event_id=event_id)


@pytest.fixture
def explorer_on(settings):
    settings.AGENTCC_MCP_TOOL_CALL_EXPLORER_ENABLED = True


class TestMarker:
    def test_is_withheld_marker_accepts_only_the_two_shapes(self):
        assert is_withheld_marker(BARE)
        assert is_withheld_marker(KEYED)
        assert not is_withheld_marker(LEGACY)
        assert not is_withheld_marker({"withheld": "refused", "sha256": None})
        assert not is_withheld_marker({"withheld": "refused", "hmac_sha256": "A" * 64})
        assert not is_withheld_marker({"withheld": "refused", "hmac_sha256": "a"})
        assert not is_withheld_marker({**KEYED, "extra": 1})

    def test_no_key_means_no_digest_in_any_mode(self):
        assert withheld_marker(ARGUMENTS, full=True) == BARE
        assert withheld_marker(ARGUMENTS, full=False) == BARE

    def test_a_key_gives_a_digest_only_in_full_mode(self, keyed):
        assert withheld_marker(ARGUMENTS, full=True) == KEYED
        assert withheld_marker(ARGUMENTS, full=False) == BARE
        assert withheld_marker(ARGUMENTS, present=False, full=True) == BARE

    def test_a_keyed_marker_is_kept_in_full_mode_and_dropped_otherwise(self, keyed):
        assert withheld_marker(KEYED, full=True) == KEYED
        assert withheld_marker(KEYED, full=False) == BARE

    def test_a_keyed_marker_is_not_trusted_without_a_key(self):
        assert withheld_marker(KEYED, full=True) == BARE

    def test_a_legacy_marker_never_keeps_its_sha256(self, keyed):
        assert withheld_marker(LEGACY, full=True) == BARE
        assert withheld_marker(LEGACY, full=False) == BARE

    def test_no_bare_sha256_is_ever_emitted(self, keyed):
        for full in (True, False):
            marker = withheld_marker(ARGUMENTS, full=full)
            assert "sha256" not in marker


@pytest.mark.integration
class TestRefusedToolCallArguments:
    @pytest.mark.parametrize("mode", ["full", "metadata", "none"])
    def test_raw_arguments_sent_for_a_refusal_are_never_stored(
        self, gateway_key, organization, mode, keyed
    ):
        row = stored(organization, f"tc-refused-raw-{mode}", content_mode=mode)
        assert row.arguments == (KEYED if mode == "full" else BARE)
        assert "synthetic refused argument" not in json.dumps(row.arguments)

    @pytest.mark.parametrize("mode", ["metadata", "none"])
    def test_a_refusal_outside_full_mode_has_the_bare_marker(
        self, gateway_key, organization, mode
    ):
        row = stored(organization, f"tc-refused-bare-{mode}", content_mode=mode)
        assert row.arguments == BARE

    def test_a_refusal_in_full_mode_without_a_key_has_no_digest(
        self, gateway_key, organization
    ):
        row = stored(organization, "tc-refused-nokey")
        assert row.arguments == BARE

    @pytest.mark.parametrize("mode", ["full", "metadata", "none"])
    def test_a_gateway_legacy_marker_loses_its_sha256(
        self, gateway_key, organization, mode, keyed
    ):
        row = stored(
            organization,
            f"tc-refused-legacy-{mode}",
            content_mode=mode,
            arguments=LEGACY,
        )
        assert row.arguments == BARE

    @pytest.mark.parametrize("mode", ["full", "metadata", "none"])
    def test_the_gateway_keyed_marker_is_kept_only_in_full_mode(
        self, gateway_key, organization, mode, keyed
    ):
        row = stored(
            organization,
            f"tc-refused-marker-{mode}",
            content_mode=mode,
            arguments=KEYED,
        )
        assert row.arguments == (KEYED if mode == "full" else BARE)

    def test_a_refusal_with_no_arguments_sent_has_no_hash(
        self, gateway_key, organization
    ):
        record = refused_entry(organization, "tc-refused-none", content_mode="none")
        record.pop("arguments")
        ingest_request_logs([record])
        row = AgentccToolCall.objects.get(event_id="tc-refused-none")
        assert row.arguments == BARE

    def test_an_allowed_call_keeps_its_arguments(self, gateway_key, organization):
        row = stored(
            organization,
            "tc-allowed",
            outcome="success",
            denied_by="",
            is_error=False,
            error_class="",
            error_origin="",
            error_code="",
            dispatched=True,
        )
        assert row.arguments == ARGUMENTS

    def test_a_call_held_for_approval_keeps_its_arguments(
        self, gateway_key, organization
    ):
        row = stored(
            organization,
            "tc-held",
            error_class="approval_required",
            error_code="approval_required",
            approval_id="apr_synthetic_1",
        )
        assert row.arguments == ARGUMENTS

    def test_a_result_blocked_after_the_tool_ran_keeps_its_arguments(
        self, gateway_key, organization
    ):
        row = stored(
            organization,
            "tc-result-blocked",
            error_code="tool_result_blocked",
            dispatched=True,
        )
        assert row.arguments == ARGUMENTS

    def test_detail_shows_an_older_refused_row_as_the_marker(
        self, auth_client, gateway_key, organization, explorer_on, keyed
    ):
        row = stored(organization, "tc-refused-older")
        # A row stored before the marker existed holds the arguments.
        AgentccToolCall.objects.filter(pk=row.pk).update(arguments=ARGUMENTS)

        response = auth_client.get(f"/agentcc/mcp/tool-calls/{row.pk}/")

        assert response.status_code == 200, response.json()
        data = response.json()["result"]
        assert data["arguments"] == KEYED
        assert "result" not in data
        assert "synthetic refused argument" not in json.dumps(response.json())

    def test_detail_shows_a_refused_metadata_row_as_the_marker(
        self, auth_client, gateway_key, organization, explorer_on
    ):
        row = stored(organization, "tc-refused-metadata", content_mode="metadata")

        response = auth_client.get(f"/agentcc/mcp/tool-calls/{row.pk}/")

        assert response.status_code == 200, response.json()
        assert response.json()["result"]["arguments"] == BARE

    @pytest.mark.parametrize("mode", ["full", "metadata", "none"])
    def test_detail_shows_a_legacy_marker_row_without_its_sha256(
        self, auth_client, gateway_key, organization, explorer_on, mode, keyed
    ):
        row = stored(organization, f"tc-refused-stale-{mode}", content_mode=mode)
        AgentccToolCall.objects.filter(pk=row.pk).update(arguments=LEGACY)

        response = auth_client.get(f"/agentcc/mcp/tool-calls/{row.pk}/")

        assert response.status_code == 200, response.json()
        assert response.json()["result"]["arguments"] == BARE
        assert LEGACY["sha256"] not in json.dumps(response.json())
