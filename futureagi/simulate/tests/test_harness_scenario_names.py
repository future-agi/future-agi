"""Hosted calls show their own scenario's name on every run surface."""

from __future__ import annotations

import csv
import io
import json
import uuid

import pytest

from simulate.models import (
    CallExecution,
    HostedHarnessScenario,
    Scenarios,
    TestExecution,
)
from simulate.services.harness_environment import _scenarios
from simulate.services.run_results_v3 import call_scenario_name, row_level_columns
from simulate.testing.fake_guest import load_script
from simulate.tests.test_fake_guest import _create_run_for_script

NAMES = {
    "case-001": "Refund a damaged item",
    "case-002": "Cancel within a day",
    "case-003": "Update an address",
    "case-004": "Track a late parcel",
}
SHOWN = NAMES["case-004"]


def _shared_dataset_scenario(name: str = "Starter Environment") -> Scenarios:
    return Scenarios(
        name=name,
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        dataset_id=uuid.uuid4(),
        metadata={"origin": "alk_grouped_scenarios"},
    )


def _script_scenario(name: str) -> Scenarios:
    return Scenarios(name=name, scenario_type=Scenarios.ScenarioTypes.SCRIPT)


def _environment_names(registrations, docs) -> dict[str, str]:
    rows = _scenarios(registrations, docs, {}, {}, {}, targets=None, actor_cast=[])
    return {row["scenario_key"]: row["name"] for row in rows}


def test_environment_detail_scenarios_prefer_individual_names_over_shared_dataset():
    shared = _shared_dataset_scenario()
    registrations = [
        HostedHarnessScenario(
            scenario_key=key, name=name, scenario=shared, dataset_row_id=uuid.uuid4()
        )
        for key, name in (
            ("check-order-status", "Check Order Status"),
            ("evidence-5c9e632b011d", "evidence-5c9e632b011d"),
            ("cancel-within-window", ""),
            ("refund-damaged-item", "Refund Damaged Item"),
        )
    ]
    docs = [
        {
            "scenario_key": "check-order-status",
            "name": "Check Order Status (Draft)",
            "instruction": "Ask about order status.",
        },
        {
            "scenario_key": "evidence-5c9e632b011d",
            "name": "evidence-5c9e632b011d",
            "title": "Deliver billing receipt",
        },
        {"scenario_key": "cancel-within-window"},
    ]

    assert _environment_names(registrations, docs) == {
        "check-order-status": "Check Order Status (Draft)",
        "evidence-5c9e632b011d": "Deliver billing receipt",
        "cancel-within-window": "cancel-within-window",
        "refund-damaged-item": "Refund Damaged Item",
    }


def test_environment_detail_scenarios_preserve_custom_script_name_and_handle_machine_doc():
    registrations = [
        HostedHarnessScenario(
            scenario_key="refund-case",
            name="Original Refund Case",
            scenario=_script_scenario("Edited Custom Script Title"),
        ),
        HostedHarnessScenario(
            scenario_key="case-1",
            name="Human Indexed Name",
            scenario=_shared_dataset_scenario(),
            dataset_row_id=uuid.uuid4(),
        ),
        HostedHarnessScenario(scenario_key="unprovisioned-case"),
    ]
    docs = [
        {"scenario_key": "refund-case", "name": "Original Refund Case"},
        {"scenario_key": "case-1", "name": "case-1"},
        {"scenario_key": "unprovisioned-case", "name": "Unprovisioned Scenario"},
    ]

    assert _environment_names(registrations, docs) == {
        "refund-case": "Edited Custom Script Title",
        "case-1": "Human Indexed Name",
        "unprovisioned-case": "Unprovisioned Scenario",
    }


@pytest.mark.parametrize(
    ("scenario", "harness_name", "suite_doc", "shown"),
    [
        (_shared_dataset_scenario(), "Check Order Status", None, "Check Order Status"),
        (_shared_dataset_scenario(), "", None, "check-order"),
        (
            _shared_dataset_scenario(),
            "evidence-5c9e632b011d",
            {"title": "Deliver Billing Receipt"},
            "Deliver Billing Receipt",
        ),
        (_script_scenario("Edited Script"), "Original Script", None, "Edited Script"),
        (_script_scenario("case-1"), "Original Script", None, "Original Script"),
    ],
    ids=["named", "unnamed", "titled", "edited-script", "machine-named-script"],
)
def test_a_hosted_call_and_its_goal_show_its_own_scenario(
    scenario, harness_name, suite_doc, shown
):
    call = CallExecution(
        scenario=scenario, call_metadata={"harness_scenario_key": "check-order"}
    )
    harness_scenario = HostedHarnessScenario(
        scenario_key="check-order", name=harness_name
    )
    if suite_doc is not None:
        harness_scenario._suite_doc = suite_doc

    columns = row_level_columns(call, {str(call.id): harness_scenario}, {})

    assert (columns["scenario"], columns["goal"]) == (shown, shown)


def test_a_call_that_is_not_hosted_shows_its_dataset_scenario():
    call = CallExecution(
        scenario=_shared_dataset_scenario("Classic Voice Billing Refund"),
        call_metadata={},
    )

    assert call_scenario_name(call, None) == "Classic Voice Billing Refund"


@pytest.fixture
def run(organization, workspace) -> TestExecution:
    job = _create_run_for_script(
        organization,
        workspace,
        load_script("infra_failures"),
        key_prefix="scenario-names",
    )
    for key, name in NAMES.items():
        HostedHarnessScenario.no_workspace_objects.filter(
            job_id=job.environment_id, scenario_key=key
        ).update(name=name)
    return TestExecution.no_workspace_objects.get(id=job.test_execution_id)


def _names_by_call(run) -> dict[str, str]:
    return {
        str(call_id): NAMES[key]
        for call_id, key in CallExecution.no_workspace_objects.filter(
            test_execution=run
        ).values_list("id", "call_metadata__harness_scenario_key")
    }


def _get(client, url: str, **params):
    response = client.get(url, params)
    assert response.status_code == 200, response.content[:500]
    return response


def _run_page(client, run, **params) -> dict[str, str]:
    url = f"/simulate/v3/test-executions/{run.id}/calls/"
    return {
        row["id"]: row["scenario"]
        for row in _get(client, url, **params).json()["results"]
    }


def _run_page_csv(client, run, **body) -> dict[str, str]:
    response = client.post(
        f"/simulate/v3/test-executions/{run.id}/export/", body, format="json"
    )
    assert response.status_code == 200
    text = b"".join(response.streaming_content).decode()
    return {
        row["call_id"]: row["scenario"] for row in csv.DictReader(io.StringIO(text))
    }


def _call_drawer(client, run) -> dict[str, str]:
    return {
        call_id: _get(client, f"/simulate/v3/call-executions/{call_id}/").json()[
            "scenario"
        ]
        for call_id in _names_by_call(run)
    }


def _test_run_page(client, run, **params) -> dict[str, str]:
    url = f"/simulate/test-executions/{run.id}/"
    return {
        str(row["id"]): row["scenario"]
        for row in _get(client, url, **params).json()["results"]
    }


def _test_run_csv(client, run, **params) -> dict[str, str]:
    response = _get(
        client, f"/simulate/export/{run.id}/", type="testexecution", **params
    )
    return {
        row["ID"]: row["Scenario"]
        for row in csv.DictReader(io.StringIO(response.content.decode()))
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    "surface", [_run_page, _run_page_csv, _call_drawer, _test_run_page, _test_run_csv]
)
def test_each_surface_shows_the_name_of_the_call_s_own_scenario(
    auth_client, run, surface
):
    expected = _names_by_call(run)

    assert sorted(expected.values()) == sorted(NAMES.values())
    assert surface(auth_client, run) == expected


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("surface", "params"),
    [
        (_run_page, {"search": "late parcel"}),
        (_run_page, {"filters": json.dumps({"goal": [SHOWN]})}),
        (_run_page_csv, {"search": "late parcel"}),
        (_test_run_page, {"search": "late parcel"}),
        (
            _test_run_page,
            {
                "filters": json.dumps(
                    [
                        {
                            "column_id": "scenario",
                            "filter_config": {
                                "filter_type": "text",
                                "filter_op": "contains",
                                "filter_value": "late parcel",
                            },
                        }
                    ]
                )
            },
        ),
        (_test_run_csv, {"search": "late parcel"}),
    ],
)
def test_a_call_is_found_by_the_scenario_name_it_shows(
    auth_client, run, surface, params
):
    assert list(surface(auth_client, run, **params).values()) == [SHOWN]


@pytest.mark.django_db
def test_the_run_page_sorts_by_the_scenario_name_it_shows(auth_client, run):
    ascending = list(_run_page(auth_client, run, ordering="scenario").values())
    descending = list(_run_page(auth_client, run, ordering="-scenario").values())

    assert ascending == sorted(NAMES.values())
    assert descending == ascending[::-1]


@pytest.mark.django_db
def test_calls_without_a_use_case_group_under_the_scenario_name_they_show(
    auth_client, run
):
    url = f"/simulate/v3/test-executions/{run.id}/calls/"
    groups = _get(auth_client, url, group_by="goal").json()["groups"]

    assert {group["key"]: group["result_ids"] for group in groups} == {
        name: [call_id] for call_id, name in _names_by_call(run).items()
    }
