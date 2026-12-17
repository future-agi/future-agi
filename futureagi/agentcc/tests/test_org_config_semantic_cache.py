import pytest

from accounts.models import Organization
from agentcc.models import AgentccOrgConfig
from agentcc.org_config_defaults import default_cache_config, normalize_cache_config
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

    # Valid opt-in with threshold and extra stored keys is preserved.
    opted_in = normalize_cache_config(
        {
            "enabled": True,
            "default_ttl": 120,
            "semantic": {
                "enabled": True,
                "threshold": "0.92",
                "backend": "qdrant",
            },
        }
    )
    assert opted_in["semantic"] == {
        "enabled": True,
        "threshold": 0.92,
        "backend": "qdrant",
    }

    # Out-of-range or non-numeric threshold is dropped cleanly.
    bad_threshold = normalize_cache_config(
        {
            "enabled": True,
            "semantic": {"enabled": True, "threshold": 1.5},
        }
    )
    assert bad_threshold["semantic"] == {"enabled": True}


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
