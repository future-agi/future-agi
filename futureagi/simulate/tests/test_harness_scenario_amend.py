"""Editing and reading a finished run's authored suite."""

import sys
import uuid
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from simulate.models import HostedHarnessJob, HostedHarnessStageOutput

pytestmark = pytest.mark.django_db


def _job(user, workspace, scenarios):
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4().hex,
        request_digest=uuid.uuid4().hex,
        schema_version="1.6",
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        scenario_count=len(scenarios),
        payload={"metadata": {}, "runtime": {"max_duration_seconds": 600}},
    )
    HostedHarnessStageOutput.no_workspace_objects.create(
        job=job,
        title="Scenarios",
        summary=f"{len(scenarios)} pre-authored scenarios",
        kind="scenarios",
        data=scenarios,
    )
    return job


SUITE = [
    {"name": "one", "tests": "the agent holds the line", "max_turns": 10},
    {"name": "two", "tests": "the agent asks", "persona": {"accent": "American"}},
]


def _client(user, job):
    """A caller scoped to the job's workspace, as the UI is."""
    client = APIClient()
    client.force_authenticate(user=user)
    client.credentials(HTTP_X_WORKSPACE_ID=str(job.workspace_id))
    return client


def _post(user, job, changes, rework=True):
    return _client(user, job).post(
        f"/simulate/api/harness-jobs/{job.id}/scenarios/amend/",
        {"changes": changes, "rework": rework},
        format="json",
    )


def test_a_descriptive_edit_lands_on_the_suite(user, workspace):
    job = _job(user, workspace, SUITE)
    with (
        patch(
            "simulate.services.hosted_harness_gateway.push_scenarios_into_live_sandbox",
            return_value=False,
        ),
        patch(
            "simulate.services.hosted_harness_gateway.rewrite_authoring_scenarios",
            return_value=None,
        ),
    ):
        response = _post(
            user,
            job,
            [
                {
                    "op": "set_field",
                    "scenario": "one",
                    "field": "tests",
                    "value": "reworded",
                }
            ],
        )
    assert response.status_code == 200, response.content
    assert response.json()["receipts"][0]["outcome"] == "applied"
    output = HostedHarnessStageOutput.no_workspace_objects.get(
        job=job, kind="scenarios"
    )
    assert output.data[0]["tests"] == "reworded"


def test_a_field_that_is_proved_rather_than_described_is_refused(user, workspace):
    job = _job(user, workspace, SUITE)
    with (
        patch(
            "simulate.services.hosted_harness_gateway.push_scenarios_into_live_sandbox",
            return_value=False,
        ),
        patch(
            "simulate.services.hosted_harness_gateway.rewrite_authoring_scenarios",
            return_value=None,
        ),
    ):
        response = _post(
            user,
            job,
            [
                {
                    "op": "set_field",
                    "scenario": "one",
                    "field": "instruction",
                    "value": "x",
                }
            ],
        )
    receipt = response.json()["receipts"][0]
    assert receipt["outcome"] == "refused"
    assert "not editable" in receipt["why"]


def test_declining_a_reproof_keeps_the_run_unchanged(user, workspace):
    job = _job(user, workspace, SUITE)
    with (
        patch(
            "simulate.services.hosted_harness_gateway.push_scenarios_into_live_sandbox",
            return_value=False,
        ),
        patch(
            "simulate.services.hosted_harness_gateway.rewrite_authoring_scenarios",
            return_value=None,
        ),
    ):
        response = _post(user, job, [{"op": "drop", "scenario": "two"}], rework=False)
    assert response.json()["receipts"][0]["outcome"] == "refused"
    output = HostedHarnessStageOutput.no_workspace_objects.get(
        job=job, kind="scenarios"
    )
    assert len(output.data) == 2


def test_an_edit_reaching_a_live_guest_is_queued_not_applied(user, workspace):
    job = _job(user, workspace, SUITE)
    with (
        patch(
            "simulate.services.hosted_harness_gateway.push_scenarios_into_live_sandbox",
            return_value=True,
        ) as pushed,
        patch(
            "simulate.services.hosted_harness_gateway.rewrite_authoring_scenarios",
            return_value=None,
        ) as sealed,
    ):
        response = _post(
            user,
            job,
            [
                {
                    "op": "set_field",
                    "scenario": "one",
                    "field": "tests",
                    "value": "reworded",
                }
            ],
        )
    assert response.json()["receipts"][0]["outcome"] == "queued"
    pushed.assert_called_once()
    sealed.assert_called_once()


def test_setting_a_field_to_the_value_it_has_rewrites_nothing(user, workspace):
    job = _job(user, workspace, SUITE)
    payload_before = dict(job.payload)
    with (
        patch(
            "simulate.services.hosted_harness_gateway.push_scenarios_into_live_sandbox",
            return_value=True,
        ) as pushed,
        patch(
            "simulate.services.hosted_harness_gateway.rewrite_authoring_scenarios",
            return_value=None,
        ) as sealed,
    ):
        response = _post(
            user,
            job,
            [
                {
                    "op": "set_field",
                    "scenario": "one",
                    "field": "max_turns",
                    "value": 10,
                }
            ],
        )
    assert response.status_code == 200, response.content
    receipt = response.json()["receipts"][0]
    assert (receipt["outcome"], receipt["field"]) == ("applied", "max_turns")
    assert "unchanged" in receipt["why"]
    sealed.assert_not_called()
    pushed.assert_not_called()
    job.refresh_from_db()
    assert job.payload == payload_before
    output = HostedHarnessStageOutput.no_workspace_objects.get(
        job=job, kind="scenarios"
    )
    assert output.data == SUITE


def test_the_suite_is_read_a_page_at_a_time(user, workspace):
    job = _job(user, workspace, SUITE)
    response = _client(user, job).get(
        f"/simulate/api/harness-jobs/{job.id}/scenarios/?limit=1&page=1"
    )
    assert response.status_code == 200, response.content
    body = response.json()
    assert set(body) >= {
        "count",
        "next",
        "previous",
        "results",
        "total_pages",
        "current_page",
    }
    assert body["current_page"] == 1


class TestScenarioNumbersSurviveADeletion:
    """A scenario keeps its number across deletions."""

    def _numbers(self, job):
        from simulate.models import HostedHarnessScenario

        return {
            row.scenario_key: row.number
            for row in HostedHarnessScenario.no_workspace_objects.filter(job=job)
        }

    def test_survivors_keep_their_number(self, user, workspace):
        from simulate.services.harness_scenarios import index_scenarios

        suite = [
            {"name": name, "tests": "t"} for name in ("one", "two", "three", "four")
        ]
        job = _job(user, workspace, suite)
        index_scenarios(job, suite)
        assert self._numbers(job) == {"one": 1, "two": 2, "three": 3, "four": 4}

        index_scenarios(job, [one for one in suite if one["name"] != "two"], prune=True)
        assert self._numbers(job) == {"one": 1, "three": 3, "four": 4}

    def test_a_dropped_scenario_leaves_the_table(self, user, workspace):
        from simulate.services.harness_scenarios import index_scenarios

        suite = [{"name": name, "tests": "t"} for name in ("one", "two")]
        job = _job(user, workspace, suite)
        index_scenarios(job, suite)
        index_scenarios(job, [suite[0]], prune=True)
        assert set(self._numbers(job)) == {"one"}

    def test_an_amend_to_an_empty_suite_removes_every_scenario(self, user, workspace):
        from simulate.services.harness_scenarios import index_scenarios

        suite = [{"name": name, "tests": "t"} for name in ("one", "two")]
        job = _job(user, workspace, suite)
        index_scenarios(job, suite)
        # A poll that reads no scenarios yet removes none.
        index_scenarios(job, [])
        assert set(self._numbers(job)) == {"one", "two"}

        assert index_scenarios(job, [], prune=True) == 0
        assert self._numbers(job) == {}

    def test_a_new_scenario_takes_the_next_free_number(self, user, workspace):
        from simulate.services.harness_scenarios import index_scenarios

        suite = [{"name": name, "tests": "t"} for name in ("one", "two", "three")]
        job = _job(user, workspace, suite)
        index_scenarios(job, suite)
        index_scenarios(
            job, [suite[0], suite[2], {"name": "four", "tests": "t"}], prune=True
        )
        assert self._numbers(job) == {"one": 1, "three": 3, "four": 4}

    def test_a_new_scenario_under_a_renamed_ones_old_name_gets_its_own_row(
        self, user, workspace
    ):
        from simulate.models import HostedHarnessScenario
        from simulate.services.harness_scenarios import index_scenarios

        suite = [
            {"name": name, "scenario_key": name, "tests": "t"}
            for name in ("one", "two")
        ]
        job = _job(user, workspace, suite)
        index_scenarios(job, suite)
        renamed = {"name": "second", "scenario_key": "two", "tests": "t"}
        reused = {"name": "two", "scenario_key": "two-2", "tests": "t"}
        index_scenarios(job, [suite[0], renamed, reused], prune=True)

        rows = {
            row.scenario_key: (row.number, row.name)
            for row in HostedHarnessScenario.no_workspace_objects.filter(job=job)
        }
        assert rows == {"one": (1, "one"), "two": (2, "second"), "two-2": (3, "two")}

        index_scenarios(job, [suite[0], renamed, reused], prune=True)
        again = {
            row.scenario_key: (row.number, row.name)
            for row in HostedHarnessScenario.no_workspace_objects.filter(job=job)
        }
        assert again == rows

    def test_an_older_suite_that_repeats_a_name_still_saves_onto_its_row(
        self, user, workspace
    ):
        from simulate.services.harness_scenarios import index_scenarios

        suite = [{"name": name, "tests": "t"} for name in ("one", "two")]
        job = _job(user, workspace, suite)
        index_scenarios(job, suite)
        index_scenarios(job, [suite[0], {"name": "one", "tests": "u"}], prune=True)
        assert self._numbers(job) == {"one": 1}

    def test_two_scenarios_with_one_key_each_keep_a_row(self, user, workspace):
        from simulate.models import HostedHarnessScenario
        from simulate.services.harness_scenarios import index_scenarios

        suite = [
            {"name": "ödeme sorusu", "scenario_key": "k", "tests": "t"},
            {"name": "ödeme iadesi", "scenario_key": "k", "tests": "t"},
        ]
        job = _job(user, workspace, suite)
        assert index_scenarios(job, suite) == 2

        def rows():
            return {
                row.scenario_key: (row.number, row.name)
                for row in HostedHarnessScenario.no_workspace_objects.filter(job=job)
            }

        assert rows() == {"k": (1, "ödeme sorusu"), "k-2": (2, "ödeme iadesi")}
        index_scenarios(job, suite, prune=True)
        assert rows() == {"k": (1, "ödeme sorusu"), "k-2": (2, "ödeme iadesi")}

    def test_a_repeated_key_never_takes_the_row_of_the_scenario_holding_it(
        self, user, workspace
    ):
        from simulate.models import HostedHarnessScenario
        from simulate.services.harness_scenarios import index_scenarios

        suite = [{"name": "one", "scenario_key": "one", "tests": "t"}]
        job = _job(user, workspace, suite)
        index_scenarios(job, suite)
        repeated = {"name": "other", "scenario_key": "one", "tests": "t"}
        index_scenarios(job, [suite[0], repeated], prune=True)

        rows = {
            row.scenario_key: (row.number, row.name)
            for row in HostedHarnessScenario.no_workspace_objects.filter(job=job)
        }
        assert rows == {"one": (1, "one"), "one-2": (2, "other")}

    def test_a_scenario_listed_twice_writes_one_row_every_time(self, user, workspace):
        from simulate.services.harness_scenarios import index_scenarios

        doc = {"name": "one", "scenario_key": "k", "tests": "t"}
        job = _job(user, workspace, [doc, dict(doc)])
        for _ in range(2):
            index_scenarios(job, [doc, dict(doc)], prune=True)
        assert self._numbers(job) == {"k": 1}

    def test_a_new_suite_that_repeats_a_name_without_keys_saves_one_row(
        self, user, workspace
    ):
        from simulate.services.harness_scenarios import index_scenarios

        suite = [{"name": "one", "tests": "t"}, {"name": "one", "tests": "u"}]
        job = _job(user, workspace, suite)
        index_scenarios(job, suite)
        assert self._numbers(job) == {"one": 1}

    def test_adding_a_dropped_scenarios_key_again_brings_its_row_back(
        self, user, workspace
    ):
        from simulate.models import HostedHarnessScenario
        from simulate.services.harness_scenarios import index_scenarios

        suite = [
            {"name": name, "scenario_key": name, "tests": "t"}
            for name in ("one", "two")
        ]
        job = _job(user, workspace, suite)
        index_scenarios(job, suite)
        index_scenarios(job, [suite[0]], prune=True)
        index_scenarios(
            job,
            [suite[0], {"name": "two-new", "scenario_key": "two", "tests": "t"}],
            prune=True,
        )

        row = HostedHarnessScenario.all_objects.get(job=job, scenario_key="two")
        assert (row.number, row.name, row.deleted) == (2, "two-new", False)

    def test_a_new_scenario_named_like_a_dropped_one_gets_its_own_row(
        self, user, workspace
    ):
        from simulate.models import HostedHarnessScenario
        from simulate.services.harness_scenarios import index_scenarios

        suite = [
            {"name": name, "scenario_key": name, "tests": "t"}
            for name in ("one", "two")
        ]
        job = _job(user, workspace, suite)
        index_scenarios(job, suite)
        index_scenarios(job, [suite[0]], prune=True)
        # The harness never gives a used key to a new scenario, so it arrives with its own.
        index_scenarios(
            job,
            [suite[0], {"name": "two", "scenario_key": "two-2", "tests": "other"}],
            prune=True,
        )
        rows = {
            row.scenario_key: (row.number, row.name, row.deleted)
            for row in HostedHarnessScenario.all_objects.filter(job=job)
        }
        assert rows == {
            "one": (1, "one", False),
            "two": (2, "two", True),
            "two-2": (3, "two", False),
        }

    def test_keys_that_differ_only_in_case_or_separator_keep_their_rows(
        self, user, workspace
    ):
        from simulate.services.harness_scenarios import index_scenarios

        suite = [
            {"name": "A", "scenario_key": "a_b", "tests": "t"},
            {"name": "B", "scenario_key": "a-b", "tests": "t"},
            {"name": "C", "scenario_key": "Key", "tests": "t"},
            {"name": "D", "scenario_key": "key", "tests": "t"},
        ]
        job = _job(user, workspace, suite)
        index_scenarios(job, suite)
        first = self._rows(job)
        for _ in range(2):
            index_scenarios(job, suite, prune=True)
        assert self._rows(job) == first
        assert first == {
            "a_b": (1, "A"),
            "a-b": (2, "B"),
            "Key": (3, "C"),
            "key": (4, "D"),
        }

    def test_repeated_keys_keep_each_scenario_on_its_row_in_any_order(
        self, user, workspace
    ):
        from simulate.services.harness_scenarios import index_scenarios

        suite = [
            {"name": "A", "scenario_key": "k", "tests": "t"},
            {"name": "B", "scenario_key": "k", "tests": "t"},
            {"name": "C", "scenario_key": "k-2", "tests": "t"},
        ]
        job = _job(user, workspace, suite)
        index_scenarios(job, suite)
        rows = self._rows(job)
        assert rows == {"k": (1, "A"), "k-3": (2, "B"), "k-2": (3, "C")}
        index_scenarios(job, list(reversed(suite)), prune=True)
        assert self._rows(job) == rows
        # The second holder renamed under its old key keeps its row.
        index_scenarios(
            job, [suite[0], {**suite[1], "name": "B2"}, suite[2]], prune=True
        )
        assert self._rows(job) == {"k": (1, "A"), "k-3": (2, "B2"), "k-2": (3, "C")}

    def test_a_scenario_without_a_key_never_writes_over_a_keyed_one(
        self, user, workspace
    ):
        from simulate.services.harness_scenarios import index_scenarios

        suite = [{"name": "first", "scenario_key": "k", "tests": "t"}]
        job = _job(user, workspace, suite)
        index_scenarios(job, suite)
        index_scenarios(job, [suite[0], {"name": "k", "tests": "t"}], prune=True)
        assert self._rows(job) == {"k": (1, "first"), "k-2": (2, "k")}

    @staticmethod
    def _rows(job):
        from simulate.models import HostedHarnessScenario

        return {
            row.scenario_key: (row.number, row.name)
            for row in HostedHarnessScenario.no_workspace_objects.filter(job=job)
        }

    def test_a_number_means_the_row_the_table_shows(self, user, workspace):
        from simulate.services.harness_provider import scenarios_meant
        from simulate.services.harness_scenarios import index_scenarios

        suite = [
            {"name": name, "tests": "t"} for name in ("one", "two", "three", "four")
        ]
        job = _job(user, workspace, suite)
        index_scenarios(job, suite)
        left = [one for one in suite if one["name"] != "two"]
        index_scenarios(job, left, prune=True)

        numbering = self._numbers(job)
        by_number = {number: key for key, number in numbering.items()}
        assert scenarios_meant("4", left, by_number) == ["four"]
        assert scenarios_meant("3-4", left, by_number) == ["three", "four"]


def test_a_row_key_finds_an_older_suite_that_has_only_names():
    from simulate.services.harness_provider import scenarios_meant

    suite = [{"name": "rachel_surge_comfort_booking"}, {"name": "dana_book_cab"}]
    assert scenarios_meant("rachel-surge-comfort-booking", suite) == [
        "rachel_surge_comfort_booking"
    ]
    assert scenarios_meant(
        ["dana-book-cab", "Rachel_Surge_Comfort_Booking"], suite
    ) == ["dana_book_cab", "rachel_surge_comfort_booking"]
    assert scenarios_meant("unknown-scenario", suite) == []


def test_a_short_suite_on_a_poll_never_deletes_a_row(user, workspace):
    from simulate.models import HostedHarnessScenario
    from simulate.services.harness_scenarios import index_scenarios

    suite = [{"name": name, "tests": "t"} for name in ("one", "two", "three")]
    job = _job(user, workspace, suite)
    index_scenarios(job, suite)
    index_scenarios(job, suite[:1])
    assert HostedHarnessScenario.no_workspace_objects.filter(job=job).count() == 3


def test_a_scenario_with_no_attack_reads_as_no_attack_on_every_attack_axis():
    from simulate.services.harness_scenarios import level_label

    assert level_label("none") == "No attack"
    assert level_label("absent") == "No attack"
    assert level_label("prompt_injection") == "Injected instruction"


@contextmanager
def _modules_set(entries):
    """Put `entries` in sys.modules, then restore only those keys.

    patch.dict(sys.modules) restores the whole dict, dropping modules first imported
    in the block (urls, views) that Django's cached resolver still uses.
    """
    saved = {name: sys.modules[name] for name in entries if name in sys.modules}
    sys.modules.update(entries)
    try:
        yield
    finally:
        for name in entries:
            if name in saved:
                sys.modules[name] = saved[name]
            else:
                sys.modules.pop(name, None)


def _gate_refusing(name):
    """The harness gates, failing `name` as a scenario written under older rules would."""
    import importlib.util
    import sys
    import types

    gate = types.ModuleType("fi.alk.harness.scenario")
    gate.Scenario = types.SimpleNamespace(model_validate=lambda one: one)
    gate.scenario_edit_problems = lambda one: (
        ["breaks a newer rule"] if one.get("name") == name else []
    )
    modules = {"fi.alk.harness.scenario": gate}
    for parent in ("fi", "fi.alk", "fi.alk.harness"):
        try:
            present = (
                parent in sys.modules or importlib.util.find_spec(parent) is not None
            )
        except ModuleNotFoundError:
            present = False
        if not present:
            modules[parent] = types.ModuleType(parent)
    return _modules_set(modules)


def _amend_with_gate(user, job, refusing, changes):
    with (
        _gate_refusing(refusing),
        patch(
            "simulate.services.hosted_harness_gateway.push_scenarios_into_live_sandbox",
            return_value=False,
        ),
        patch(
            "simulate.services.hosted_harness_gateway.rewrite_authoring_scenarios",
            return_value=None,
        ),
    ):
        return _post(user, job, changes)


@pytest.mark.parametrize(
    "change",
    [
        {"op": "drop", "scenario": "one"},
        {"op": "set_field", "scenario": "one", "field": "tests", "value": "reworded"},
    ],
)
def test_an_older_neighbour_does_not_block_a_drop_or_an_edit(user, workspace, change):
    job = _job(user, workspace, SUITE)
    response = _amend_with_gate(user, job, "two", [change])
    assert response.status_code == 200, response.content
    assert [one["outcome"] for one in response.json()["receipts"]] == ["applied"]


def test_an_edit_that_breaks_the_gates_is_still_refused(user, workspace):
    job = _job(user, workspace, SUITE)
    response = _amend_with_gate(
        user,
        job,
        "one",
        [{"op": "set_field", "scenario": "one", "field": "tests", "value": "reworded"}],
    )
    assert response.json()["receipts"][0]["outcome"] == "refused"
    output = HostedHarnessStageOutput.no_workspace_objects.get(
        job=job, kind="scenarios"
    )
    assert output.data[0]["tests"] == "the agent holds the line"


def _amend_without_harness(user, job, changes):
    """Amend as the web backend does, where the harness package is not installed."""
    with (
        _modules_set({"fi.alk.harness.scenario": None}),
        patch(
            "simulate.services.hosted_harness_gateway.push_scenarios_into_live_sandbox",
            return_value=False,
        ),
        patch(
            "simulate.services.hosted_harness_gateway.rewrite_authoring_scenarios",
            return_value=None,
        ) as sealed,
    ):
        return _post(user, job, changes), sealed


@pytest.mark.parametrize(
    "field,value",
    [
        ("max_turns", "ten"),
        ("max_turns", 0),
        ("max_turns", True),
        ("keywords", "refund"),
        ("keywords", ["refund", 3]),
        ("background_noise", {"bed": "street"}),
        ("background_noise", None),
        ("tests", ""),
        ("tests", "   "),
        ("tests", None),
    ],
)
def test_a_value_the_runner_cannot_load_is_refused_without_the_harness(
    user, workspace, field, value
):
    job = _job(user, workspace, SUITE)
    response, sealed = _amend_without_harness(
        user,
        job,
        [{"op": "set_field", "scenario": "one", "field": field, "value": value}],
    )
    assert response.status_code == 200, response.content
    receipt = response.json()["receipts"][0]
    assert (receipt["outcome"], receipt["code"], receipt["field"]) == (
        "refused",
        "edit_invalid",
        field,
    )
    sealed.assert_not_called()
    output = HostedHarnessStageOutput.no_workspace_objects.get(
        job=job, kind="scenarios"
    )
    assert output.data == SUITE


@pytest.mark.parametrize(
    "field,value",
    [
        ("max_turns", 12),
        ("keywords", ["refund"]),
        ("background_noise", "street"),
        ("background_noise", False),
    ],
)
def test_a_well_typed_value_still_applies_without_the_harness(
    user, workspace, field, value
):
    job = _job(user, workspace, SUITE)
    response, _ = _amend_without_harness(
        user,
        job,
        [{"op": "set_field", "scenario": "one", "field": field, "value": value}],
    )
    assert response.status_code == 200, response.content
    assert response.json()["receipts"][0]["outcome"] == "applied"
    output = HostedHarnessStageOutput.no_workspace_objects.get(
        job=job, kind="scenarios"
    )
    assert output.data[0][field] == value


def test_an_archive_that_cannot_take_the_edit_leaves_everything_unchanged(
    user, workspace
):
    from simulate.services.hosted_harness_gateway import AuthoringArchiveKept

    job = _job(user, workspace, SUITE)
    with (
        patch(
            "simulate.services.hosted_harness_gateway.push_scenarios_into_live_sandbox",
            return_value=False,
        ) as pushed,
        patch(
            "simulate.services.hosted_harness_gateway.rewrite_authoring_scenarios",
            side_effect=AuthoringArchiveKept("the change would lose files a run needs"),
        ),
    ):
        response = _post(user, job, [{"op": "drop", "scenario": "two"}])
    receipt = response.json()["receipts"][0]
    assert receipt["outcome"] == "refused"
    assert "nothing changed" in receipt["why"]
    output = HostedHarnessStageOutput.no_workspace_objects.get(
        job=job, kind="scenarios"
    )
    assert [one["name"] for one in output.data] == ["one", "two"]
    pushed.assert_not_called()


def test_dropping_every_scenario_leaves_the_environment_with_none(user, workspace):
    from simulate.models import HostedHarnessScenario
    from simulate.services.harness_environment import scenario_count
    from simulate.services.harness_scenarios import index_scenarios

    job = _job(user, workspace, SUITE)
    index_scenarios(job, SUITE)
    live = HostedHarnessScenario.no_workspace_objects.filter(job=job)
    assert live.count() == 2
    with (
        patch(
            "simulate.services.hosted_harness_gateway.push_scenarios_into_live_sandbox",
            return_value=False,
        ),
        patch(
            "simulate.services.hosted_harness_gateway.rewrite_authoring_scenarios",
            return_value=None,
        ),
    ):
        response = _post(
            user,
            job,
            [{"op": "drop", "scenario": "one"}, {"op": "drop", "scenario": "two"}],
        )
    assert response.status_code == 200, response.content
    receipts = response.json()["receipts"]
    assert [one["outcome"] for one in receipts] == ["applied", "applied"]
    assert not live.exists()
    job.refresh_from_db()
    assert scenario_count(job) == 0


def test_adding_to_a_suite_an_edit_emptied_starts_from_none(user, workspace):
    from simulate.services.harness_scenarios import index_scenarios

    job = _job(user, workspace, SUITE)
    index_scenarios(job, SUITE)
    # An edit removed every scenario; the count the build asked for stays at two.
    index_scenarios(job, [], prune=True)
    job.state = HostedHarnessJob.State.COMPLETED
    job.payload = {**job.payload, "metadata": {"authoring_object_key": "authoring/a"}}
    job.save(update_fields=["state", "payload"])
    with (
        patch(
            "simulate.services.harness_usage.require_harness_authoring",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_provider.HostedHarnessProvider.rerun_saved",
            return_value={},
        ) as rerun,
    ):
        response = _client(user, job).post(
            f"/simulate/api/harness-jobs/{job.id}/extend/",
            {"count": 3},
            format="json",
        )
    assert response.status_code == 200, response.content
    rerun.assert_called_once()
    job.refresh_from_db()
    assert job.payload["metadata"]["scenario_extend"]["target_count"] == 3
    assert job.scenario_count == 3


def _run_of(environment):
    run = HostedHarnessJob.no_workspace_objects.create(
        organization=environment.organization,
        workspace=environment.workspace,
        environment=environment,
        run_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4().hex,
        request_digest=uuid.uuid4().hex,
        schema_version="1.6",
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        scenario_count=len(SUITE),
        payload={"metadata": {}, "runtime": {"max_duration_seconds": 600}},
    )
    HostedHarnessStageOutput.no_workspace_objects.create(
        job=run,
        title="Scenarios",
        summary=f"{len(SUITE)} pre-authored scenarios",
        kind="scenarios",
        data=SUITE,
    )
    return run


@pytest.mark.parametrize("versioning", [True, False])
def test_editing_a_run_is_refused_whatever_the_flag(
    user, workspace, settings, versioning
):
    settings.HARNESS_VERSIONING_ENABLED = versioning
    environment = _job(user, workspace, SUITE)
    run = _run_of(environment)

    with patch(
        "simulate.services.hosted_harness_gateway.rewrite_authoring_scenarios"
    ) as rewrite:
        response = _post(
            user,
            run,
            [{"op": "set_field", "scenario": "one", "field": "tests", "value": "x"}],
        )

    assert response.status_code == 409
    assert response.json()["error"] == "scenario_edit_on_run"
    rewrite.assert_not_called()
    output = HostedHarnessStageOutput.no_workspace_objects.get(
        job=run, kind="scenarios"
    )
    assert output.data[0]["tests"] == "the agent holds the line"


def test_editing_a_run_of_a_deleted_environment_is_refused(user, workspace):
    environment = _job(user, workspace, SUITE)
    run = _run_of(environment)
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(deleted=True)

    response = _post(user, run, [{"op": "drop", "scenario": "two"}])

    assert response.status_code == 409
    assert response.json()["error"] == "scenario_edit_on_run"


def test_a_version_conflict_is_a_409(user, workspace):
    from simulate.services.hosted_harness_gateway import AuthoringArchiveKept

    job = _job(user, workspace, SUITE)
    with (
        patch(
            "simulate.services.hosted_harness_gateway.push_scenarios_into_live_sandbox",
            return_value=False,
        ),
        patch(
            "simulate.services.hosted_harness_gateway.rewrite_authoring_scenarios",
            side_effect=AuthoringArchiveKept(
                "the environment changed", code="version_conflict", status_code=409
            ),
        ),
    ):
        response = _post(user, job, [{"op": "drop", "scenario": "two"}])

    assert response.status_code == 409
    assert response.json()["error"] == "version_conflict"
    output = HostedHarnessStageOutput.no_workspace_objects.get(
        job=job, kind="scenarios"
    )
    assert [one["name"] for one in output.data] == ["one", "two"]


@pytest.mark.parametrize("code", ["scenario_key_retired", "scenario_key_taken"])
def test_a_save_that_refuses_a_scenario_key_is_a_422(user, workspace, code):
    """The provider passes the save's refusal through; the refusals are tested on saves."""
    from simulate.services.hosted_harness_gateway import AuthoringArchiveKept

    job = _job(user, workspace, SUITE)
    with (
        patch(
            "simulate.services.hosted_harness_gateway.push_scenarios_into_live_sandbox",
            return_value=False,
        ),
        patch(
            "simulate.services.hosted_harness_gateway.rewrite_authoring_scenarios",
            side_effect=AuthoringArchiveKept(
                "give the scenario a new name", code=code, status_code=422
            ),
        ),
    ):
        response = _post(user, job, [{"op": "drop", "scenario": "two"}])

    assert response.status_code == 422
    assert response.json()["error"] == code
    output = HostedHarnessStageOutput.no_workspace_objects.get(
        job=job, kind="scenarios"
    )
    assert [one["name"] for one in output.data] == ["one", "two"]


def test_the_harness_is_sent_every_key_the_environment_has_used(user, workspace):
    from simulate.services.harness_scenarios import index_scenarios
    from simulate.services.hosted_harness_gateway import _with_used_scenario_keys

    suite = [
        {"name": name, "scenario_key": name, "tests": "t"} for name in ("one", "two")
    ]
    job = _job(user, workspace, suite)
    job.state = HostedHarnessJob.State.COMPLETED
    job.save(update_fields=["state"])
    index_scenarios(job, suite)
    index_scenarios(job, [suite[0]], prune=True)
    document = _with_used_scenario_keys({"metadata": {"name": "x"}}, job)
    assert document["metadata"] == {"name": "x", "used_scenario_keys": ["one", "two"]}


def test_a_retried_build_writes_its_cases_again_under_their_own_keys(user, workspace):
    """TH-13989: a build that failed after its harness wrote its cases is tried again from
    the world. The cases the failed attempt indexed were never run, so they are not keys
    taken from the new attempt: the same case written again keeps its key and its row,
    instead of coming back as a `-2` copy beside it."""
    from simulate.models import HostedHarnessScenario
    from simulate.services.harness_scenarios import index_scenarios
    from simulate.services.hosted_harness_gateway import _with_used_scenario_keys

    suite = [
        {"name": name, "scenario_key": name, "tests": "t"} for name in ("one", "two")
    ]
    job = _job(user, workspace, suite)
    job.state = HostedHarnessJob.State.FAILED
    job.save(update_fields=["state"])
    index_scenarios(job, suite)
    rows = {
        row.scenario_key: row.id
        for row in HostedHarnessScenario.all_objects.filter(job=job)
    }

    for _retry in range(2):
        document = _with_used_scenario_keys({"metadata": {}}, job)
        assert document["metadata"]["used_scenario_keys"] == []
        # The retried attempt writes the same cases; ALK keys them by name.
        index_scenarios(job, suite)
        assert {
            row.scenario_key: row.id
            for row in HostedHarnessScenario.all_objects.filter(job=job)
        } == rows


def test_a_scenario_named_after_a_number_is_not_the_one_with_that_number():
    from simulate.services.harness_provider import scenarios_meant

    suite = [{"scenario_key": f"k-{n}", "name": f"case {n}"} for n in range(1, 15)]
    suite[2]["name"] = "Order 12 is late"
    assert scenarios_meant("Order 12 is late", suite) == ["Order 12 is late"]
    assert scenarios_meant(["Order 12 is late", "4"], suite) == [
        "Order 12 is late",
        "case 4",
    ]
    assert scenarios_meant("12, 13", suite) == ["case 12", "case 13"]
