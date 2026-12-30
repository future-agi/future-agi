import math

import pytest

from accounts.models import Organization
from agentcc.models import AgentccOrgConfig
from agentcc.org_config_defaults import (
    _normalize_semantic_config,
    default_cache_config,
    normalize_cache_config,
)
from agentcc.serializers.org_config import (
    AgentccOrgConfigSerializer,
    AgentccOrgConfigWriteSerializer,
)


def test_default_cache_config_has_semantic_disabled():
    cfg = default_cache_config()
    assert cfg["enabled"] is False
    assert cfg["semantic"] == {"enabled": False}
    # Returned dict must not share nested mutable state across calls.
    cfg["semantic"]["enabled"] = True
    assert default_cache_config()["semantic"] == {"enabled": False}


def test_normalize_cache_config_defaults_semantic_off_and_preserves_valid_threshold():
    # Omitted semantic block defaults to OFF.
    normalized = normalize_cache_config({"enabled": True, "default_ttl": "5m"})
    assert normalized["semantic"] == {"enabled": False}
    assert normalized["default_ttl"] == 300

    # Valid opt-in thresholds across [0.50, 1.00] and extra stored keys are preserved.
    for raw, expected in [(0.50, 0.5), ("0.85", 0.85), ("0.92", 0.92), (1.00, 1.0)]:
        opted_in = normalize_cache_config(
            {
                "enabled": True,
                "default_ttl": 120,
                "semantic": {
                    "enabled": True,
                    "threshold": raw,
                    "backend": "trajectdb",
                },
            }
        )
        assert opted_in["semantic"] == {
            "enabled": True,
            "threshold": expected,
            "backend": "trajectdb",
        }

    # Out-of-range (< 0.50 or > 1.00), non-finite, or non-numeric threshold is dropped cleanly.
    for bad in [
        0.25,
        0.49,
        1.01,
        1.5,
        -0.5,
        float("nan"),
        float("inf"),
        "1e400",
        10**400,
        True,
        "",
        "abc",
    ]:
        bad_threshold = normalize_cache_config(
            {
                "enabled": True,
                "semantic": {"enabled": True, "threshold": bad},
            }
        )
        assert bad_threshold["semantic"] == {"enabled": True}


@pytest.mark.parametrize(
    "bad_threshold",
    [
        0.25,
        0.49,
        1.01,
        1.5,
        0,
        -0.1,
        math.nan,
        math.inf,
        "NaN",
        "inf",
        "1e400",
        10**400,
        True,
        "",
        "abc",
    ],
)
def test_write_serializer_rejects_out_of_range_semantic_threshold(bad_threshold):
    serializer = AgentccOrgConfigWriteSerializer(
        data={
            "cache": {
                "enabled": True,
                "default_ttl": "5m",
                "semantic": {"enabled": True, "threshold": bad_threshold},
            }
        }
    )
    assert not serializer.is_valid()
    assert "cache" in serializer.errors


@pytest.mark.parametrize(
    ("raw_threshold", "expected_threshold"),
    [(0.50, 0.5), (0.85, 0.85), (1.00, 1.0), ("0.85", 0.85)],
)
def test_write_serializer_accepts_boundary_and_midrange_semantic_thresholds(
    raw_threshold, expected_threshold
):
    serializer = AgentccOrgConfigWriteSerializer(
        data={
            "cache": {
                "enabled": True,
                "default_ttl": "5m",
                "semantic": {"enabled": True, "threshold": raw_threshold},
            }
        }
    )
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["cache"]["semantic"] == {
        "enabled": True,
        "threshold": expected_threshold,
    }


@pytest.mark.django_db
def test_org_config_serializers_default_semantic_off_and_persist_opt_in():
    opt_in = AgentccOrgConfigWriteSerializer(
        data={
            "cache": {
                "enabled": True,
                "default_ttl": "10m",
                "semantic": {"enabled": True, "threshold": 0.93},
            }
        }
    )
    assert opt_in.is_valid(), opt_in.errors
    assert opt_in.validated_data["cache"]["semantic"] == {
        "enabled": True,
        "threshold": 0.93,
    }

    default_write = AgentccOrgConfigWriteSerializer(data={"cache": {"enabled": True}})
    assert default_write.is_valid(), default_write.errors
    assert default_write.validated_data["cache"]["semantic"] == {"enabled": False}

    org = Organization.objects.create(name="Semantic Cache Default Org")
    stored = AgentccOrgConfig.objects.create(
        organization=org,
        version=1,
        is_active=True,
        cache={"enabled": True, "default_ttl": 300},
    )
    represented = AgentccOrgConfigSerializer(stored).data
    assert represented["cache"]["semantic"] == {"enabled": False}

    # Legacy stored row with out-of-range threshold (< 0.50) stays loadable
    # while dropping the invalid threshold instead of exposing/applying 0.25.
    legacy = AgentccOrgConfig.objects.create(
        organization=org,
        version=2,
        is_active=False,
        cache={
            "enabled": True,
            "default_ttl": 300,
            "semantic": {"enabled": True, "threshold": 0.25},
        },
    )
    legacy_repr = AgentccOrgConfigSerializer(legacy).data
    assert legacy_repr["cache"]["semantic"] == {"enabled": True}


@pytest.mark.parametrize("raw_enabled", ["false", "0", "no", "true", 1, 0, None])
def test_normalize_semantic_config_does_not_coerce_non_bool_enabled(raw_enabled):
    normalized = _normalize_semantic_config({"enabled": raw_enabled})
    assert normalized["enabled"] is False
    assert normalize_cache_config(
        {"enabled": True, "semantic": {"enabled": raw_enabled}}
    )["semantic"] == {"enabled": False}


@pytest.mark.parametrize("bad_enabled", ["false", "0", "no", 1, 0, None, "true"])
def test_write_serializer_rejects_non_bool_semantic_enabled(bad_enabled):
    serializer = AgentccOrgConfigWriteSerializer(
        data={
            "cache": {
                "enabled": True,
                "default_ttl": "5m",
                "semantic": {"enabled": bad_enabled},
            }
        }
    )
    assert not serializer.is_valid()
    assert "cache" in serializer.errors


@pytest.mark.django_db
@pytest.mark.parametrize("bad_enabled", ["false", "0", "no", 1])
def test_org_config_api_rejects_non_bool_semantic_enabled(auth_client, bad_enabled):
    response = auth_client.post(
        "/agentcc/org-configs/",
        {
            "cache": {
                "enabled": True,
                "default_ttl": 300,
                "semantic": {"enabled": bad_enabled},
            }
        },
        format="json",
    )
    assert response.status_code == 400
    assert not AgentccOrgConfig.no_workspace_objects.exists()
