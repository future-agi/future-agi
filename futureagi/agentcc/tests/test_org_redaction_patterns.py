"""Saving redaction patterns refuses the ones the gateway cannot run."""

from unittest.mock import patch

import pytest

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.serializers.org_config import privacy_patterns_error
from agentcc.services import siem_redactor

UPDATE_CONFIG = "/agentcc/gateways/default/update-config/"
ORG_CONFIGS = "/agentcc/org-configs/"
CARD = r"(?<!\d)\d{16}(?!\d)"

# Both lists are compiled with Go's regexp in redactor_invalid_pattern_test.go.
REFUSED = [
    CARD,
    r"(a)\1",
    "(unclosed",
    "[unclosed",
    "a++",
    "a{2}+",
    "(?>a)",
    "(?#note)a",
    "(?x)a",
    "(a)?(?(1)b|c)",
    r"a\Z",
    r"\u0041",
    "a{5000}",
    "a{1,1001}",
    r"\h*\d{16}",
    r"\Kfoo",
    r"[a\b]",
    "a{2,1}",
    "a**",
    "a{2}{3}",
    "*a",
    "a|*b",
    "(?i)*a",
    r"\C",
    r"a\E",
    r"\é",
]
ACCEPTED = [
    r"\d{3}-\d{2}-\d{4}",
    r"[\w.+-]+@[\w-]+\.[\w.-]+",
    "(?i)secret",
    r"(?i:key)=\S+",
    "(?s-i)a.b",
    r"(?P<id>\d+)",
    r"(?<id>\d+)",
    r"\++1",
    "[*+]+",
    r"\\Z",
    "a{1000}",
    "[{5000}]",
    r"\Q(?>a++\E",
    r"\p{L}+",
    r"\x{2014}",
    r"\x{41}{2}",
    r"[\x{41}-\x{5A}]",
    r"\_",
    "a+?b",
    "^*a",
    "a*(?i)*",
    "a{,5}",
    "a{01}*",
    "(a|b)*",
]


@pytest.fixture(autouse=True)
def _no_gateway():
    with (
        patch("agentcc.views.gateway.push_org_config", return_value=True),
        patch(
            "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
            return_value=True,
        ),
    ):
        yield


def _privacy(*patterns, **extra):
    entries = [{"name": f"p{i}", "pattern": p} for i, p in enumerate(patterns)]
    return {"enabled": True, "redact_patterns": entries, **extra}


def _store(user, privacy, version=1, is_active=True):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization,
        version=version,
        is_active=is_active,
        privacy=privacy,
    )


def _active(user):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True, deleted=False
    )


@pytest.mark.parametrize("pattern", REFUSED)
def test_refused_pattern_is_named(pattern):
    error = privacy_patterns_error(_privacy("secret", pattern))
    assert error is not None and "'p1'" in error


def test_siem_export_applies_a_saved_pattern_that_python_runs():
    redactor = siem_redactor.from_privacy(_privacy(CARD))
    assert redactor.redacts("4111111111111111")
    assert not redactor.redacts("researcher")


def test_siem_export_redacts_all_for_a_pattern_python_cannot_compile():
    redactor = siem_redactor.from_privacy(_privacy("(unclosed"))
    assert redactor is siem_redactor.REDACT_ALL


@pytest.mark.parametrize("pattern", ACCEPTED)
def test_pattern_the_gateway_runs_is_accepted(pattern):
    assert privacy_patterns_error(_privacy(pattern)) is None


def test_a_pattern_without_a_name_is_numbered():
    privacy = {"enabled": True, "redact_patterns": [{"pattern": "a"}, {"pattern": "*"}]}
    assert "Redaction pattern number 2 cannot run" in privacy_patterns_error(privacy)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("url", [UPDATE_CONFIG, ORG_CONFIGS])
def test_save_refuses_a_bad_pattern(auth_client, user, url):
    _store(user, {})
    response = auth_client.post(url, {"privacy": _privacy(CARD)}, format="json")
    assert response.status_code == 400, response.json()
    assert "Redaction pattern 'p0'" in str(response.json())
    assert _active(user).version == 1


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "privacy_patch",
    [
        {"enabled": False},
        {"mode": "none"},
        {"mode": "full"},
        {"redact_patterns": [{"name": "card", "pattern": r"\b\d{16}\b"}]},
        {"redact_patterns": []},
    ],
    ids=["turn off", "mode none", "mode full", "correct", "remove"],
)
def test_a_stored_bad_pattern_can_be_repaired(auth_client, user, privacy_patch):
    _store(user, _privacy(CARD))
    response = auth_client.post(
        UPDATE_CONFIG, {"privacy": privacy_patch}, format="json"
    )
    assert response.status_code == 200, response.json()
    assert _active(user).version == 2


@pytest.mark.integration
@pytest.mark.api
def test_a_stored_bad_pattern_does_not_block_another_section(auth_client, user):
    _store(user, _privacy(CARD))
    response = auth_client.post(
        UPDATE_CONFIG, {"routing": {"strategy": "round_robin"}}, format="json"
    )
    assert response.status_code == 200, response.json()


@pytest.mark.integration
@pytest.mark.api
def test_a_stored_bad_pattern_does_not_block_another_privacy_setting(auth_client, user):
    _store(user, _privacy(CARD))
    response = auth_client.post(
        UPDATE_CONFIG,
        {"privacy": {"retention": {"request_log_days": 400}}},
        format="json",
    )
    assert response.status_code == 200, response.json()
    saved = _active(user)
    assert saved.version == 2
    assert saved.privacy["redact_patterns"] == _privacy(CARD)["redact_patterns"]


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("url", [UPDATE_CONFIG, ORG_CONFIGS])
@pytest.mark.parametrize("added", [[], ["secret"]], ids=["same", "one more"])
def test_a_pattern_in_force_can_be_saved_again(auth_client, user, url, added):
    _store(user, _privacy(CARD))
    privacy = _privacy(CARD, *added)
    response = auth_client.post(url, {"privacy": privacy}, format="json")
    assert response.status_code < 300, response.json()
    saved = _active(user)
    assert saved.version == 2
    assert saved.privacy["redact_patterns"] == privacy["redact_patterns"]


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("url", [UPDATE_CONFIG, ORG_CONFIGS])
def test_a_new_bad_pattern_beside_one_in_force_is_refused(auth_client, user, url):
    _store(user, _privacy(CARD))
    response = auth_client.post(
        url, {"privacy": _privacy(CARD, r"(a)\1")}, format="json"
    )
    assert response.status_code == 400, response.json()
    assert "Redaction pattern 'p1'" in str(response.json())
    assert _active(user).version == 1


@pytest.mark.integration
@pytest.mark.api
def test_turning_bad_patterns_back_on_is_refused(auth_client, user):
    _store(user, _privacy(CARD, mode="full"))
    response = auth_client.post(
        UPDATE_CONFIG, {"privacy": {"mode": "patterns"}}, format="json"
    )
    assert response.status_code == 400, response.json()
    assert "Redaction pattern 'p0'" in str(response.json())


@pytest.mark.integration
@pytest.mark.api
def test_rolling_back_to_a_version_with_such_a_pattern_works(auth_client, user):
    old = _store(user, _privacy(CARD), version=1, is_active=False)
    _store(user, {}, version=2)
    response = auth_client.post(f"{ORG_CONFIGS}{old.id}/activate/")
    assert response.status_code == 200, response.json()
    assert _active(user).version == 1
