"""Cloud checks all routes that turn on data masking, Protect or audit export.
Self-hosted installs check the full save, and audit export on all routes.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.user import OrgApiKey
from agentcc.models import AgentccAPIKey, AgentccGuardrailPolicy, AgentccOrgConfig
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
SELF_HOSTED_CONSOLE_FREE = [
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
]
FEATURES = [
    *SELF_HOSTED_CONSOLE_FREE,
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
def real_check(monkeypatch):
    monkeypatch.setattr(ee_gating, "check_ee_feature", CHECK_EE_FEATURE)


@pytest.fixture
def plan(real_check):
    """The cloud, with a plan that has ``features``."""

    def install(*features):
        service.configure(
            flavor=DeploymentFlavor.CLOUD,
            location=DeploymentLocation.CLOUD,
            cloud_plan_resolver=SimpleNamespace(
                has_feature=lambda org_id, feature_id: feature_id in features,
                get_upgrade_cta=lambda org_id, feature_id: None,
            ),
        )

    install()
    return install


@pytest.fixture
def licence(real_check):
    """A self-hosted install whose licence has ``features``."""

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
def open_source(real_check):
    service.configure(
        flavor=DeploymentFlavor.OSS,
        location=DeploymentLocation.SELF_HOSTED,
        license_resolver=None,
    )


@pytest.fixture(params=["licence", "open_source"])
def self_hosted(request):
    """Each self-hosted install that has none of the three features."""
    request.getfixturevalue(request.param)


@pytest.fixture(params=["plan", "licence", "open_source"])
def without_the_feature(request):
    """Each install that has none of the three features."""
    request.getfixturevalue(request.param)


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


def _assert_refused(response, feature, code="PLAN_FEATURE_MISSING"):
    assert response.status_code == 402, response.content
    body = response.json()
    assert body["upgrade_required"] is True
    # The console picks its words by this code.
    assert body["code"] == code
    assert body["error"]["detail"]["feature"] == feature


@both_routes
@each_feature
@pytest.mark.parametrize("stored", ["nothing", "off"])
def test_turning_on_needs_the_plan(
    auth_client,
    organization,
    plan,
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
    assert response.json()["message"] == (f"{name} isn't included in your plan.")
    active = _active(organization)
    if stored == "off":
        assert active.version == 1
        assert getattr(active, section) == off
    else:
        assert active is None

    plan(feature)
    response = _post(auth_client, url, {section: on})

    assert response.status_code == 200, response.content
    assert getattr(_active(organization), section)


@both_routes
def test_an_invalid_setting_beside_the_feature_is_refused_first(
    auth_client, organization, plan, url
):
    privacy = {**MASKING, "no_such_setting": True}

    response = _post(auth_client, url, {"privacy": privacy})

    assert response.status_code == 400, response.content
    assert _active(organization) is None


@both_routes
def test_on_in_another_spelling_the_gateway_accepts_needs_the_plan(
    auth_client, organization, plan, url
):
    privacy = {**MASKING, "enabled": "true"}

    _assert_refused(_post(auth_client, url, {"privacy": privacy}), "data_masking")


@each_feature
def test_both_routes_give_the_same_answer(
    auth_client, organization, plan, section, feature, name, on, changed, off
):
    full, console = (
        _post(auth_client, url, {section: on}) for url in (FULL_SAVE, CONSOLE_SAVE)
    )

    _assert_refused(full, feature)
    assert (console.status_code, console.json()) == (full.status_code, full.json())


@both_routes
@each_feature
@pytest.mark.parametrize("change", ["unchanged", "changed", "off"])
def test_a_feature_that_is_on_can_be_kept_changed_and_turned_off(
    auth_client,
    organization,
    without_the_feature,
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
    auth_client, organization, plan, section, feature, name, on, changed, off
):
    _store(organization, **{section: on})

    response = _post(auth_client, CONSOLE_SAVE, {"tool_policy": {"enabled": True}})

    assert response.status_code == 200, response.content
    assert getattr(_active(organization), section) == on


@both_routes
def test_an_audit_section_sent_back_as_read_is_unchanged(
    auth_client, organization, plan, url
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
def test_each_stored_shape_of_a_protect_check_needs_the_plan(
    auth_client, organization, plan, url, guardrails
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


@pytest.fixture
def saved_key_policy(organization):
    """A key policy saved on its own. A push sends it in place of the key
    policies in the config, so the gateway accepts a config whose own ones it
    could not read."""
    key = AgentccAPIKey.no_workspace_objects.create(
        organization=organization, gateway_key_id="gw-key", name="key"
    )
    AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=organization,
        name="secrets",
        scope="key",
        applied_keys=[str(key.id)],
        checks=[{"name": "secret-detection", "action": "block"}],
        runs_on_gateway=True,
    )


UNREADABLE = {**_protect(), "key_policies": "none"}


@both_routes
def test_protect_beside_key_policies_that_cannot_be_read_needs_the_plan(
    auth_client, organization, plan, saved_key_policy, url
):
    _assert_refused(_post(auth_client, url, {"guardrails": UNREADABLE}), "protect")
    assert _active(organization) is None

    plan("protect")
    response = _post(auth_client, url, {"guardrails": UNREADABLE})
    assert response.status_code == 200, response.content


def test_a_self_hosted_console_save_beside_unreadable_key_policies_needs_no_licence(
    auth_client, organization, self_hosted, saved_key_policy
):
    response = _post(auth_client, CONSOLE_SAVE, {"guardrails": UNREADABLE})

    assert response.status_code == 200, response.content


@both_routes
def test_other_guardrails_need_no_plan(auth_client, organization, plan, url):
    checks = {
        "pii-detection": {"enabled": True, "action": "block", "config": {}},
        "input-validation": {**CHECK, "config": {"provider": "futureagi"}},
        "futureagi-eval": {**CHECK, "enabled": False},
    }

    response = _post(auth_client, url, {"guardrails": {"checks": checks}})

    assert response.status_code == 200, response.content


@each_feature
def test_a_full_save_that_leaves_a_section_out_turns_it_off(
    auth_client, organization, plan, section, feature, name, on, changed, off
):
    _store(organization, **{section: on})

    response = _post(auth_client, FULL_SAVE, {"cost_tracking": {"enabled": True}})

    assert response.status_code == 200, response.content
    saved = getattr(_active(organization), section)
    assert not saved.get("enabled")
    assert not saved.get("checks")


@each_feature
def test_a_full_save_with_a_null_section_changes_nothing(
    auth_client, organization, plan, section, feature, name, on, changed, off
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
def test_the_guardrail_routes_need_the_plan_to_turn_protect_on(
    auth_client, organization, plan, path, body
):
    _store(organization, guardrails=_protect(enabled=False))
    url = f"{GATEWAY}/{path}/"
    body = {"name": "futureagi-eval", **body}

    _assert_refused(_post(auth_client, url, body), "protect")
    assert _active(organization).guardrails == _protect(enabled=False)

    plan("protect")
    response = _post(auth_client, url, body)
    assert response.status_code == 200, response.content


@each_feature
def test_a_rollback_needs_the_plan_only_to_turn_on(
    auth_client, organization, plan, section, feature, name, on, changed, off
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


@each_feature
def test_a_self_hosted_full_save_still_needs_the_licence_to_turn_on(
    auth_client, organization, licence, section, feature, name, on, changed, off
):
    _store(organization, **{section: off})

    response = _post(auth_client, FULL_SAVE, {section: on})

    _assert_refused(response, feature, code="LICENSE_FEATURE_MISSING")
    assert response.json()["message"] == (
        f"{name} isn't included in this Enterprise license."
    )
    assert _active(organization).version == 1

    licence(feature)
    response = _post(auth_client, FULL_SAVE, {section: on})
    assert response.status_code == 200, response.content


@pytest.mark.parametrize("stored", [False, True])
def test_self_hosted_console_requires_audit_logs_to_enable_export(
    auth_client: APIClient,
    organization: Organization,
    licence: Callable[..., None],
    stored: bool,
) -> None:
    if stored:
        _store(organization, audit={**AUDIT, "enabled": False})

    response = _post(auth_client, CONSOLE_SAVE, {"audit": AUDIT})

    _assert_refused(response, "audit_logs", code="LICENSE_FEATURE_MISSING")
    if stored:
        assert _active(organization).version == 1
        assert _active(organization).audit["enabled"] is False
    else:
        assert _active(organization) is None

    licence("audit_logs")
    response = _post(auth_client, CONSOLE_SAVE, {"audit": AUDIT})
    assert response.status_code == 200, response.content
    assert _active(organization).audit["enabled"] is True


def test_oss_console_refuses_audit_export(
    auth_client: APIClient, organization: Organization, open_source: None
) -> None:
    response = _post(auth_client, CONSOLE_SAVE, {"audit": AUDIT})

    _assert_refused(response, "audit_logs", code="EE_CODE_UNAVAILABLE")
    assert _active(organization) is None


@pytest.mark.parametrize(
    "section,feature,name,on,changed,off", SELF_HOSTED_CONSOLE_FREE
)
@pytest.mark.parametrize("stored", ["nothing", "off"])
def test_a_self_hosted_console_save_turns_on_without_a_licence(
    auth_client,
    organization,
    self_hosted,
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

    response = _post(auth_client, CONSOLE_SAVE, {section: on})

    assert response.status_code == 200, response.content
    assert getattr(_active(organization), section)


@pytest.mark.parametrize(
    "path,body",
    [
        ("toggle-guardrail", {"enabled": True}),
        ("update-guardrail", {"config": {"enabled": True}}),
    ],
)
def test_self_hosted_guardrail_routes_turn_protect_on_without_a_licence(
    auth_client, organization, self_hosted, path, body
):
    _store(organization, guardrails=_protect(enabled=False))

    response = _post(
        auth_client, f"{GATEWAY}/{path}/", {"name": "futureagi-eval", **body}
    )

    assert response.status_code == 200, response.content
    checks = _active(organization).guardrails["checks"]
    assert checks["futureagi-eval"]["enabled"] is True


@pytest.mark.parametrize(
    "section,feature,name,on,changed,off", SELF_HOSTED_CONSOLE_FREE
)
def test_a_self_hosted_rollback_turns_on_without_a_licence(
    auth_client, organization, self_hosted, section, feature, name, on, changed, off
):
    old = _store(organization, version=1, is_active=False, **{section: on})
    _store(organization, version=2, **{section: off})

    response = _post(auth_client, f"{FULL_SAVE}{old.id}/activate/", {})

    assert response.status_code == 200, response.content
    assert _active(organization).version == 1


AUDIT_OFF = {**AUDIT, "enabled": False}


@pytest.mark.parametrize("current", [None, {}, AUDIT_OFF], ids=["none", "empty", "off"])
def test_a_self_hosted_rollback_needs_the_licence_to_turn_on_audit_export(
    auth_client: APIClient,
    organization: Organization,
    licence: Callable[..., None],
    current: dict[str, object] | None,
) -> None:
    old = _store(organization, version=1, is_active=False, audit=AUDIT)
    if current is not None:
        _store(organization, version=2, audit=current)
    url = f"{FULL_SAVE}{old.id}/activate/"

    response = _post(auth_client, url, {})

    _assert_refused(response, "audit_logs", code="LICENSE_FEATURE_MISSING")
    active = _active(organization)
    if current is None:
        assert active is None
    else:
        assert active.version == 2
        assert active.audit == current

    licence("audit_logs")
    response = _post(auth_client, url, {})
    assert response.status_code == 200, response.content
    assert _active(organization).version == 1
    assert _active(organization).audit == AUDIT


@pytest.mark.parametrize("route", ["full save", "console save", "rollback"])
def test_every_route_refuses_audit_export_when_no_licence_is_installed(
    auth_client: APIClient,
    organization: Organization,
    real_check: None,
    route: str,
) -> None:
    service.configure(
        flavor=DeploymentFlavor.SELF_HOSTED_EE,
        location=DeploymentLocation.SELF_HOSTED,
        license_resolver=SimpleNamespace(
            get_snapshot=lambda: LicenseSnapshot(state=LicenseState.MISSING)
        ),
    )
    old = _store(organization, version=1, is_active=False, audit=AUDIT)
    _store(organization, version=2, audit=AUDIT_OFF)
    url, body = {
        "full save": (FULL_SAVE, {"audit": AUDIT}),
        "console save": (CONSOLE_SAVE, {"audit": AUDIT}),
        "rollback": (f"{FULL_SAVE}{old.id}/activate/", {}),
    }[route]

    response = _post(auth_client, url, body)

    _assert_refused(response, "audit_logs", code="LICENSE_MISSING")
    assert _active(organization).version == 2


@pytest.mark.parametrize(
    "current,restored",
    [
        pytest.param(AUDIT, {**AUDIT, "min_severity": "error"}, id="stays on"),
        pytest.param(AUDIT, AUDIT_OFF, id="turned off"),
        pytest.param(AUDIT_OFF, {}, id="stays off"),
    ],
)
def test_a_self_hosted_rollback_keeps_or_turns_off_audit_export_without_a_licence(
    auth_client: APIClient,
    organization: Organization,
    self_hosted: None,
    current: dict[str, object],
    restored: dict[str, object],
) -> None:
    old = _store(organization, version=1, is_active=False, audit=restored)
    _store(organization, version=2, audit=current)

    response = _post(auth_client, f"{FULL_SAVE}{old.id}/activate/", {})

    assert response.status_code == 200, response.content
    assert _active(organization).version == 1
    assert _active(organization).audit == restored


@both_routes
def test_audit_export_on_in_another_spelling_needs_the_self_hosted_licence(
    auth_client: APIClient, organization: Organization, self_hosted: None, url: str
) -> None:
    response = _post(auth_client, url, {"audit": {"enabled": "true"}})

    assert response.status_code == 402, response.content
    assert response.json()["error"]["detail"]["feature"] == "audit_logs"
    assert _active(organization) is None


@pytest.mark.parametrize(
    "guardrails",
    [
        {"checks": {"tone": CHECK}},
        {"rules": [{**CHECK, "name": "tone"}]},
        {
            "checks": {},
            "key_policies": [
                {"id": "p1", "key_ids": ["gw-key"], "checks": {"tone": CHECK}}
            ],
        },
    ],
    ids=["own name", "rule", "key policy"],
)
def test_a_self_hosted_full_save_of_a_check_under_another_name_needs_no_licence(
    auth_client, organization, self_hosted, guardrails
):
    AgentccAPIKey.no_workspace_objects.create(
        organization=organization, gateway_key_id="gw-key", name="key"
    )

    response = _post(auth_client, FULL_SAVE, {"guardrails": guardrails})

    assert response.status_code == 200, response.content
    assert _active(organization).guardrails
