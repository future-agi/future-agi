"""Settings the gateway cannot use are refused with a message that says why."""

import json
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from accounts.models.organization import Organization
from agentcc.guardrail_expression import read_expression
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
def test_a_rule_that_the_gateway_runs_has_no_mistake(rule):
    assert read_expression(rule).mistakes == ()


@pytest.mark.parametrize("case", SAVED_RULES["mistakes"], ids=lambda case: case["rule"])
def test_a_rule_with_a_mistake_is_read_as_the_gateway_does(case):
    reading = read_expression(case["rule"])
    assert (reading.mistakes[0], reading.acts) == (case["says"], case["acts"])
    if (through := case.get("lets_through")) is not None:
        every = [call["name"] for call in SAVED_RULES["calls"]]
        assert (through == every, not through) == (
            reading.acts == "never",
            reading.acts == "always",
        )


@pytest.mark.parametrize(
    ("rule", "acts"),
    [
        ("foo == 1 || 0", "never"),
        ("foo == 1 || 5.0", "always"),
        ("foo == 1 || 3 >= 3.0", "always"),
        ("foo == 1 || 3 in [1, 2, 3]", "always"),
        ("foo == 1 || foo in [1, 2]", "never"),
        ("foo == 1 || 9 < " + "9" * 5000, "always"),
        ('foo == 1 || has("")', "always"),
        ('foo == 1 || lower(foo) == ""', "always"),
        ("foo == 1 || has(request.user)", "sometimes"),
        ("foo == 1 || request.model in [foo, metadata.team]", "sometimes"),
        ('foo == 1 || "a" == "b"', "sometimes"),
    ],
)
def test_values_that_no_request_decides_are_worked_out(rule, acts):
    assert read_expression(rule).acts == acts


@pytest.mark.parametrize("rule", ["(", "[", "!", "len(", "request.model in ["])
def test_a_very_long_rule_is_read_at_once(rule):
    started = time.perf_counter()
    assert read_expression(rule * 20_000).acts == "sometimes"
    read_expression(rule * 400)
    assert time.perf_counter() - started < 2


def _rule(expression, **extra):
    config = {"expression": expression, "message": "Not here"}
    return {"name": "small-model-only", "action": "block", "config": config, **extra}


def _forget_the_policy(user):
    """So that the next save can make the policy of ``_save_policy`` anew."""
    AgentccGuardrailPolicy.no_workspace_objects.filter(
        organization=user.organization, name="patterns"
    ).delete()


# What a save of a new check is refused for: it could never act.
NEVER_ACTS = {
    "incomplete": (_rule("request.model =="), "a value is missing at the end"),
    "one =": (_rule("request.model = 'x'"), "at character 15"),
    "empty": (_rule(""), "it is empty"),
    "a number": (_rule(7), "it must be a text"),
    "len of no field": (_rule("len(messages) > 10"), "at character 5 is no field"),
    "a list without quotes": (
        _rule("request.model in [large, small]"),
        "at character 19 is no field",
    ),
    "deny": (_input_validation("deny_patterns", "(noon"), "deny_patterns[0] cannot"),
    "a class that Go does not have": (
        _input_validation("deny_patterns", r"\p{Script=Greek}+"),
        "names a Unicode class that Go does not have",
    ),
    "a group name in a rule": (
        _rule(r'request.user matches "(?P<user-id>x)"'),
        "names a group with another sign",
    ),
    "require": (
        _input_validation("require_patterns", "(?=x)"),
        "require_patterns[0] cannot",
    ),
}
ORG_WIDE = [route for route in PATTERN_SAVES if route != "key policy"]


@pytest.mark.parametrize("route", ORG_WIDE)
@pytest.mark.parametrize("mistake", NEVER_ACTS)
def test_a_new_check_that_would_never_act_is_refused(
    auth_client, user, key, route, mistake
):
    _store(user)
    check, says = NEVER_ACTS[mistake]
    answer = PATTERN_SAVES[route](auth_client, check, key)
    _refused(answer, check["name"], "would never match a request: ", says)
    assert not (_active(user).guardrails or {}).get("rules")


# What a request can match is saved, and the answer names the mistake. That the rest
# works is only said where it is known.
CANNOT_BE_READ = (
    "A part of check 'small-model-only' cannot be read, so it may let through or block "
    "other calls than you mean: "
)
SAVED_WITH_A_NOTE = {
    "one half": (
        _rule('request.model == "x" || size(request.messages) > 9'),
        CANNOT_BE_READ + '"size" at character 25 is no function.',
    ),
    "a value without quotes": (
        _rule("metadata.team == red"),
        CANNOT_BE_READ + '"red" at character 18 is no field.',
    ),
    "everything": (
        _rule("request.model contains"),
        "Check 'small-model-only' acts on every call: a value is missing at the end.",
    ),
    "a pattern beside a limit": (
        {
            "name": "input-validation",
            "config": {"deny_patterns": ["(noon"], "max_message_length": 20},
        },
        "One part of check 'input-validation' is passed over, the rest works: "
        "deny_patterns[0] cannot run",
    ),
    "one pattern": (
        _input_validation("deny_patterns", "(noon", "night"),
        "One part of check 'input-validation' is passed over, the rest works: "
        "deny_patterns[0] cannot run",
    ),
}


@pytest.mark.parametrize("route", ORG_WIDE)
@pytest.mark.parametrize("case", SAVED_WITH_A_NOTE)
def test_a_check_that_a_request_can_match_is_saved_with_a_note(
    auth_client, user, key, route, case
):
    _store(user)
    check, says = SAVED_WITH_A_NOTE[case]
    answer = PATTERN_SAVES[route](auth_client, check, key)
    assert answer.status_code == 200, answer.json()
    (note,) = answer.json()["result"]["guardrail_notes"]
    assert note.startswith(says)


@pytest.mark.parametrize("route", ORG_WIDE)
def test_a_check_without_a_mistake_is_saved_without_a_note(
    auth_client, user, key, route
):
    _store(user)
    for rule in ('(request.model === "x"', 'request.model matches ("x$")'):
        answer = PATTERN_SAVES[route](auth_client, _rule(rule), key)
        assert answer.status_code == 200, answer.json()
        assert not answer.json()["result"].get("guardrail_notes")
        _forget_the_policy(user)


def _send_a_part(client, route, name, entry):
    """Only the changed fields of a stored check, as a script sends them."""
    if route == "update-config":
        body = {"guardrails": {"checks": {name: entry}}}
        return client.post(UPDATE_CONFIG, body, format="json")
    body = {"name": name, "config": entry}
    return client.post(f"{GATEWAY}update-guardrail/", body, format="json")


PARTS = ["update-config", "update-guardrail"]


@pytest.mark.parametrize("route", PARTS)
def test_a_part_does_not_switch_a_check_on(auth_client, user, route):
    """A new rule that never matches a request is saved in a check that is off."""
    rule = {"action": "block", "config": {"expression": "true"}}
    checks = {"on": {**rule, "enabled": True}, "off": {**rule, "enabled": False}}
    _store(user, guardrails={"checks": checks})
    part = {"config": {"expression": "request.model =="}}
    _refused(
        _send_a_part(auth_client, route, "on", part),
        "Check 'on' would never match a request: a value is missing",
    )
    answer = _send_a_part(auth_client, route, "off", part)
    assert answer.status_code == 200, answer.json()
    assert "guardrail_notes" not in answer.json()["result"]


def test_a_part_is_judged_with_what_is_stored(auth_client, user):
    limit = {"enabled": True, "action": "block", "config": {"max_message_length": 20}}
    _store(user, guardrails={"checks": {"input-validation": limit}})
    part = {"config": {"deny_patterns": ["(noon"]}}
    answer = _send_a_part(auth_client, "update-config", "input-validation", part)
    assert answer.status_code == 200, answer.json()
    (note,) = answer.json()["result"]["guardrail_notes"]
    assert "the rest works: deny_patterns[0] cannot run" in note
    # A length that is written as a text is no limit for the gateway.
    part = {"config": {"deny_patterns": ["(moon"], "max_message_length": "20"}}
    answer = _send_a_part(auth_client, "update-config", "input-validation", part)
    _refused(answer, "deny_patterns[0] cannot run")


OLD = "request.model =="
OLD_PATTERN = "(noon"


def _old(**extra):
    """The two kinds of a check that never acts, as an older release saved them."""
    return [
        _rule(OLD, **extra),
        _input_validation("deny_patterns", OLD_PATTERN, **extra),
    ]


def _anywhere(user, place):
    """The old texts, stored somewhere in the organization, and an active config."""
    config = {"guardrails": {"rules": []}}
    if place == "active rules":
        config = {"guardrails": {"rules": _old()}}
    if place == "active checks, off":
        checks = {check.pop("name"): check for check in _old(enabled=False)}
        config = {"guardrails": {"checks": checks}}
    if place == "inline key policy":
        policy = {"name": "p", "key_ids": ["gk-1"], "checks": _old()}
        config = {"guardrails": {"rules": [], "key_policies": [policy]}}
    if place == "policy":
        AgentccGuardrailPolicy.no_workspace_objects.create(
            organization=user.organization, name="old", scope="global", checks=_old()
        )
    if place == "older version":
        AgentccOrgConfig.no_workspace_objects.create(
            organization=user.organization,
            version=2,
            is_active=False,
            guardrails={"rules": _old()},
        )
    return _store(user, **config)


PLACES = [
    "active rules",
    "active checks, off",
    "inline key policy",
    "policy",
    "older version",
]


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("route", ORG_WIDE)
@pytest.mark.parametrize("which", ["rule", "rule under another name", "pattern"])
def test_a_stored_text_is_refused_on_no_way(
    auth_client, user, key, route, place, which
):
    _anywhere(user, place)
    rule, pattern = _old(enabled=True, action="warn")
    check = pattern if which == "pattern" else rule
    if which == "rule under another name":
        check = {**rule, "name": "renamed"}
    answer = PATTERN_SAVES[route](auth_client, check, key)
    assert answer.status_code == 200, answer.json()


@pytest.mark.parametrize("route", ORG_WIDE)
def test_a_new_pattern_beside_a_stored_one_is_judged_by_itself(
    auth_client, user, key, route
):
    _anywhere(user, "older version")
    more = _input_validation("deny_patterns", OLD_PATTERN, "(noon|night")
    answer = PATTERN_SAVES[route](auth_client, more, key)
    _refused(answer, "deny_patterns[1] cannot run")


def _pii(value, **extra):
    config = {"entities": ["phone"], "international_formats": value}
    return {"name": "pii-detection", "action": "block", "config": config, **extra}


@pytest.mark.parametrize("value", ["true", 1, None])
@pytest.mark.parametrize("route", PATTERN_SAVES)
def test_a_new_setting_that_is_neither_on_nor_off_is_refused(
    auth_client, user, key, route, value
):
    _store(user)
    save = PATTERN_SAVES[route]
    says = "international_formats must be true or false"
    _refused(save(auth_client, _pii(value), key), "pii-detection", says)
    for good in (True, False):
        answer = save(auth_client, _pii(good), key)
        assert answer.status_code == 200, answer.json()
        assert not answer.json()["result"].get("guardrail_notes")
        _forget_the_policy(user)


@pytest.mark.parametrize("route", ORG_WIDE)
def test_a_stored_setting_that_is_neither_on_nor_off_stays_and_is_named(
    auth_client, user, key, route
):
    _store(user, guardrails={"rules": [_pii("true")]})
    answer = PATTERN_SAVES[route](auth_client, _pii("true", action="warn"), key)
    assert answer.status_code == 200, answer.json()
    (note,) = answer.json()["result"]["guardrail_notes"]
    assert note == (
        "One part of check 'pii-detection' is passed over, the rest works: "
        "international_formats must be true or false."
    )
    _forget_the_policy(user)
    _refused(PATTERN_SAVES[route](auth_client, _pii("yes"), key), "wrong setting")


HARD = r"(?:\w{1,100}\s){50}"


def _inline(check, key="k"):
    """Settings that hold this check in a policy on a key of their own."""
    named = {check["name"]: {k: v for k, v in check.items() if k != "name"}}
    return {"key_policies": [{"id": "own", "key_ids": [key], "checks": named}]}


def test_a_policy_on_a_key_in_the_settings_does_not_run_with_a_wrong_setting(
    auth_client, user
):
    _store(user)
    body = {"guardrails": _inline(_pii("true", enabled=True))}
    answer = auth_client.post(UPDATE_CONFIG, body, format="json")
    _refused(answer, "cannot run in a policy on a key", "must be true or false")


@pytest.mark.parametrize("route", PATTERN_SAVES)
def test_a_stored_pattern_that_cannot_compile_stays_and_is_named(
    auth_client, user, key, route
):
    """Also in a key policy, whose older check does not know this kind. There a rule
    does not count as stored: its other patterns work, and here none would."""
    hard = _input_validation("deny_patterns", HARD)
    check = {**hard, "action": "warn"}
    if route == "key policy":
        _store(user, guardrails={"rules": [hard]})
        answer = PATTERN_SAVES[route](auth_client, check, key)
        _refused(answer, "cannot run in a policy on a key", "repeats a repetition")
        AgentccOrgConfig.no_workspace_objects.create(
            organization=user.organization,
            version=2,
            is_active=False,
            guardrails=_inline(hard),
        )
    else:
        _store(user, guardrails={"rules": [hard]})
    answer = PATTERN_SAVES[route](auth_client, check, key)
    assert answer.status_code == 200, answer.json()
    (note,) = answer.json()["result"]["guardrail_notes"]
    says = "cannot run in a policy on a key" if route == "key policy" else "never match"
    assert says in note
    assert "repeats a repetition, together more than 1000 times" in note


@pytest.mark.parametrize("route", [UPDATE_CONFIG, ORG_CONFIGS])
@pytest.mark.parametrize("beside", [{"rules": []}, {}])
def test_a_policy_in_the_settings_is_judged_only_where_a_push_takes_it_along(
    auth_client, user, key, route, beside
):
    _store(user)
    patterns = ("night", r"\p{Old_Persian}")
    check = _input_validation("deny_patterns", *patterns, enabled=True)
    policy = _inline(check, key="gk-1")
    answer = auth_client.post(
        route, {"guardrails": {**beside, **policy}}, format="json"
    )
    if beside:
        assert answer.status_code == 200, answer.json()
    else:
        _refused(answer, "cannot run in a policy on a key", "the script Old_Persian")


def _all_texts(value):
    if isinstance(value, dict | list):
        inner = value.values() if isinstance(value, dict) else value
        return [text for one in inner for text in _all_texts(one)]
    return [str(value)]


@pytest.mark.parametrize("route", [*PATTERN_SAVES, UPDATE_CONFIG, ORG_CONFIGS])
@pytest.mark.parametrize(
    "pattern",
    [
        r"\p{Inscriptional_Parthian}",
        r"\p{" + "Khitan_Small_Script".rjust(60, "_") + "}",
        r"\p{Nope}",
        "[[:nope:]]",
        HARD,
    ],
)
def test_a_refusal_is_short_enough_for_the_pages(
    auth_client, user, key, route, pattern
):
    """They show a general sentence for one over 240 characters (safeMessage.js). The
    two addresses: in a policy on a key inside the settings."""
    _store(user)
    check = _input_validation("require_patterns", pattern, enabled=True)
    if route in PATTERN_SAVES:
        answer = PATTERN_SAVES[route](auth_client, check, key)
    else:
        policy = _inline(check, key="gk-1")
        answer = auth_client.post(route, {"guardrails": policy}, format="json")
    _refused(answer, "require_patterns[0] cannot run: pattern ")
    assert max(len(text) for text in _all_texts(answer.json())) <= 240


@pytest.mark.parametrize("patterns", [["night"], ["night", r"\p{Tai_Le}"]])
def test_the_tool_guard_in_the_settings_needs_its_provider_on_a_key(
    auth_client, user, key, patterns
):
    """A push adds the provider everywhere else."""
    _store(user)
    check = {"name": "mcp-security", "enabled": True, "action": "block"}
    notes = []
    for provider in ({}, {"provider": "mcp_security"}):
        config = {**provider, "custom_patterns": patterns}
        policy = _inline({**check, "config": config}, key="gk-1")
        answer = auth_client.post(ORG_CONFIGS, {"guardrails": policy}, format="json")
        assert answer.status_code == 200, answer.json()
        notes.append(answer.json()["result"].get("guardrail_notes") or [])
    (without,), named = notes
    assert 'cannot run in a policy on a key: its config needs "provider"' in without
    assert "calls with the key are refused" in without
    assert ("custom_patterns[1] cannot run" in without) is (len(patterns) > 1)
    fails = "fails every tool call that it validates: custom_patterns[1] cannot run"
    assert fails not in without
    assert [fails in note for note in named] == [True] * (len(patterns) - 1)


def test_a_blocklist_on_a_key_is_refused_for_a_pattern_that_stops_it(
    auth_client, user, key
):
    _store(user)
    check = {"name": "keyword-blocklist", "action": "block"}
    for pattern in (HARD, r"\p{Linear_B}"):
        check["config"] = {"patterns": ["night", pattern]}
        answer = PATTERN_SAVES["key policy"](auth_client, check, key)
        _refused(answer, "cannot run in a policy on a key", "patterns[1] cannot run")


def test_a_policy_goes_back_to_a_key_with_its_own_pattern(auth_client, user, key):
    _store(user)
    check = {**_input_validation("deny_patterns", "night", HARD), "enabled": True}
    policy = AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=user.organization, name="moved", scope="global", checks=[check]
    )
    back = {"scope": "key", "applied_keys": [str(key.id)], "checks": [check]}
    answer = auth_client.patch(f"{POLICIES}{policy.pk}/", back, format="json")
    assert answer.status_code == 200, answer.json()


def test_on_a_key_a_good_pattern_beside_a_bad_one_does_not_work_either(
    auth_client, user, key
):
    """The gateway does not run such a check at all, and refuses the calls of the key."""
    _store(user, guardrails=_inline(_input_validation("deny_patterns", HARD)))
    both = _input_validation("deny_patterns", "night", HARD, action="warn")
    notes = {}
    for route in ("key policy", "global policy"):
        answer = PATTERN_SAVES[route](auth_client, both, key)
        (notes[route],) = answer.json()["result"]["guardrail_notes"]
        _forget_the_policy(user)
    assert "the rest works" in notes["global policy"]
    assert "the rest works" not in notes["key policy"]
    refused = "calls with the key are refused, unless guardrails fail open"
    assert refused in notes["key policy"]

    new = _input_validation("deny_patterns", "night", r"\p{Nope}")
    answer = PATTERN_SAVES["key policy"](auth_client, new, key)
    _refused(answer, "cannot run in a policy on a key", "names a Unicode class")


@pytest.mark.parametrize("beside", ["a map of checks", "switched to null"])
def test_a_new_rule_that_the_gateway_does_not_run_is_not_refused(
    auth_client, user, beside
):
    _store(user)
    rule = _rule("request.model ==", enabled=True)
    fine = {"enabled": True, "action": "log", "config": {"expression": "true"}}
    guardrails = {"rules": [rule], "checks": {"fine": fine}}
    if beside == "switched to null":
        guardrails = {"rules": [{**rule, "enabled": None}]}
    answer = auth_client.post(UPDATE_CONFIG, {"guardrails": guardrails}, format="json")
    assert answer.status_code == 200, answer.json()
    assert "guardrail_notes" not in answer.json()["result"]


def test_a_text_that_another_organization_has_stored_is_new_here(
    auth_client, user, key
):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=Organization.objects.create(name="Another organization"),
        version=1,
        is_active=True,
        guardrails={"rules": _old()},
    )
    _store(user)
    for check in _old():
        answer = PATTERN_SAVES["update-config"](auth_client, check, key)
        _refused(answer, "never match a request")


def test_an_old_check_goes_off_and_on_and_comes_back_with_a_version(auth_client, user):
    first = _store(user, guardrails={"rules": _old(enabled=True)})
    for enabled in (False, True):
        for name in ("small-model-only", "input-validation"):
            body = {"name": name, "enabled": enabled}
            answer = auth_client.post(
                f"{GATEWAY}toggle-guardrail/", body, format="json"
            )
            assert answer.status_code == 200, answer.json()
    assert len(answer.json()["result"]["guardrail_notes"]) == 2
    back = auth_client.post(f"{ORG_CONFIGS}{first.pk}/activate/", {}, format="json")
    assert back.status_code == 200, back.json()


def test_the_whole_config_is_sent_back_with_another_change(auth_client, user, key):
    policy = {"name": "p", "key_ids": ["gk-1"], "checks": [_rule(OLD)]}
    active = _store(user, guardrails={"rules": _old(), "key_policies": [policy]})
    body = {"guardrails": active.guardrails, "cache": {"enabled": True}}
    answer = auth_client.post(ORG_CONFIGS, body, format="json")
    assert answer.status_code == 200, answer.json()


def test_an_old_check_is_named_on_every_read(auth_client, user):
    active = _store(user, guardrails={"rules": _old(enabled=True)})
    policy = AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=user.organization, name="old", scope="global", checks=_old()
    )
    says = [
        "Check 'small-model-only' never matches a request: a value is missing at the "
        "end.",
        "Check 'input-validation' never matches a request: deny_patterns[0] cannot run: "
        "pattern has an unterminated group.",
    ]
    for url in (
        f"{GATEWAY}config/",
        f"{ORG_CONFIGS}{active.pk}/",
        f"{POLICIES}{policy.pk}/",
    ):
        assert auth_client.get(url).json()["result"]["guardrail_notes"] == says, url


def test_checks_that_are_off_or_right_are_not_named(auth_client, user):
    right = _rule('(request.model === "x"') | {"name": "right"}
    _store(user, guardrails={"rules": [right, *_old(enabled=False)]})
    config = auth_client.get(f"{GATEWAY}config/").json()["result"]
    assert config["guardrail_notes"] == []


def test_an_entry_of_the_map_is_on_only_when_it_says_so(auth_client, user):
    rule = {"action": "block", "config": {"expression": OLD}}
    checks = {"unsaid": rule, "null": {**rule, "enabled": None}}
    checks["off"] = {**rule, "enabled": False}
    _store(user, guardrails={"checks": {**checks, "on": {**rule, "enabled": True}}})
    config = auth_client.get(f"{GATEWAY}config/").json()["result"]
    (note,) = config["guardrail_notes"]
    assert note.startswith("Check 'on' never matches a request")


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
