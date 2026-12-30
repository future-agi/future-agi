"""Reported gateway form values are rejected before saving or activating config."""

from types import SimpleNamespace

import pytest

from agentcc.services.config_values import BadConfigValue, reject_changed_bad_values

INVALID = (
    [
        ({"guardrails": {"timeout_ms": value}}, "guardrails.timeout_ms")
        for value in (-5, 0, 99, 60001, 999999999, 1.5, True)
    ]
    + [
        ({"routing": {"retry": {"enabled": True, key: value}}}, f"routing.retry.{key}")
        for key, value in (
            ("max_retries", 50),
            ("max_retries", 0),
            ("max_retries", 1.5),
            ("initial_delay", "-5s"),
            ("max_delay", "abc"),
            ("multiplier", 0),
            ("on_status_codes", [99999, -1, 200, 0]),
        )
    ]
    + [
        (
            {"routing": {"circuit_breaker": {"enabled": True, key: value}}},
            f"routing.circuit_breaker.{key}",
        )
        for key, value in (
            ("failure_threshold", -1),
            ("success_threshold", 0),
            ("cooldown", "banana"),
        )
    ]
    + [
        (
            {
                "alerting": {
                    "enabled": True,
                    "rules": [
                        {
                            "name": "errors",
                            "metric": "error_count",
                            "condition": ">",
                            "threshold": -5,
                        }
                    ],
                }
            },
            "threshold",
        )
    ]
)


@pytest.mark.parametrize("sections,path", INVALID)
def test_reported_invalid_config_is_refused(sections, path):
    with pytest.raises(BadConfigValue) as exc:
        reject_changed_bad_values(SimpleNamespace(**sections), None)
    assert path in exc.value.param


@pytest.mark.parametrize("sections,path", INVALID)
def test_an_unchanged_legacy_value_does_not_block_repairs(sections, path):
    config = SimpleNamespace(**sections)
    reject_changed_bad_values(config, config)


@pytest.mark.parametrize("value", [100, 60000, None, ""])
def test_timeout_bounds_and_clearing_are_valid(value):
    reject_changed_bad_values(SimpleNamespace(guardrails={"timeout_ms": value}), None)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url", ["/agentcc/gateways/default/update-config/", "/agentcc/org-configs/"]
)
@pytest.mark.parametrize("sections,path", INVALID)
def test_both_write_routes_refuse_before_new_version(
    auth_client, organization, url, sections, path
):
    from agentcc.models.org_config import AgentccOrgConfig

    before = AgentccOrgConfig.no_workspace_objects.filter(
        organization=organization
    ).count()
    response = auth_client.post(url, sections, format="json")
    assert response.status_code == 400, response.content
    assert (
        AgentccOrgConfig.no_workspace_objects.filter(organization=organization).count()
        == before
    )


@pytest.mark.parametrize(
    "section,values",
    [
        (
            "retry",
            {
                "enabled": True,
                "max_retries": 10,
                "initial_delay": "500ms",
                "max_delay": "1m30s",
                "multiplier": 1,
                "on_status_codes": [429, 503],
            },
        ),
        (
            "circuit_breaker",
            {
                "enabled": True,
                "failure_threshold": 1,
                "success_threshold": 2,
                "cooldown": "30s",
                "on_status_codes": [500],
            },
        ),
    ],
)
def test_valid_routing_remains_accepted(section, values):
    reject_changed_bad_values(SimpleNamespace(routing={section: values}), None)


def test_turning_invalid_routing_on_requires_correction():
    before = SimpleNamespace(routing={"retry": {"enabled": False, "max_retries": 50}})
    after = SimpleNamespace(routing={"retry": {"enabled": True, "max_retries": 50}})
    reject_changed_bad_values(before, None)
    with pytest.raises(BadConfigValue):
        reject_changed_bad_values(after, before)


def test_reordering_stored_alerts_does_not_block_repair():
    old = {"name": "legacy", "threshold": -5}
    good = {"name": "good", "threshold": 5}
    reject_changed_bad_values(
        SimpleNamespace(alerting={"rules": [good, old]}),
        SimpleNamespace(alerting={"rules": [old, good]}),
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url", ["/agentcc/gateways/default/update-config/", "/agentcc/org-configs/"]
)
def test_corrected_config_is_saved(auth_client, organization, url):
    from agentcc.models.org_config import AgentccOrgConfig

    sections = {
        "guardrails": {"timeout_ms": 3000},
        "routing": {
            "retry": {
                "enabled": True,
                "max_retries": 3,
                "initial_delay": "500ms",
                "max_delay": "10s",
                "multiplier": 2,
                "on_status_codes": [429, 503],
            }
        },
        "alerting": {
            "enabled": True,
            "rules": [
                {
                    "name": "errors",
                    "metric": "error_count",
                    "condition": ">",
                    "threshold": 0,
                }
            ],
        },
    }
    response = auth_client.post(url, sections, format="json")
    assert response.status_code in (200, 201), response.content
    saved = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )
    assert saved.guardrails["timeout_ms"] == 3000
    assert saved.routing["retry"]["max_retries"] == 3
    assert saved.alerting["rules"][0]["threshold"] == 0
