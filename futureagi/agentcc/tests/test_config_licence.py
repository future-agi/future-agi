"""Data masking, Protect and audit export need a licence to turn on, on every
route that makes a config version active, and only to turn on."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from accounts.models.user import OrgApiKey
from agentcc.models import AgentccAPIKey, AgentccGuardrailPolicy, AgentccOrgConfig
from agentcc.services.config_licence import require_licence_to_turn_on
from agentcc.services.config_push import OrgConfigRejected
from tfc import ee_gating
from tfc.capabilities import service
from tfc.capabilities import testing as capability_testing
from tfc.licensing.types import (
    DeploymentFlavor,
    DeploymentLocation,
    LicenseSnapshot,
    LicenseState,
    LicenseType,
)

preserve_capability_service = capability_testing.preserve_capability_service
pytestmark = [
    pytest.mark.integration,
    pytest.mark.api,
    pytest.mark.usefixtures("preserve_capability_service"),
]

# Taken at import, before the package's fixture allows the three features.
CHECK_EE_FEATURE = ee_gating.check_ee_feature

GATEWAY = "/agentcc/gateways/default"
FULL_SAVE = "/agentcc/org-configs/"
CONSOLE_SAVE = f"{GATEWAY}/update-config/"
both_routes = pytest.mark.parametrize(
    "url", [FULL_SAVE, CONSOLE_SAVE], ids=["full save", "console save"]
)

PATTERN = {"name": "badge", "pattern": "B-[0-9]+"}
MASKING = {"enabled": True, "mode": "patterns", "redact_patterns": [PATTERN]}
AUDIT = {"enabled": True, "min_severity": "warn", "sinks": [{"type": "stdout"}]}
CHECK = {
    "enabled": True,
    "action": "block",
    "confidence_threshold": 0.8,
    "config": {"provider": "futureagi", "eval_ids": ["1"]},
}


def _protect(**changes):
    return {"checks": {"futureagi-eval": {**CHECK, **changes}}}


# section, feature, name, on, on with another setting, off with settings kept
FEATURES = [
    pytest.param(
        "privacy",
        "data_masking",
        "Data Masking",
        MASKING,
        {**MASKING, "redact_patterns": [PATTERN, {"name": "b", "pattern": "C"}]},
        {**MASKING, "enabled": False},
        id="data masking",
    ),
    pytest.param(
        "guardrails",
        "protect",
        "Protect",
        _protect(),
        _protect(confidence_threshold=0.5),
        _protect(enabled=False),
        id="protect",
    ),
    pytest.param(
        "audit",
        "audit_logs",
        "Audit Logs",
        AUDIT,
        {**AUDIT, "min_severity": "error"},
        {**AUDIT, "enabled": False},
        id="audit export",
    ),
]
each_feature = pytest.mark.parametrize("section,feature,name,on,changed,off", FEATURES)


@pytest.fixture(autouse=True)
def _gateway(organization):
    # A Future AGI check runs with the organization's system key.
    OrgApiKey.no_workspace_objects.create(
        organization=organization,
        api_key="fi-system-key",
        secret_key="fi-system-secret",
        type="system",
        enabled=True,
    )
    with (
        patch("agentcc.views.gateway.push_org_config", return_value=True),
        patch(
            "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
            return_value=True,
        ),
    ):
        yield


@pytest.fixture
def licence(monkeypatch):
    """Use the real check, on an install whose licence has ``features``."""
    monkeypatch.setattr(ee_gating, "check_ee_feature", CHECK_EE_FEATURE)

    def install(*features):
        now = datetime.now(UTC)
        snapshot = LicenseSnapshot(
            state=LicenseState.ACTIVE,
            license_type=LicenseType.PRODUCTION,
            license_id="lic_test",
            issued_to="Test",
            band="enterprise",
            features=frozenset(features),
            validated_at=now,
            expires_at=now + timedelta(days=30),
        )
        service.configure(
            flavor=DeploymentFlavor.SELF_HOSTED_EE,
            location=DeploymentLocation.SELF_HOSTED,
            license_resolver=SimpleNamespace(get_snapshot=lambda: snapshot),
        )

    install()
    return install


@pytest.fixture
def open_source(licence):
    service.configure(
        flavor=DeploymentFlavor.OSS,
        location=DeploymentLocation.SELF_HOSTED,
        license_resolver=None,
    )


def _store(organization, version=1, is_active=True, **sections):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=version, is_active=is_active, **sections
    )


def _active(organization):
    return AgentccOrgConfig.no_workspace_objects.filter(
        organization=organization, is_active=True, deleted=False
    ).first()


def _post(client, url, body):
    return client.post(url, body, format="json")


def _assert_refused(response, feature, code="LICENSE_FEATURE_MISSING"):
    assert response.status_code == 402, response.content
    body = response.json()
    assert body["upgrade_required"] is True
    # The console picks its words by this code.
    assert body["code"] == code
    assert body["error"]["detail"]["feature"] == feature


@both_routes
@each_feature
@pytest.mark.parametrize("stored", ["nothing", "off"])
def test_turning_on_needs_the_licence(
    auth_client,
    organization,
    licence,
    url,
    section,
    feature,
    name,
    on,
    changed,
    off,
    stored,
):
    if stored == "off":
        _store(organization, **{section: off})

    response = _post(auth_client, url, {section: on})

    _assert_refused(response, feature)
    assert response.json()["message"] == (
        f"{name} isn't included in this Enterprise license."
    )
    active = _active(organization)
    if stored == "off":
        assert active.version == 1
        assert getattr(active, section) == off
    else:
        assert active is None

    licence(feature)
    response = _post(auth_client, url, {section: on})

    assert response.status_code == 200, response.content
    assert getattr(_active(organization), section)


@both_routes
def test_on_in_another_spelling_the_gateway_accepts_needs_the_licence(
    auth_client, organization, licence, url
):
    privacy = {**MASKING, "enabled": "true"}

    _assert_refused(_post(auth_client, url, {"privacy": privacy}), "data_masking")


@each_feature
def test_both_routes_give_the_same_answer(
    auth_client, organization, open_source, section, feature, name, on, changed, off
):
    full, console = (
        _post(auth_client, url, {section: on}) for url in (FULL_SAVE, CONSOLE_SAVE)
    )

    _assert_refused(full, feature, code="EE_CODE_UNAVAILABLE")
    assert full.json()["message"] == f"{name} is not available."
    assert (console.status_code, console.json()) == (full.status_code, full.json())


@both_routes
@each_feature
@pytest.mark.parametrize("change", ["unchanged", "changed", "off"])
def test_a_feature_that_is_on_can_be_kept_changed_and_turned_off(
    auth_client,
    organization,
    licence,
    url,
    section,
    feature,
    name,
    on,
    changed,
    off,
    change,
):
    _store(organization, **{section: on})
    sent = {"unchanged": on, "changed": changed, "off": off}[change]

    response = _post(auth_client, url, {section: sent})

    assert response.status_code == 200, response.content
    active = _active(organization)
    assert active.version == 2
    if section == "guardrails":
        saved, sent = (
            {
                k: v["checks"]["futureagi-eval"][k]
                for k in ("enabled", "confidence_threshold")
            }
            for v in (active.guardrails, sent)
        )
        assert saved == sent
    else:
        assert getattr(active, section) == sent


@each_feature
def test_a_console_save_of_another_section_is_not_checked(
    auth_client, organization, licence, section, feature, name, on, changed, off
):
    _store(organization, **{section: on})

    response = _post(auth_client, CONSOLE_SAVE, {"tool_policy": {"enabled": True}})

    assert response.status_code == 200, response.content
    assert getattr(_active(organization), section) == on


@both_routes
def test_an_audit_section_sent_back_as_read_is_unchanged(
    auth_client, organization, licence, url
):
    secret = "Bearer synthetic-audit-token"
    sink = {
        "type": "webhook",
        "url": "https://siem.example/ingest",
        "headers": {"Authorization": secret},
    }
    stored = {"enabled": True, "sinks": [sink]}
    _store(organization, audit=stored)
    read = auth_client.get(f"{FULL_SAVE}active/").json()["result"]["audit"]
    assert secret not in str(read)

    response = _post(auth_client, url, {"audit": read})

    assert response.status_code == 200, response.content
    assert _active(organization).audit == stored


@both_routes
@pytest.mark.parametrize(
    "guardrails",
    [
        {"checks": {"tone": CHECK}},
        {"checks": [{**CHECK, "name": "futureagi-eval"}]},
        {"rules": [{**CHECK, "name": "tone"}]},
        {
            "checks": [{"name": "pii-detection", "enabled": True, "config": {}}],
            "rules": [{**CHECK, "name": "tone"}],
        },
        {
            "checks": {},
            "key_policies": [
                {"id": "p1", "key_ids": ["gw-key"], "checks": {"tone": CHECK}}
            ],
        },
    ],
    ids=["own name", "list", "rule", "rule beside a list", "key policy"],
)
def test_each_stored_shape_of_a_protect_check_needs_the_licence(
    auth_client, organization, licence, url, guardrails
):
    AgentccAPIKey.no_workspace_objects.create(
        organization=organization, gateway_key_id="gw-key", name="key"
    )

    _assert_refused(_post(auth_client, url, {"guardrails": guardrails}), "protect")

    assert _active(organization) is None
    # The policy that holds a guardrail's secrets is not left behind.
    assert not AgentccGuardrailPolicy.no_workspace_objects.filter(
        organization=organization
    ).exists()


@both_routes
def test_other_guardrails_need_no_licence(auth_client, organization, licence, url):
    checks = {
        "pii-detection": {"enabled": True, "action": "block", "config": {}},
        "input-validation": {**CHECK, "config": {"provider": "futureagi"}},
        "futureagi-eval": {**CHECK, "enabled": False},
    }

    response = _post(auth_client, url, {"guardrails": {"checks": checks}})

    assert response.status_code == 200, response.content


def test_guardrails_that_cannot_be_read_are_refused(organization, licence):
    """A key policy table replaces the inline policies of a push, so the
    section can hold inline ones that the validation of the push never reads."""
    config = AgentccOrgConfig(
        organization=organization, guardrails={**_protect(), "key_policies": "x"}
    )

    with pytest.raises(OrgConfigRejected, match="guardrails section cannot be read"):
        require_licence_to_turn_on(None, config)


@each_feature
def test_a_full_save_that_leaves_a_section_out_turns_it_off(
    auth_client, organization, licence, section, feature, name, on, changed, off
):
    _store(organization, **{section: on})

    response = _post(auth_client, FULL_SAVE, {"cost_tracking": {"enabled": True}})

    assert response.status_code == 200, response.content
    assert getattr(_active(organization), section) == {}


@each_feature
def test_a_full_save_with_a_null_section_changes_nothing(
    auth_client, organization, licence, section, feature, name, on, changed, off
):
    _store(organization, **{section: on})

    response = _post(auth_client, FULL_SAVE, {section: None})

    assert response.status_code == 400, response.content
    active = _active(organization)
    assert active.version == 1
    assert getattr(active, section) == on


@pytest.mark.parametrize(
    "path,body",
    [
        ("toggle-guardrail", {"enabled": True}),
        ("update-guardrail", {"config": {"enabled": True}}),
    ],
)
def test_the_guardrail_routes_need_the_licence_to_turn_protect_on(
    auth_client, organization, licence, path, body
):
    _store(organization, guardrails=_protect(enabled=False))
    url = f"{GATEWAY}/{path}/"
    body = {"name": "futureagi-eval", **body}

    _assert_refused(_post(auth_client, url, body), "protect")
    assert _active(organization).guardrails == _protect(enabled=False)

    licence("protect")
    response = _post(auth_client, url, body)
    assert response.status_code == 200, response.content


@each_feature
def test_a_rollback_needs_the_licence_only_to_turn_on(
    auth_client, organization, licence, section, feature, name, on, changed, off
):
    old = _store(organization, version=1, is_active=False, **{section: on})
    current = _store(organization, version=2, **{section: off})
    url = f"{FULL_SAVE}{old.id}/activate/"

    _assert_refused(_post(auth_client, url, {}), feature)
    assert _active(organization).version == 2

    AgentccOrgConfig.no_workspace_objects.filter(pk=current.pk).update(
        **{section: changed}
    )
    response = _post(auth_client, url, {})
    assert response.status_code == 200, response.content
    assert _active(organization).version == 1
