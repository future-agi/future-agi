"""Per-key model and provider patterns: validation, matching, and the preview.

PATTERN_CASES mirrors patternCases in
agentcc-gateway/internal/auth/patterns_test.go; change them together so the
preview cannot drift from what the gateway enforces.
"""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from agentcc.models import AgentccAPIKey, AgentccRequestLog
from agentcc.serializers.api_key import (
    AgentccAPIKeyAccessPreviewRequestSerializer,
    AgentccAPIKeyCreateSerializer,
    AgentccAPIKeyUpdateSerializer,
)
from agentcc.services.key_access import (
    key_model_patterns_allow,
    key_patterns_allow,
    preview_key_access,
)

PATTERN_CASES = [
    ("nil list allows all", None, "gpt-4o", True),
    ("empty list allows all", [], "gpt-4o", True),
    ("exact match", ["gpt-4o"], "gpt-4o", True),
    ("exact is not a prefix match", ["gpt-4o"], "gpt-4o-mini", False),
    ("exact in a list", ["gpt-4o", "claude-3"], "claude-3", True),
    ("exact is case-sensitive", ["GPT-4o"], "gpt-4o", False),
    ("trailing glob", ["claude-*"], "claude-sonnet-4", True),
    ("glob matches empty run", ["claude-*"], "claude-", True),
    ("glob is anchored at the start", ["claude-*"], "anthropic/claude-x", False),
    ("bare star matches across slashes", ["*"], "byteplus/seedance-1", True),
    (
        "star crosses slashes mid-pattern",
        ["*/seedance-*"],
        "byteplus/seedance-1-pro",
        True,
    ),
    ("leading glob", ["*-mini"], "gpt-4o-mini", True),
    ("middle glob", ["gpt-*-mini"], "gpt-4o-mini", True),
    ("middle glob needs the suffix", ["gpt-*-mini"], "gpt-4o", False),
    ("prefix and suffix do not overlap", ["a*a"], "a", False),
    ("double star", ["a**b"], "ab", True),
    (
        "exclude wins over glob include",
        ["claude-*", "-*opus*"],
        "claude-opus-4",
        False,
    ),
    (
        "include passes what the exclude misses",
        ["claude-*", "-*opus*"],
        "claude-sonnet-4",
        True,
    ),
    (
        "exclude wins regardless of order",
        ["-*opus*", "claude-*"],
        "claude-opus-4",
        False,
    ),
    ("exclude wins over exact include", ["gpt-4o", "-gpt-4o"], "gpt-4o", False),
    ("excludes only allow the rest", ["-claude-opus-4"], "claude-sonnet-4", True),
    ("excludes only deny their match", ["-claude-opus-4"], "claude-opus-4", False),
    ("exclude everything", ["-*"], "gpt-4o", False),
    ("include list misses other names", ["claude-*"], "gpt-4o", False),
    ("empty name fails an include list", ["claude-*"], "", False),
    ("empty name fails an exclude list", ["-openai"], "", False),
    ("question mark is literal", ["gpt-?o"], "gpt-4o", False),
    ("brackets are literal", ["gpt-[4]o"], "gpt-4o", False),
    ("brackets match themselves", ["gpt-[4]o"], "gpt-[4]o", True),
]

# MODEL_PREFIX_CASES mirrors modelPrefixCases in the same Go file.
MODEL_PREFIX_CASES = [
    ("exclude sees through a provider prefix", ["-o3"], "openai/o3", False),
    (
        "exclude glob sees through a provider prefix",
        ["-claude-opus-*"],
        "anthropic/claude-opus-4",
        False,
    ),
    ("exclude sees through any prefix case", ["*", "-o3"], "OpenAI/o3", False),
    (
        "exclude sees through nested prefixes",
        ["-gpt-4o"],
        "openrouter/openai/gpt-4o",
        False,
    ),
    ("prefixed name the exclude misses", ["-o3"], "openai/o3-mini", True),
    ("qualified include still matches", ["openai/*"], "openai/o3", True),
    ("qualified include with bare exclude", ["openai/*", "-o3"], "openai/o3", False),
    ("bare include does not grant a prefixed name", ["o3"], "openai/o3", False),
    ("trailing slash", ["-o3"], "openai/", True),
]

VALID_PATTERNS = [
    "gpt-4o",
    "claude-*",
    "-*opus*",
    "*",
    "byteplus/*",
    "azure-*-eastus",
    "models/gemini-2.5-pro",
]

MALFORMED_PATTERNS = [
    "-",
    "--claude-*",
    "claude *",
    "claude-\t*",
    "gpt-4o,claude-*",
    "gpt-4o\x00",
    "x" * 256,
]


@pytest.mark.unit
class TestKeyPatternsAllow:
    @pytest.mark.parametrize(
        "patterns,name,expected",
        [case[1:] for case in PATTERN_CASES],
        ids=[case[0] for case in PATTERN_CASES],
    )
    def test_matches_gateway_rules(self, patterns, name, expected):
        assert key_patterns_allow(patterns, name) is expected

    @pytest.mark.parametrize(
        "patterns,name,expected",
        [case[1:] for case in PATTERN_CASES + MODEL_PREFIX_CASES],
        ids=[case[0] for case in PATTERN_CASES + MODEL_PREFIX_CASES],
    )
    def test_model_rules_match_gateway(self, patterns, name, expected):
        assert key_model_patterns_allow(patterns, name) is expected


@pytest.mark.integration
class TestKeyAccessPatternValidation:
    @pytest.mark.parametrize(
        "serializer_class",
        [
            AgentccAPIKeyCreateSerializer,
            AgentccAPIKeyUpdateSerializer,
            AgentccAPIKeyAccessPreviewRequestSerializer,
        ],
    )
    @pytest.mark.parametrize("field", ["allowed_models", "allowed_providers"])
    def test_accepts_names_globs_and_excludes(self, serializer_class, field):
        data = {field: VALID_PATTERNS}
        if serializer_class is AgentccAPIKeyCreateSerializer:
            data["name"] = "pattern-key"
        serializer = serializer_class(data=data)

        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data[field] == VALID_PATTERNS

    @pytest.mark.parametrize(
        "serializer_class",
        [
            AgentccAPIKeyCreateSerializer,
            AgentccAPIKeyUpdateSerializer,
            AgentccAPIKeyAccessPreviewRequestSerializer,
        ],
    )
    @pytest.mark.parametrize("field", ["allowed_models", "allowed_providers"])
    @pytest.mark.parametrize("pattern", MALFORMED_PATTERNS)
    def test_rejects_malformed_patterns(self, serializer_class, field, pattern):
        data = {field: ["gpt-4o", pattern]}
        if serializer_class is AgentccAPIKeyCreateSerializer:
            data["name"] = "pattern-key"
        serializer = serializer_class(data=data)

        assert not serializer.is_valid()
        assert field in serializer.errors


@pytest.mark.integration
@pytest.mark.api
class TestKeyAccessPatternsAPI:
    @patch("agentcc.views.api_key.auth_bridge")
    def test_create_rejects_malformed_pattern_with_400(self, mock_bridge, auth_client):
        response = auth_client.post(
            "/agentcc/api-keys/",
            {"name": "pattern-key", "allowed_models": ["claude-*", "-"]},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_bridge.provision_key.assert_not_called()

    @patch("agentcc.views.api_key.auth_bridge")
    def test_update_rejects_malformed_pattern_with_400(
        self, mock_bridge, auth_client, organization, workspace
    ):
        key = AgentccAPIKey.objects.create(
            gateway_key_id="gw-pattern-bad",
            name="pattern-bad",
            organization=organization,
            workspace=workspace,
        )

        response = auth_client.patch(
            f"/agentcc/api-keys/{key.id}/",
            {"allowed_providers": ["openai,anthropic"]},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_bridge.update_key.assert_not_called()

    @patch("agentcc.views.api_key.auth_bridge")
    def test_update_accepts_globs_and_excludes(
        self, mock_bridge, auth_client, organization, workspace
    ):
        key = AgentccAPIKey.objects.create(
            gateway_key_id="gw-pattern-ok",
            name="pattern-ok",
            organization=organization,
            workspace=workspace,
        )
        mock_bridge.update_key.return_value = key

        response = auth_client.patch(
            f"/agentcc/api-keys/{key.id}/",
            {
                "allowed_models": ["claude-*", "-*opus*"],
                "allowed_providers": ["anthropic", "-openai"],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert mock_bridge.update_key.call_args.kwargs == {
            "allowed_models": ["claude-*", "-*opus*"],
            "allowed_providers": ["anthropic", "-openai"],
        }


def _log(organization, workspace, key_id, model, provider, request_id):
    return AgentccRequestLog.objects.create(
        organization=organization,
        workspace=workspace,
        request_id=request_id,
        model=model,
        provider=provider,
        api_key_id=key_id,
        status_code=200,
    )


@pytest.mark.integration
@pytest.mark.api
class TestKeyAccessPreviewAPI:
    def _seed(self, organization, workspace):
        key = AgentccAPIKey.objects.create(
            gateway_key_id="gw-preview",
            name="preview",
            organization=organization,
            workspace=workspace,
        )
        rows = [
            ("claude-sonnet-4", "anthropic"),
            ("claude-sonnet-4", "anthropic"),
            ("claude-opus-4", "anthropic"),
            ("claude-opus-4", "anthropic"),
            ("claude-opus-4", "anthropic"),
            ("gpt-4o", "openai"),
        ]
        for index, (model, provider) in enumerate(rows):
            _log(organization, workspace, "gw-preview", model, provider, f"p-{index}")
        return key

    def test_counts_denials_from_this_keys_recent_logs(
        self, auth_client, organization, workspace
    ):
        key = self._seed(organization, workspace)
        # Another key's traffic, and this key's traffic outside the window.
        _log(organization, workspace, "gw-other", "claude-opus-4", "anthropic", "o-1")
        old = _log(
            organization, workspace, "gw-preview", "claude-opus-4", "anthropic", "o-2"
        )
        AgentccRequestLog.no_workspace_objects.filter(pk=old.pk).update(
            created_at=timezone.now() - timedelta(days=30)
        )

        response = auth_client.post(
            f"/agentcc/api-keys/{key.id}/access-preview/",
            {
                "allowed_models": ["claude-*", "-*opus*"],
                "allowed_providers": ["-openai"],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        result = response.json()["result"]
        assert result["window_days"] == 7
        assert result["total_requests"] == 6
        # 3 opus requests (model excluded) + 1 gpt-4o (model and provider).
        assert result["denied_requests"] == 4
        assert result["denied_models"] == [
            {"model": "claude-opus-4", "count": 3},
            {"model": "gpt-4o", "count": 1},
        ]
        assert result["denied_providers"] == [{"provider": "openai", "count": 1}]

    def test_current_exact_lists_preview_as_before(
        self, auth_client, organization, workspace
    ):
        key = self._seed(organization, workspace)

        response = auth_client.post(
            f"/agentcc/api-keys/{key.id}/access-preview/",
            {
                "allowed_models": ["claude-sonnet-4", "claude-opus-4", "gpt-4o"],
                "allowed_providers": ["anthropic", "openai"],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        result = response.json()["result"]
        assert result["total_requests"] == 6
        assert result["denied_requests"] == 0

    def test_rejects_malformed_pattern_with_400(
        self, auth_client, organization, workspace
    ):
        key = self._seed(organization, workspace)

        response = auth_client.post(
            f"/agentcc/api-keys/{key.id}/access-preview/",
            {"allowed_models": ["--opus"]},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_other_orgs_key_is_not_found(self, auth_client):
        foreign_org = Organization.objects.create(name="Preview Foreign Org")
        foreign_key = AgentccAPIKey.no_workspace_objects.create(
            gateway_key_id="gw-preview-foreign",
            name="foreign",
            organization=foreign_org,
            workspace=None,
        )

        response = auth_client.post(
            f"/agentcc/api-keys/{foreign_key.id}/access-preview/",
            {"allowed_models": ["gpt-4o"]},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.integration
class TestPreviewKeyAccessScope:
    def test_ignores_logs_of_the_same_key_id_in_another_org(
        self, organization, workspace
    ):
        key = AgentccAPIKey.objects.create(
            gateway_key_id="gw-shared-id",
            name="scoped",
            organization=organization,
            workspace=workspace,
        )
        foreign_org = Organization.objects.create(name="Preview Scope Org")
        AgentccRequestLog.no_workspace_objects.create(
            organization=foreign_org,
            request_id="foreign-1",
            model="gpt-4o",
            provider="openai",
            api_key_id="gw-shared-id",
        )

        result = preview_key_access(key, ["claude-*"], [])

        assert result["total_requests"] == 0
        assert result["denied_requests"] == 0

    def test_key_without_gateway_id_reads_nothing(self, organization, workspace):
        key = AgentccAPIKey.objects.create(
            gateway_key_id="",
            name="unsynced",
            organization=organization,
            workspace=workspace,
        )
        # An unkeyed request in the same org must not be counted against it.
        _log(organization, workspace, "", "gpt-4o", "openai", "unkeyed-1")

        result = preview_key_access(key, ["claude-*"], [])

        assert result["total_requests"] == 0
        assert result["denied_requests"] == 0
