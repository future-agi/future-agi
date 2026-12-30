"""An organization-wide monitor policy logs or warns, and never blocks.

The gateway has no mode on an org-wide check and runs the action it is sent, so
the policy sync sends a monitor policy's checks as log or warn, and without a
remediation. A check that an enforce policy also holds is sent as that policy
has it.
"""

from typing import Any
from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from accounts.models import Organization
from agentcc.guardrail_config_validation import BUILTIN_CONFIG_ALIASES
from agentcc.models import AgentccGuardrailPolicy, AgentccOrgConfig
from agentcc.serializers.org_config import (
    MissingEvalId,
    _global_policy_checks,
    prepare_global_policy_eval_ids,
)
from agentcc.services.config_push import _build_payload
from agentcc.services.guardrail_sync import (
    UI_GUARDRAILS_POLICY_NAME,
    policy_guardrails,
    sync_guardrail_policies,
)

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]

URL = "/agentcc/guardrail-policies/"
BULK_URL = "/agentcc/org-configs/bulk/"
GATEWAY_CLIENT = "agentcc.services.config_push.get_gateway_client"
ADMIN_TOKEN = "0123456789abcdef0123456789abcdef"
ENFORCE = AgentccGuardrailPolicy.MODE_ENFORCE
MONITOR = AgentccGuardrailPolicy.MODE_MONITOR
PII = "pii-detection"
PII_ALIAS = "pii-detector"
PROTECT = "futureagi-eval"
PROTECT_ALIAS = "synthetic-protect-alias"
# Each catalog name with each of its aliases, in both orders.
SPELLINGS = [
    pair
    for alias, catalog in sorted(BUILTIN_CONFIG_ALIASES.items())
    for pair in ((catalog, alias), (alias, catalog))
]


def _check(action: str | None = None, name: str = PII, **fields: Any) -> dict[str, Any]:
    check: dict[str, Any] = {"name": name, "enabled": True, "threshold": 0.5, **fields}
    if action is not None:
        check["action"] = action
    return check


def _policy(
    organization: Organization,
    name: str,
    mode: str,
    checks: list[dict[str, Any]],
    priority: int = 100,
) -> AgentccGuardrailPolicy:
    return AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=organization,
        name=name,
        scope=AgentccGuardrailPolicy.SCOPE_GLOBAL,
        mode=mode,
        checks=checks,
        priority=priority,
    )


def _active(organization: Organization) -> AgentccOrgConfig:
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )


def _wire(organization: Organization) -> dict[str, Any]:
    """The org-wide checks a push sends for the stored active config."""
    payload = _build_payload(str(organization.id), _active(organization))
    return payload["guardrails"]["checks"]


def _synced_wire(organization: Organization) -> dict[str, Any]:
    """Sync the policies and return the org-wide checks a push then sends.

    The section ``policy_guardrails`` builds must hold the same checks.
    """
    AgentccOrgConfig.no_workspace_objects.get_or_create(
        organization=organization, is_active=True, defaults={"version": 1}
    )
    assert sync_guardrail_policies(organization, push=False) is not False
    section, _ = policy_guardrails(organization)
    stored = _active(organization).guardrails["checks"]
    assert _summary(section["checks"]) == _summary(stored)
    return _wire(organization)


def _summary(checks: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    fields = ("name", "enabled", "action", "threshold", "_policy", "_mode")
    return sorted(tuple(check.get(field) for field in fields) for check in checks)


@pytest.mark.parametrize(
    ("mode", "action", "pushed_action"),
    [
        (MONITOR, "block", "log"),
        (MONITOR, "redact", "log"),
        (MONITOR, None, "log"),
        (MONITOR, "log", "log"),
        (MONITOR, "warn", "warn"),
        (ENFORCE, "block", "block"),
        (ENFORCE, "redact", "redact"),
        (ENFORCE, None, "block"),
        (ENFORCE, "log", "log"),
        (ENFORCE, "warn", "warn"),
    ],
)
def test_created_policy_pushes_the_action_its_mode_allows(
    auth_client: APIClient,
    organization: Organization,
    mode: str,
    action: str | None,
    pushed_action: str,
) -> None:
    check = _check(action, config={"entities": ["email"]})
    with patch(GATEWAY_CLIENT) as client:
        response = auth_client.post(
            URL, {"name": "trial", "mode": mode, "checks": [check]}, format="json"
        )
    assert response.status_code == 200, response.json()
    created = response.json()["result"]
    assert (created["scope"], created["mode"]) == ("global", mode)

    payload = client.return_value.set_org_config.call_args.args[1]
    pushed = payload["guardrails"]["checks"][PII]
    assert pushed["action"] == pushed_action
    assert pushed["enabled"] is True
    assert pushed["confidence_threshold"] == 0.5
    assert pushed["config"]["entities"] == ["email"]

    # The policy keeps the check as it was sent.
    stored = AgentccGuardrailPolicy.no_workspace_objects.get(name="trial")
    assert stored.checks == [check]


@pytest.mark.parametrize("action", ["", "BLOCK", "unknown", 1, ["block"]])
def test_monitor_policy_logs_a_stored_action_that_is_not_known(
    organization: Organization, action: object
) -> None:
    _policy(organization, "trial", MONITOR, [{"name": PII, "action": action}])
    assert _synced_wire(organization)[PII]["action"] == "log"


@pytest.mark.parametrize("remediation", ["mask", "redact", "hash"])
@pytest.mark.parametrize("name", [PII, "secret-detection", "keyword-blocklist"])
@pytest.mark.parametrize("action", ["block", "redact", "warn", "log"])
def test_only_an_enforce_policy_pushes_a_remediation(
    organization: Organization, action: str, name: str, remediation: str
) -> None:
    # The gateway applies a remediation to the request whatever the action is.
    config = {"words": ["example"], "remediation": remediation}
    checks = [_check(action, name, config=config)]
    policy = _policy(organization, "trial", MONITOR, checks)
    assert _synced_wire(organization)[name]["config"] == {"words": ["example"]}

    policy.refresh_from_db()
    assert policy.checks == checks
    policy.mode = ENFORCE
    policy.save(update_fields=["mode"])
    wire = _synced_wire(organization)[name]
    assert (wire["action"], wire["config"]) == (action, config)


@pytest.mark.parametrize("enforce_name", ["enforced", UI_GUARDRAILS_POLICY_NAME])
@pytest.mark.parametrize(
    ("enforce_priority", "monitor_priority"), [(1, 200), (200, 1), (100, 100)]
)
@pytest.mark.parametrize("enforce_action", ["block", "redact"])
@pytest.mark.parametrize("monitor_check", [PII, PII_ALIAS])
def test_monitor_policy_never_changes_an_enforced_check(
    organization: Organization,
    enforce_name: str,
    enforce_priority: int,
    monitor_priority: int,
    enforce_action: str,
    monitor_check: str,
) -> None:
    enforced = _check(enforce_action, threshold=0.9, config={"entities": ["email"]})
    observed = _check(
        "block", monitor_check, threshold=0.1, config={"entities": ["ssn"]}
    )
    other = _check("block", "secret-detection")
    _policy(organization, enforce_name, ENFORCE, [enforced], enforce_priority)
    _policy(organization, "observed", MONITOR, [observed, other], monitor_priority)

    wire = _synced_wire(organization)

    assert wire.keys() == {PII, "secret-detection"}
    assert wire[PII]["action"] == enforce_action
    assert wire[PII]["confidence_threshold"] == 0.9
    assert wire[PII]["config"]["entities"] == ["email"]
    # A check only the monitor policy holds is still observed.
    assert wire["secret-detection"]["action"] == "log"


@pytest.mark.parametrize("priorities", [(1, 200), (200, 1)])
def test_check_turned_off_in_an_enforce_policy_stays_off(
    organization: Organization, priorities: tuple[int, int]
) -> None:
    off = _check("block", enabled=False)
    _policy(organization, "enforced", ENFORCE, [off], priorities[0])
    _policy(organization, "observed", MONITOR, [_check("block")], priorities[1])
    assert _synced_wire(organization)[PII]["enabled"] is False


@pytest.mark.parametrize("mode", [ENFORCE, MONITOR])
def test_later_policy_of_the_same_mode_wins(
    organization: Organization, mode: str
) -> None:
    _policy(organization, "first", mode, [_check("block", threshold=0.2)], 1)
    _policy(organization, "second", mode, [_check("warn", threshold=0.7)], 2)
    wire = _synced_wire(organization)
    assert wire[PII]["action"] == "warn"
    assert wire[PII]["confidence_threshold"] == 0.7


@pytest.mark.parametrize(("earlier_name", "later_name"), SPELLINGS)
@pytest.mark.parametrize("mode", [ENFORCE, MONITOR])
@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("ui_policy_first", [False, True])
def test_later_policy_of_the_same_mode_wins_under_an_alias(
    organization: Organization,
    earlier_name: str,
    later_name: str,
    mode: str,
    enabled: bool,
    ui_policy_first: bool,
) -> None:
    # The earlier check is the stricter one, so any field of it would show.
    earlier = _check(
        "block",
        earlier_name,
        threshold=0.2,
        config={"words": ["earlier"], "earlier_only": True},
    )
    later_config = {"words": ["later"]}
    later = _check(
        "warn", later_name, enabled=enabled, threshold=0.7, config=later_config
    )
    first_name = UI_GUARDRAILS_POLICY_NAME if ui_policy_first else "first"
    _policy(organization, first_name, mode, [earlier], 1)
    second = _policy(organization, "second", mode, [later], 2)

    wire = _synced_wire(organization)

    section, _ = policy_guardrails(organization)
    for checks in (_active(organization).guardrails["checks"], section["checks"]):
        # The stored name stays: the policy's credentials are kept under it.
        assert [(check["name"], check["_policy"]) for check in checks] == [
            (later_name, str(second.id))
        ]
        assert {key: checks[0][key] for key in later} == later
    catalog_name = BUILTIN_CONFIG_ALIASES.get(later_name, later_name)
    assert wire.keys() == {catalog_name}
    assert wire[catalog_name]["enabled"] is enabled
    assert wire[catalog_name]["action"] == "warn"
    assert wire[catalog_name]["confidence_threshold"] == 0.7
    assert wire[catalog_name]["config"] == later_config


def test_later_policy_replaces_every_name_an_earlier_policy_uses(
    organization: Organization,
) -> None:
    both = [_check("block", threshold=0.2), _check("block", PII_ALIAS, threshold=0.1)]
    other = _check("block", "secret-detection")
    _policy(organization, "first", ENFORCE, [*both, other], 1)
    _policy(organization, "second", ENFORCE, [_check("log", threshold=0.7)], 2)

    wire = _synced_wire(organization)

    assert wire.keys() == {PII, "secret-detection"}
    assert wire[PII]["action"] == "log"
    assert wire[PII]["confidence_threshold"] == 0.7
    assert wire["secret-detection"]["action"] == "block"


@pytest.mark.parametrize("mode", [ENFORCE, MONITOR])
@pytest.mark.parametrize(
    ("earlier_name", "later_name"),
    [(PROTECT, PROTECT_ALIAS), (PROTECT_ALIAS, PROTECT)],
)
def test_protect_template_validation_follows_the_later_policy_under_an_alias(
    organization: Organization, mode: str, earlier_name: str, later_name: str
) -> None:
    # Every alias in the catalog names a built-in check, which has no Protect
    # Template, so the test gives the Protect check an alias of its own.
    bare = {"provider": "futureagi"}
    selected = {**bare, "eval_ids": ["7"]}
    first = _policy(
        organization, "first", mode, [_check("block", earlier_name, config=bare)], 1
    )
    second = _policy(
        organization, "second", mode, [_check("warn", later_name, config=selected)], 2
    )
    with patch.dict(BUILTIN_CONFIG_ALIASES, {PROTECT_ALIAS: PROTECT}):
        winners = _global_policy_checks(organization.id, second)
        assert winners.keys() == {later_name}
        owner, check = winners[later_name]
        assert owner == str(second.pk)
        assert check.config == selected
        # The replaced check has no template, and does not run.
        prepare_global_policy_eval_ids(organization.id, second, {})

        # Placed last, it is the one that runs, so it needs a template.
        first.priority = 3
        first.save(update_fields=["priority"])
        with pytest.raises(MissingEvalId) as refused:
            prepare_global_policy_eval_ids(organization.id, second, {})
    assert refused.value.field == "guardrail_policies.first.checks[0].config.eval_ids"


def test_changing_the_mode_changes_the_pushed_action(
    auth_client: APIClient, organization: Organization
) -> None:
    checks = [_check("block"), _check("redact", "secret-detection")]
    policy = _policy(organization, "trial", ENFORCE, checks)

    for mode, actions in (
        (MONITOR, ("log", "log")),
        (ENFORCE, ("block", "redact")),
        (MONITOR, ("log", "log")),
    ):
        with patch(GATEWAY_CLIENT) as client:
            response = auth_client.patch(
                f"{URL}{policy.id}/", {"mode": mode}, format="json"
            )
        assert response.status_code == 200, response.json()
        payload = client.return_value.set_org_config.call_args.args[1]
        pushed = payload["guardrails"]["checks"]
        assert (pushed[PII]["action"], pushed["secret-detection"]["action"]) == actions
        policy.refresh_from_db()
        assert policy.checks == checks


def test_changing_the_mode_hands_the_check_to_the_enforce_policy(
    auth_client: APIClient, organization: Organization
) -> None:
    _policy(organization, "first", ENFORCE, [_check("redact")], 1)
    later = _policy(organization, "second", ENFORCE, [_check("block")], 2)
    assert _synced_wire(organization)[PII]["action"] == "block"

    for mode, action in ((MONITOR, "redact"), (ENFORCE, "block")):
        with patch(GATEWAY_CLIENT):
            response = auth_client.patch(
                f"{URL}{later.id}/", {"mode": mode}, format="json"
            )
        assert response.status_code == 200, response.json()
        assert _wire(organization)[PII]["action"] == action


def test_list_sync_and_bulk_pull_agree(
    auth_client: APIClient, organization: Organization
) -> None:
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=1, is_active=True
    )
    _policy(organization, "trial", MONITOR, [_check("block")])
    with patch(GATEWAY_CLIENT) as client:
        response = auth_client.post(f"{URL}sync/")
    assert response.status_code == 200, response.json()
    payload = client.return_value.set_org_config.call_args.args[1]
    pushed = payload["guardrails"]["checks"][PII]
    assert pushed["action"] == "log"

    gateway = APIClient()
    gateway.credentials(HTTP_AUTHORIZATION=f"Bearer {ADMIN_TOKEN}")
    with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN):
        bulk = gateway.get(BULK_URL)
    assert bulk.status_code == 200, bulk.json()
    pulled = bulk.json()["result"][str(organization.id)]["guardrails"]["checks"][PII]
    assert pulled["action"] == "log"

    # The policy itself reads as saved: its mode says that it only monitors.
    listed = auth_client.get(URL).json()["result"]
    assert [(row["mode"], row["checks"][0]["action"]) for row in listed] == [
        (MONITOR, "block")
    ]
