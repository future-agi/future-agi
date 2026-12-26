"""Settings the gateway cannot use are refused with a message that says why."""

import json
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from agentcc.guardrail_expression import expression_error
from agentcc.models import (
    AgentccAPIKey,
    AgentccGuardrailPolicy,
    AgentccOrgConfig,
    AgentccProviderCredential,
    AgentccRequestLog,
)
from agentcc.models.custom_property import AgentccCustomPropertySchema
from integrations.services.credentials import CredentialManager

pytestmark = [pytest.mark.integration, pytest.mark.api]

GATEWAY = "/agentcc/gateways/default/"
UPDATE_CONFIG = f"{GATEWAY}update-config/"
UPDATE_PROVIDER = f"{GATEWAY}update-provider/"
SET_BUDGET = f"{GATEWAY}set-budget/"
ORG_CONFIGS = "/agentcc/org-configs/"
CREDENTIALS = "/agentcc/provider-credentials/"
PROPERTIES = "/agentcc/custom-properties/"
POLICIES = "/agentcc/guardrail-policies/"
MAX_LIMIT = 2_147_483_647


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


@pytest.fixture
def key(user):
    return AgentccAPIKey.no_workspace_objects.create(
        organization=user.organization, name="real-key", gateway_key_id="gk-1"
    )


def _store(user, **sections):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=user.organization, version=1, is_active=True, **sections
    )


def _active(user):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=user.organization, is_active=True, deleted=False
    )


def _refused(response, *words):
    assert response.status_code == 400, response.json()
    for word in words:
        assert word in str(response.json())


# --- cache lifetime ---


@pytest.mark.parametrize("url", [UPDATE_CONFIG, ORG_CONFIGS])
@pytest.mark.parametrize(
    "ttl", ["1h30m", "soon", "-5m", -1, True, 0.5, 9_223_372_037, "106752d"]
)
def test_unusable_cache_lifetime_is_refused(auth_client, user, url, ttl):
    _store(user)
    response = auth_client.post(url, {"cache": {"default_ttl": ttl}}, format="json")
    _refused(response, "cache lifetime", "90m", "Use 0 for the gateway's default")
    assert _active(user).version == 1


@pytest.mark.parametrize(
    "ttl",
    [
        "90m",
        "5m",
        "1h",
        "2d",
        "300",
        300,
        9_223_372_036,
        0,
        "0m",
        None,
        "",
    ],
)
def test_usable_cache_lifetime_is_saved(auth_client, user, ttl):
    _store(user)
    response = auth_client.post(
        UPDATE_CONFIG, {"cache": {"enabled": True, "default_ttl": ttl}}, format="json"
    )
    assert response.status_code == 200, response.json()


def test_stored_bad_lifetime_does_not_block_other_cache_changes(auth_client, user):
    _store(user, cache={"enabled": True, "default_ttl": "1h30m"})
    response = auth_client.post(
        UPDATE_CONFIG, {"cache": {"enabled": False}}, format="json"
    )
    assert response.status_code == 200, response.json()


def test_update_config_refuses_a_similarity_threshold_out_of_range(auth_client, user):
    _store(user)
    response = auth_client.post(
        UPDATE_CONFIG, {"cache": {"semantic": {"threshold": 0.1}}}, format="json"
    )
    _refused(response, "between 0.50 and 1.00")


# --- budgets ---


@pytest.mark.parametrize(
    "budgets",
    [
        {"org_limit": -1},
        {"hard_limit": {"limit": -1, "action": "block"}},
        {"hardLimit": {"limit": -1, "action": "block"}},
        {"keys": {"real-key": {"limit": -5}}},
        {"teams": {"core": {"limit": "-5"}}},
        {"users": {"u1": {"limit": 5, "per_model": {"gpt-4o": -1}}}},
    ],
)
@pytest.mark.parametrize("url", [UPDATE_CONFIG, ORG_CONFIGS])
def test_negative_budget_is_refused(auth_client, user, key, url, budgets):
    _store(user)
    response = auth_client.post(
        url, {"budgets": {"enabled": True, **budgets}}, format="json"
    )
    _refused(response, "must be a number of 0 or more")
    assert _active(user).version == 1


@pytest.mark.parametrize(
    "level,config,owner",
    [
        ("teams", lambda n: {"core": {"limit": n}}, "team 'core'"),
        ("org_limit", lambda n: {"limit": n}, "the organization"),
        ("hard_limit", lambda n: {"limit": n, "action": "block"}, "the organization"),
    ],
    ids=["team", "organization", "hard_limit"],
)
def test_set_budget_refuses_a_negative_limit(auth_client, user, level, config, owner):
    _store(user)
    body = {"level": level, "config": config(-5)}
    _refused(
        auth_client.post(SET_BUDGET, body, format="json"),
        f"{owner} must be a number of 0 or more",
    )
    body["config"] = config(0)
    assert auth_client.post(SET_BUDGET, body, format="json").status_code == 200


def test_stored_negative_budget_does_not_block_another_limit(auth_client, user):
    _store(user, budgets={"enabled": True, "org_limit": -1})
    response = auth_client.post(
        UPDATE_CONFIG, {"budgets": {"teams": {"core": {"limit": 5}}}}, format="json"
    )
    assert response.status_code == 200, response.json()


# --- providers ---


@pytest.mark.parametrize(
    "field",
    ["default_timeout", "default_timeout_seconds", "max_concurrent", "conn_pool_size"],
)
def test_provider_limit_over_the_column_size_names_the_field(auth_client, user, field):
    config = {"api_key": "sk-test", field: MAX_LIMIT + 1}
    response = auth_client.post(
        UPDATE_PROVIDER, {"name": "big", "config": config}, format="json"
    )
    _refused(response, f"{field}: Must be {MAX_LIMIT} or less.")
    config[field] = MAX_LIMIT
    response = auth_client.post(
        UPDATE_PROVIDER, {"name": "big", "config": config}, format="json"
    )
    assert response.status_code == 200, response.json()


def test_credential_routes_refuse_a_limit_over_the_column_size(auth_client, user):
    body = {
        "provider_name": "big",
        "credentials": {"api_key": "sk-test"},
        "max_concurrent": MAX_LIMIT + 1,
    }
    _refused(auth_client.post(CREDENTIALS, body, format="json"), "max_concurrent")
    cred = _credential(user, "sk-test")
    response = auth_client.patch(
        f"{CREDENTIALS}{cred.id}/", {"max_concurrent": MAX_LIMIT + 1}, format="json"
    )
    _refused(response, "max_concurrent")


def _credential(user, api_key):
    return AgentccProviderCredential.no_workspace_objects.create(
        organization=user.organization,
        provider_name="saved",
        encrypted_credentials=CredentialManager.encrypt({"api_key": api_key}),
        base_url="https://api.example.com/v1",
    )


NON_ASCII_KEY = "sk-\u2603-snow"


def test_non_ascii_provider_key_is_refused_at_save(auth_client, user):
    for url, body in (
        (UPDATE_PROVIDER, {"name": "new", "config": {"api_key": NON_ASCII_KEY}}),
        (
            CREDENTIALS,
            {"provider_name": "new", "credentials": {"api_key": NON_ASCII_KEY}},
        ),
    ):
        response = auth_client.post(url, body, format="json")
        _refused(response, "cannot be sent to the provider")
        assert "snow" not in response.content.decode()
    assert not AgentccProviderCredential.no_workspace_objects.exists()


def test_non_ascii_saved_key_is_refused_before_the_provider_is_called(
    auth_client, user
):
    cred = _credential(user, NON_ASCII_KEY)
    with patch("agentcc.views.provider_credential.build_ssrf_safe_session") as session:
        test = auth_client.post(f"{CREDENTIALS}{cred.id}/test/", {}, format="json")
    _refused(test, "not plain ASCII")
    session.assert_not_called()


# --- guardrails ---


def _input_validation(field, *patterns, **extra):
    return {"name": "input-validation", "config": {field: list(patterns)}, **extra}


def _save_policy(client, check, scope, key):
    return client.post(
        POLICIES,
        {
            "name": "patterns",
            "scope": scope,
            "mode": "enforce",
            "applied_keys": [str(key.id)] if scope == "key" else [],
            "checks": [check],
        },
        format="json",
    )


PATTERN_SAVES = {
    "key policy": lambda c, check, key: _save_policy(c, check, "key", key),
    "global policy": lambda c, check, key: _save_policy(c, check, "global", key),
    "update-config": lambda c, check, key: c.post(
        UPDATE_CONFIG, {"guardrails": {"rules": [check]}}, format="json"
    ),
    "full save": lambda c, check, key: c.post(
        ORG_CONFIGS, {"guardrails": {"rules": [check]}}, format="json"
    ),
    "update-guardrail": lambda c, check, key: c.post(
        f"{GATEWAY}update-guardrail/",
        {
            "name": check["name"],
            "config": {k: v for k, v in check.items() if k != "name"},
        },
        format="json",
    ),
}


@pytest.mark.parametrize("route", PATTERN_SAVES)
def test_empty_deny_pattern_is_refused(auth_client, user, key, route):
    _store(user)
    save = PATTERN_SAVES[route]
    bad = _input_validation("deny_patterns", "ok", "")
    _refused(
        save(auth_client, bad, key), "deny_patterns must not contain an empty pattern"
    )
    good = save(auth_client, _input_validation("deny_patterns", "ok"), key)
    assert good.status_code == 200, good.json()


@pytest.mark.parametrize("route", ["global policy", "update-config", "full save"])
def test_empty_pattern_in_a_check_turned_off_is_saved(auth_client, user, key, route):
    _store(user)
    check = _input_validation("deny_patterns", "", enabled=False)
    response = PATTERN_SAVES[route](auth_client, check, key)
    assert response.status_code == 200, response.json()


@pytest.mark.parametrize("scope", ["key", "global"])
def test_stored_empty_pattern_does_not_block_a_rename(auth_client, user, key, scope):
    policy = AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=user.organization,
        name="old",
        scope=scope,
        applied_keys=[str(key.id)] if scope == "key" else [],
        checks=[_input_validation("deny_patterns", "ok", "")],
    )
    response = auth_client.patch(
        f"{POLICIES}{policy.id}/", {"name": "new"}, format="json"
    )
    assert response.status_code == 200, response.json()


def test_policy_with_an_empty_require_pattern_is_renamed_with_its_checks(
    auth_client, user, key
):
    # The policy dialog sends every stored check on each save.
    checks = [_input_validation("require_patterns", "ok", "")]
    policy = AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=user.organization,
        name="old",
        scope="key",
        applied_keys=[str(key.id)],
        checks=checks,
    )
    response = auth_client.patch(
        f"{POLICIES}{policy.id}/", {"name": "new", "checks": checks}, format="json"
    )
    assert response.status_code == 200, response.json()


SAVED_RULES = json.loads(
    (
        Path(__file__).resolve().parents[3]
        / "agentcc-gateway/internal/guardrails/expression/testdata/saved_rules.json"
    ).read_text(encoding="utf-8")
)


@pytest.mark.parametrize("rule", SAVED_RULES["runs"])
def test_a_rule_that_the_gateway_runs_is_not_refused(rule):
    assert expression_error(rule) is None


@pytest.mark.parametrize("case", SAVED_RULES["refused"], ids=lambda case: case["rule"])
def test_a_rule_that_blocks_nothing_is_refused_with_its_place(case):
    assert expression_error(case["rule"]) == case["says"]


@pytest.mark.parametrize("rule", ["(", "[", "!", "len(", "request.model in ["])
def test_a_very_long_rule_is_read_at_once(rule):
    started = time.perf_counter()
    expression_error(rule * 5_000)
    assert time.perf_counter() - started < 2


def _rule(expression, **extra):
    config = {"expression": expression, "message": "Not here"}
    return {"name": "small-model-only", "action": "block", "config": config, **extra}


@pytest.mark.parametrize("route", PATTERN_SAVES)
@pytest.mark.parametrize(
    ("bad", "says"),
    [
        (_rule("request.model =="), "cannot run: a value is missing at the end"),
        (_rule("request.model = 'x'"), "at character 15"),
        (_rule(""), "it is empty"),
        (_rule(7), "it must be a text"),
        (_input_validation("deny_patterns", "ok", "(noon"), "deny_patterns[1] cannot"),
        (_input_validation("require_patterns", "(?=x)"), "require_patterns[0] cannot"),
    ],
    ids=["incomplete", "one =", "empty", "a number", "deny", "require"],
)
def test_a_check_that_would_never_act_is_refused(
    auth_client, user, key, route, bad, says
):
    _store(user)
    save = PATTERN_SAVES[route]
    if route == "key policy" and bad["name"] == "small-model-only":
        assert save(auth_client, bad, key).status_code == 400
        return
    answer = save(auth_client, bad, key)
    # A key policy has said this in its own words before.
    said = says if route != "key policy" else says.split("[")[0]
    _refused(answer, said, bad["name"] if route != "key policy" else "")
    assert not (_active(user).guardrails or {}).get("rules")


@pytest.mark.parametrize("route", [r for r in PATTERN_SAVES if r != "key policy"])
def test_a_rule_that_runs_is_saved(auth_client, user, key, route):
    _store(user)
    rule = _rule('(request.model === "x"')
    answer = PATTERN_SAVES[route](auth_client, rule, key)
    assert answer.status_code == 200, answer.json()


def test_a_broken_rule_is_saved_while_off_and_cannot_be_turned_on(
    auth_client, user, key
):
    _store(user)
    off = _rule("request.model ==", enabled=False)
    answer = PATTERN_SAVES["update-config"](auth_client, off, key)
    assert answer.status_code == 200, answer.json()
    toggle = f"{GATEWAY}toggle-guardrail/"
    body = {"name": off["name"], "enabled": True}
    _refused(
        auth_client.post(toggle, body, format="json"), "a value is missing at the end"
    )
    body["enabled"] = False
    assert auth_client.post(toggle, body, format="json").status_code == 200


@pytest.mark.parametrize("route", ["update-config", "full save"])
def test_an_old_broken_rule_does_not_block_another_change(
    auth_client, user, key, route
):
    old = _rule("request.model ==", enabled=True)
    _store(user, guardrails={"rules": [old]})
    url = UPDATE_CONFIG if route == "update-config" else ORG_CONFIGS
    second = _rule('request.model == "x"') | {"name": "second"}
    body = {"guardrails": {"rules": [old, second]}}
    answer = auth_client.post(url, body, format="json")
    assert answer.status_code == 200, answer.json()
    # Whoever looks at it is told, on every read.
    reason = "Check 'small-model-only': its expression cannot run: a value is missing"
    for read in (f"{GATEWAY}config/", f"{ORG_CONFIGS}{_active(user).pk}/"):
        (told,) = auth_client.get(read).json()["result"]["guardrail_unrunnable_checks"]
        assert told.startswith(reason)
    # With another mistake it is a rule that this save makes.
    changed = {"guardrails": {"rules": [_rule("request.model 'x'"), second]}}
    _refused(auth_client.post(url, changed, format="json"), "is not expected")


@pytest.mark.parametrize("route", ["policy", "update-config", "full save"])
def test_only_a_new_pattern_that_cannot_run_is_refused(auth_client, user, key, route):
    old = _input_validation("deny_patterns", "(noon", enabled=True)
    if route == "policy":
        policy = AgentccGuardrailPolicy.no_workspace_objects.create(
            organization=user.organization, name="old", scope="global", checks=[old]
        )
    else:
        _store(user, guardrails={"rules": [old]})

    def save(check):
        if route != "policy":
            return PATTERN_SAVES[route](auth_client, check, key)
        url = f"{POLICIES}{policy.id}/"
        return auth_client.patch(url, {"checks": [check]}, format="json")

    # The old one stays, also at another place in the list, and is not what is named.
    more = _input_validation("deny_patterns", "ok", "(noon", enabled=True)
    assert save(more).status_code == 200
    worse = _input_validation("deny_patterns", "(noon", "ok", "[a-", enabled=True)
    _refused(save(worse), "deny_patterns[2] cannot run")


def test_a_check_that_runs_is_not_named(auth_client, user):
    good = _rule('(request.model === "x"', enabled=True)
    off = _rule("request.model ==", enabled=False) | {"name": "off"}
    _store(user, guardrails={"rules": [good, off]})
    config = auth_client.get(f"{GATEWAY}config/").json()["result"]
    assert config["guardrail_unrunnable_checks"] == []


def test_a_policy_with_an_old_broken_rule_is_renamed_with_its_checks(
    auth_client, user, key
):
    # The policy dialog sends every stored check on each save.
    checks = [_rule("request.model ==", enabled=True)]
    policy = AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=user.organization, name="old", scope="global", checks=checks
    )
    url = f"{POLICIES}{policy.id}/"
    renamed = auth_client.patch(url, {"name": "new", "checks": checks}, format="json")
    assert renamed.status_code == 200, renamed.json()
    (told,) = auth_client.get(url).json()["result"]["guardrail_unrunnable_checks"]
    assert "its expression cannot run: a value is missing at the end" in told
    other = {"checks": [_rule("size(request.messages) > 0", enabled=True)]}
    _refused(auth_client.patch(url, other, format="json"), "is no function")


def test_stored_empty_pattern_does_not_block_another_check(auth_client, user):
    _store(
        user,
        guardrails={
            "checks": {
                "input-validation": {
                    "enabled": True,
                    "config": {"deny_patterns": [""]},
                }
            }
        },
    )
    response = auth_client.post(
        UPDATE_CONFIG,
        {"guardrails": {"checks": {"secret-detection": {"enabled": True}}}},
        format="json",
    )
    assert response.status_code == 200, response.json()


# --- custom properties ---


def test_duplicate_custom_property_names_the_field(auth_client, user):
    body = {"name": "team", "property_type": "string"}
    assert auth_client.post(PROPERTIES, body, format="json").status_code == 200
    duplicate = auth_client.post(PROPERTIES, body, format="json")
    _refused(duplicate, "A property with this name already exists.")
    assert "name" in duplicate.json()["result"]
    assert "unique_agentcc" not in duplicate.content.decode()

    other = AgentccCustomPropertySchema.no_workspace_objects.create(
        organization=user.organization, name="region", property_type="string"
    )
    rename = auth_client.patch(
        f"{PROPERTIES}{other.id}/", {"name": "team"}, format="json"
    )
    _refused(rename, "A property with this name already exists.")
    assert "name" in rename.json()["result"]
    assert "unique_agentcc" not in rename.content.decode()


# --- answers ---


def test_non_ascii_internal_token_is_refused(api_client, monkeypatch):
    monkeypatch.setenv("AGENTCC_MCP_DJANGO_SECRET", "mcp-secret-32-bytes-minimum-okay")
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token")
    url = "/agentcc/internal/mcp/tool-price-cards/"
    for headers in (
        {"HTTP_AUTHORIZATION": "Bearer \u00e9"},
        {"HTTP_X_AGENTCC_MCP_INTERNAL": "\u00e9"},
    ):
        assert api_client.get(url, **headers).status_code in (401, 403)


@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "shadow-experiments/{}/stats/"),
        ("patch", "shadow-experiments/{}/"),
        ("delete", "shadow-experiments/{}/"),
        ("patch", "shadow-experiments/{}/pause/"),
        ("patch", "shadow-experiments/{}/resume/"),
        ("patch", "shadow-experiments/{}/complete/"),
        ("patch", "custom-properties/{}/"),
        ("delete", "custom-properties/{}/"),
        ("get", "org-configs/{}/diff/"),
    ],
)
def test_unknown_id_is_not_found(auth_client, user, method, path):
    url = "/agentcc/" + path.format(uuid.uuid4())
    response = getattr(auth_client, method)(url, format="json")
    assert response.status_code == 404, response.json()


# --- monthly charts ---


def test_monthly_buckets_are_calendar_months_and_keep_every_request(
    auth_client, user, workspace
):
    days = [(2, 3), (3, 31), (4, 1), (4, 30)]
    for month, day in days:
        AgentccRequestLog.objects.create(
            organization=user.organization,
            workspace=workspace,
            request_id=f"month-{month}-{day}",
            model="gpt-4",
            provider="openai",
            status_code=200,
            guardrail_triggered=True,
            started_at=datetime(2026, month, day, 12, tzinfo=UTC),
        )
    window = "start=2026-01-01T00:00:00Z&end=2026-04-30T23:59:59Z&granularity=month"
    months = [f"2026-{m:02d}-01" for m in (1, 2, 3, 4)]

    usage = auth_client.get(f"/agentcc/analytics/usage-timeseries/?{window}")
    series = usage.json()["result"]["series"]
    assert [row["bucket"][:10] for row in series] == months
    assert [row["request_count"] for row in series] == [0, 1, 1, 2]

    trends = auth_client.get(f"/agentcc/analytics/guardrail-trends/?{window}")
    series = trends.json()["result"]["series"]
    assert [row["timestamp"][:10] for row in series] == months
    assert [row["trigger_count"] for row in series] == [0, 1, 1, 2]


def test_day_buckets_match_when_the_start_has_an_offset(auth_client, user, workspace):
    AgentccRequestLog.objects.create(
        organization=user.organization,
        workspace=workspace,
        request_id="offset",
        model="gpt-4",
        provider="openai",
        status_code=200,
        started_at=datetime(2026, 4, 2, 12, tzinfo=UTC),
    )
    response = auth_client.get(
        "/agentcc/analytics/usage-timeseries/",
        {
            "start": "2026-04-01T00:00:00+05:30",
            "end": "2026-04-03T00:00:00+05:30",
            "granularity": "day",
        },
    )
    series = response.json()["result"]["series"]
    assert sum(row["request_count"] for row in series) == 1
