"""The usage check the simulate activities run before they generate data.

One helper (``tfc.temporal.simulate.usage_precheck``) holds the whole check. The
activities that are ``async def`` hand it to a worker thread; the plain functions
call it directly. These tests run the real activities with a loop running and
with Django's async guard on, against rows that are committed, so the worker
thread's own connection can read them.
"""

from __future__ import annotations

import ast
import asyncio
import importlib.abc
import importlib.machinery
import sys
import uuid
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import structlog
import structlog.testing
from django.core.exceptions import SynchronousOnlyOperation
from django.db import InterfaceError, OperationalError
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from temporalio.exceptions import ActivityError, ApplicationError
from temporalio.testing import ActivityEnvironment

from accounts.models import Organization
from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from simulate.models import Scenarios
from tfc.temporal.simulate import activities, usage_precheck, workflows
from tfc.temporal.simulate.types import (
    AddColumnsWorkflowInput,
    AddScenarioColumnsInput,
    CreateGraphScenarioWorkflowInput,
    GenerateCasesForIntentInput,
    GenerateColumnDataInput,
    GenerateSyntheticDataInput,
    PrepareScenarioInput,
)
from tfc.temporal.simulate.usage_precheck import UsageCheckUnavailable

ACTIVITIES_FILE = Path(activities.__file__)


@pytest.fixture(autouse=True)
def async_guard_on(monkeypatch):
    """Other test files set this switch when they are imported; these tests need it off."""
    monkeypatch.delenv("DJANGO_ALLOW_ASYNC_UNSAFE", raising=False)


def _install_usage_modules(monkeypatch, check_usage):
    """Stand in for the enterprise usage modules, whether or not ee/ is present."""
    event_types = ModuleType("ee.usage.schemas.event_types")
    event_types.BillingEventType = SimpleNamespace(
        SYNTHETIC_DATA_GENERATION="synthetic_data_generation"
    )
    metering = ModuleType("ee.usage.services.metering")
    metering.check_usage = check_usage
    monkeypatch.setitem(sys.modules, "ee.usage.schemas.event_types", event_types)
    monkeypatch.setitem(sys.modules, "ee.usage.services.metering", metering)


def _refuse(reason="Plan limit reached", error_code="ENTITLEMENT_LIMIT"):
    return SimpleNamespace(allowed=False, reason=reason, error_code=error_code)


def _allow():
    return SimpleNamespace(allowed=True, reason="", error_code="")


def _run_activity(fn, activity_input):
    return asyncio.run(ActivityEnvironment().run(fn, activity_input))


# ---------------------------------------------------------------------------
# The helper
# ---------------------------------------------------------------------------


class TestTheHelper:
    @pytest.fixture(autouse=True)
    def no_connection_housekeeping(self, monkeypatch):
        """These tests have no database access, and the real call needs it once an
        earlier test in the same worker has left a connection open.
        """
        monkeypatch.setattr("django.db.close_old_connections", lambda: None)

    def test_the_guard_these_tests_rely_on_is_on(self):
        """Without this the activity tests below could pass with the guard off."""

        async def read_in_a_loop():
            return Organization.objects.count()

        with pytest.raises(SynchronousOnlyOperation):
            asyncio.run(read_in_a_loop())

    def test_an_allowed_check_goes_on(self, monkeypatch):
        calls = []
        _install_usage_modules(
            monkeypatch, lambda org, event: calls.append((org, event)) or _allow()
        )

        decision = usage_precheck.check_synthetic_data_usage("a", "org-1")

        assert decision.allowed
        assert calls == [("org-1", "synthetic_data_generation")]

    def test_a_refusal_carries_the_reason(self, monkeypatch):
        _install_usage_modules(monkeypatch, lambda *_: _refuse("Out of credits"))

        decision = usage_precheck.check_synthetic_data_usage("a", "org-1")

        assert not decision.allowed
        assert decision.reason == "Out of credits"

    def test_a_refusal_without_a_reason_gets_the_default(self, monkeypatch):
        _install_usage_modules(monkeypatch, lambda *_: _refuse(reason=""))

        decision = usage_precheck.check_synthetic_data_usage("a", "org-1")

        assert decision.reason == "Usage limit exceeded"

    def test_observing_logs_the_refusal_and_goes_on(self, monkeypatch):
        _install_usage_modules(monkeypatch, lambda *_: _refuse("Out of credits"))

        with structlog.testing.capture_logs() as logs:
            decision = usage_precheck.check_synthetic_data_usage(
                "add_scenario_columns_activity", "org-1", observe=True
            )

        assert decision.allowed
        would_refuse = [e for e in logs if e["event"] == "usage_precheck_would_refuse"]
        assert len(would_refuse) == 1
        assert would_refuse[0]["organization_id"] == "org-1"
        assert would_refuse[0]["error_code"] == "ENTITLEMENT_LIMIT"
        assert would_refuse[0]["activity"] == "add_scenario_columns_activity"

    def test_observing_stays_quiet_when_the_check_allows(self, monkeypatch):
        _install_usage_modules(monkeypatch, lambda *_: _allow())

        with structlog.testing.capture_logs() as logs:
            usage_precheck.check_synthetic_data_usage("a", "org-1", observe=True)

        assert [e for e in logs if e["event"] == "usage_precheck_would_refuse"] == []

    @pytest.mark.parametrize(
        "outage",
        [
            RedisConnectionError("redis is down"),
            RedisTimeoutError("redis timed out"),
            OperationalError("the database is down"),
            InterfaceError("the connection is closed"),
        ],
    )
    def test_an_outage_of_a_store_leaves_the_helper_as_unavailable(
        self, monkeypatch, outage
    ):
        """No fail-open: the check did not run, and the caller is told so."""

        def check(*_):
            raise outage

        _install_usage_modules(monkeypatch, check)

        with pytest.raises(UsageCheckUnavailable) as caught:
            usage_precheck.check_synthetic_data_usage("a", "org-1")

        assert caught.value.__cause__ is outage

    def test_an_outage_while_finding_the_organization_is_unavailable_too(
        self, monkeypatch
    ):
        _install_usage_modules(monkeypatch, lambda *_: _allow())

        def lookup():
            raise OperationalError("the database is down")

        with pytest.raises(UsageCheckUnavailable):
            usage_precheck.check_synthetic_data_usage("a", lookup)

    def test_connections_are_closed_before_and_after_whatever_happens(
        self, monkeypatch
    ):
        closed = MagicMock()
        monkeypatch.setattr("django.db.close_old_connections", closed)

        def check(*_):
            raise RedisConnectionError("redis is down")

        _install_usage_modules(monkeypatch, check)

        with pytest.raises(UsageCheckUnavailable):
            usage_precheck.check_synthetic_data_usage("a", "org-1")

        assert closed.call_count == 2

    def test_observing_logs_the_dimension_too(self, monkeypatch):
        refusal = _refuse("Out of credits")
        refusal.dimension = "synthetic_data_generation"
        _install_usage_modules(monkeypatch, lambda *_: refusal)

        with structlog.testing.capture_logs() as logs:
            usage_precheck.check_synthetic_data_usage("a", "org-1", observe=True)

        (entry,) = [e for e in logs if e["event"] == "usage_precheck_would_refuse"]
        assert entry["dimension"] == "synthetic_data_generation"

    @pytest.mark.parametrize(
        "fault",
        [
            SynchronousOnlyOperation("called from a running loop"),
            ValueError("a plan the billing config does not know"),
            KeyError("event type"),
            TypeError("None is not callable"),
        ],
    )
    def test_any_other_error_leaves_the_helper(self, monkeypatch, fault):
        """The catch-all stays gone: a fault in the code or its configuration surfaces."""

        def check(*_):
            raise fault

        _install_usage_modules(monkeypatch, check)

        with pytest.raises(type(fault)):
            usage_precheck.check_synthetic_data_usage("a", "org-1")

    def test_a_lookup_that_finds_nothing_is_not_hidden(self, monkeypatch):
        _install_usage_modules(monkeypatch, lambda *_: _allow())

        def lookup():
            raise Scenarios.DoesNotExist("gone")

        with pytest.raises(Scenarios.DoesNotExist):
            usage_precheck.check_synthetic_data_usage("a", lookup)

    def test_the_lookup_runs_before_the_check(self, monkeypatch):
        order = []
        _install_usage_modules(
            monkeypatch, lambda org, event: order.append(("check", org)) or _allow()
        )

        def lookup():
            order.append(("lookup", None))
            return uuid.UUID("00000000-0000-0000-0000-000000000009")

        usage_precheck.check_synthetic_data_usage("a", lookup)

        assert order == [
            ("lookup", None),
            ("check", "00000000-0000-0000-0000-000000000009"),
        ]

    @pytest.mark.parametrize("missing", [None, "", lambda: None])
    def test_no_organization_skips_the_check_and_says_so(self, monkeypatch, missing):
        check = MagicMock()
        _install_usage_modules(monkeypatch, check)

        with structlog.testing.capture_logs() as logs:
            decision = usage_precheck.check_synthetic_data_usage(
                "_extract_intents_sync", missing
            )

        assert decision.allowed
        check.assert_not_called()
        skipped = [e for e in logs if e["event"] == "usage_check_skipped_no_org_id"]
        assert [e["activity"] for e in skipped] == ["_extract_intents_sync"]

    def test_an_install_without_ee_has_no_limit_to_check(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "ee.usage.services.metering", None)

        with structlog.testing.capture_logs() as logs:
            decision = usage_precheck.check_synthetic_data_usage("a", "org-1")

        assert decision.allowed
        assert [e["event"] for e in logs] == ["usage_check_skipped_no_ee"]
        assert logs[0]["organization_id"] == "org-1"

    @pytest.mark.parametrize(
        "module", ["ee.usage.schemas.event_types", "ee.usage.services.metering"]
    )
    def test_an_enterprise_module_that_is_not_there_has_no_limit_to_check(
        self, monkeypatch, module
    ):
        monkeypatch.setitem(sys.modules, module, None)

        decision = usage_precheck.check_synthetic_data_usage("a", "org-1")

        assert decision.allowed

    def test_a_broken_import_inside_the_enterprise_code_does_not_read_as_no_ee(
        self, monkeypatch
    ):
        """The enterprise module is there, but a dependency of it cannot be found."""

        class BrokenLoader(importlib.abc.Loader):
            def create_module(self, spec):
                return None

            def exec_module(self, module):
                raise ModuleNotFoundError(
                    "No module named 'a_dependency'", name="a_dependency"
                )

        class Finder(importlib.abc.MetaPathFinder):
            def find_spec(self, name, path, target=None):
                if name == "ee.usage.services.metering":
                    return importlib.machinery.ModuleSpec(name, BrokenLoader())
                return None

        for parent in ("ee", "ee.usage", "ee.usage.services"):
            package = ModuleType(parent)
            package.__path__ = []
            monkeypatch.setitem(sys.modules, parent, package)
        monkeypatch.delitem(sys.modules, "ee.usage.services.metering", raising=False)
        monkeypatch.setitem(
            sys.modules,
            "ee.usage.schemas.event_types",
            SimpleNamespace(
                BillingEventType=SimpleNamespace(SYNTHETIC_DATA_GENERATION="x")
            ),
        )
        monkeypatch.setattr(sys, "meta_path", [Finder(), *sys.meta_path])

        with pytest.raises(ModuleNotFoundError) as raised:
            usage_precheck.check_synthetic_data_usage("a", "org-1")

        assert raised.value.name == "a_dependency"

    def test_the_organization_is_logged_as_a_string(self, monkeypatch):
        seen = []
        _install_usage_modules(
            monkeypatch, lambda org, event: seen.append(org) or _allow()
        )
        org = uuid.uuid4()

        usage_precheck.check_synthetic_data_usage("a", org)

        assert seen == [str(org)]

    def test_the_enforce_setting_is_off_by_default_and_turns_on(self, settings):
        settings.SIMULATE_USAGE_PRECHECK_ENFORCE_NEW_SITES = False
        assert usage_precheck.observe_new_sites() is True
        settings.SIMULATE_USAGE_PRECHECK_ENFORCE_NEW_SITES = True
        assert usage_precheck.observe_new_sites() is False


# ---------------------------------------------------------------------------
# The activities that are `async def`, with the guard on and rows committed
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
class TestTheAsyncActivities:
    @pytest.fixture
    def scenario(self, organization, workspace):
        return Scenarios.objects.create(
            name="Usage pre-check scenario",
            source="source",
            scenario_type=Scenarios.ScenarioTypes.DATASET,
            organization=organization,
            workspace=workspace,
        )

    @pytest.fixture
    def add_columns_input(self, scenario):
        return AddScenarioColumnsInput(
            dataset_id=str(uuid.uuid4()),
            scenario_id=str(scenario.id),
            columns_info=[{"name": "extra", "data_type": "text"}],
            column_ids=[str(uuid.uuid4())],
        )

    @pytest.fixture
    def half_made_columns(self, organization, workspace, user, scenario):
        """What the view leaves behind: new columns Running, with running cells."""
        dataset = Dataset.no_workspace_objects.create(
            name="Usage pre-check dataset",
            organization=organization,
            workspace=workspace,
            user=user,
            source=DatasetSourceChoices.SCENARIO.value,
        )
        old = Column.objects.create(
            dataset=dataset,
            name="input",
            data_type="text",
            source=SourceChoices.OTHERS.value,
            status=StatusType.COMPLETED.value,
        )
        new = [
            Column.objects.create(
                dataset=dataset,
                name=name,
                data_type="text",
                source=SourceChoices.OTHERS.value,
                status=StatusType.RUNNING.value,
            )
            for name in ("tone", "locale")
        ]
        rows = [Row.objects.create(dataset=dataset, order=i) for i in range(2)]
        for row in rows:
            Cell.objects.create(
                dataset=dataset,
                column=old,
                row=row,
                value="kept",
                status=CellStatus.PASS.value,
            )
            for column in new:
                Cell.objects.create(
                    dataset=dataset,
                    column=column,
                    row=row,
                    value=None,
                    status=CellStatus.RUNNING.value,
                )
        scenario.dataset = dataset
        scenario.save()
        return SimpleNamespace(
            dataset=dataset,
            old=old,
            new=new,
            input=AddScenarioColumnsInput(
                dataset_id=str(dataset.id),
                scenario_id=str(scenario.id),
                columns_info=[{"name": c.name, "data_type": "text"} for c in new],
                column_ids=[str(c.id) for c in new],
            ),
        )

    def test_a_refusal_ends_the_new_columns_and_their_cells(
        self, monkeypatch, settings, half_made_columns
    ):
        settings.SIMULATE_USAGE_PRECHECK_ENFORCE_NEW_SITES = True
        _install_usage_modules(monkeypatch, lambda *_: _refuse("Over limit"))
        task = MagicMock()
        monkeypatch.setattr(
            "simulate.tasks.scenario_tasks.add_scenario_columns_task", task
        )
        data = half_made_columns

        with pytest.raises(ApplicationError):
            _run_activity(activities.add_scenario_columns_activity, data.input)

        task.assert_not_called()
        assert set(
            Column.objects.filter(id__in=[c.id for c in data.new]).values_list(
                "status", flat=True
            )
        ) == {StatusType.FAILED.value}
        new_cells = Cell.objects.filter(column__in=data.new)
        assert new_cells.count() == 2 * 2
        assert set(new_cells.values_list("status", flat=True)) == {
            CellStatus.ERROR.value
        }
        # Nothing is left running, and what was there before is untouched
        assert not Column.objects.filter(
            dataset=data.dataset, status=StatusType.RUNNING.value
        ).exists()
        assert not Cell.objects.filter(
            dataset=data.dataset, status=CellStatus.RUNNING.value
        ).exists()
        assert Column.objects.get(id=data.old.id).status == StatusType.COMPLETED.value
        assert set(
            Cell.objects.filter(column=data.old).values_list("status", flat=True)
        ) == {CellStatus.PASS.value}

    def test_a_refusal_keeps_a_cell_the_workflow_already_filled(
        self, monkeypatch, settings, half_made_columns
    ):
        settings.SIMULATE_USAGE_PRECHECK_ENFORCE_NEW_SITES = True
        _install_usage_modules(monkeypatch, lambda *_: _refuse("Over limit"))
        data = half_made_columns
        filled = Cell.objects.filter(column=data.new[0]).first()
        filled.value = "generated"
        filled.status = CellStatus.PASS.value
        filled.save()

        with pytest.raises(ApplicationError):
            _run_activity(activities.add_scenario_columns_activity, data.input)

        filled.refresh_from_db()
        assert (filled.value, filled.status) == ("generated", CellStatus.PASS.value)

    def test_a_cleanup_database_error_does_not_replace_the_refusal(
        self, monkeypatch, settings, half_made_columns
    ):
        settings.SIMULATE_USAGE_PRECHECK_ENFORCE_NEW_SITES = True
        _install_usage_modules(monkeypatch, lambda *_: _refuse("Over limit"))
        monkeypatch.setattr(
            "simulate.tasks.scenario_tasks._end_running_cells",
            MagicMock(side_effect=OperationalError("stale connection")),
        )
        data = half_made_columns

        with structlog.testing.capture_logs() as logs:
            with pytest.raises(ApplicationError) as refused:
                _run_activity(activities.add_scenario_columns_activity, data.input)

        assert "Over limit" in str(refused.value)
        assert [e["event"] for e in logs if "cleanup" in e["event"]] == [
            "unfinished_columns_cleanup_failed"
        ]
        # The next step still ran
        assert set(
            Column.objects.filter(id__in=[c.id for c in data.new]).values_list(
                "status", flat=True
            )
        ) == {StatusType.FAILED.value}

    def test_a_logged_refusal_leaves_the_new_columns_and_cells_to_the_task(
        self, monkeypatch, settings, half_made_columns
    ):
        settings.SIMULATE_USAGE_PRECHECK_ENFORCE_NEW_SITES = False
        _install_usage_modules(monkeypatch, lambda *_: _refuse("Over limit"))
        task = MagicMock()
        monkeypatch.setattr(
            "simulate.tasks.scenario_tasks.add_scenario_columns_task", task
        )
        data = half_made_columns

        _run_activity(activities.add_scenario_columns_activity, data.input)

        task.assert_called_once()
        assert set(
            Column.objects.filter(id__in=[c.id for c in data.new]).values_list(
                "status", flat=True
            )
        ) == {StatusType.RUNNING.value}
        assert (
            Cell.objects.filter(
                column__in=data.new, status=CellStatus.RUNNING.value
            ).count()
            == 2 * 2
        )

    def test_the_cleanup_activity_ends_what_no_generation_will_fill(
        self, half_made_columns
    ):
        data = half_made_columns

        _run_activity(activities.end_unfinished_columns_activity, data.input)

        assert not Column.objects.filter(
            dataset=data.dataset, status=StatusType.RUNNING.value
        ).exists()
        assert set(
            Column.objects.filter(id__in=[c.id for c in data.new]).values_list(
                "status", flat=True
            )
        ) == {StatusType.FAILED.value}
        assert set(
            Cell.objects.filter(column__in=data.new).values_list("status", flat=True)
        ) == {CellStatus.ERROR.value}
        assert Column.objects.get(id=data.old.id).status == StatusType.COMPLETED.value
        assert set(
            Cell.objects.filter(column=data.old).values_list("status", flat=True)
        ) == {CellStatus.PASS.value}

    def test_the_cleanup_activity_keeps_a_column_a_workflow_finished(
        self, half_made_columns
    ):
        data = half_made_columns
        finished = data.new[0]
        Column.objects.filter(id=finished.id).update(status=StatusType.COMPLETED.value)
        Cell.objects.filter(column=finished).update(
            value="generated", status=CellStatus.PASS.value
        )

        _run_activity(activities.end_unfinished_columns_activity, data.input)

        assert Column.objects.get(id=finished.id).status == StatusType.COMPLETED.value
        assert set(
            Cell.objects.filter(column=finished).values_list("status", flat=True)
        ) == {CellStatus.PASS.value}

    def test_the_cleanup_activity_is_registered_with_the_worker(self):
        assert activities.end_unfinished_columns_activity in activities.ALL_ACTIVITIES
        assert "end_unfinished_columns_activity" in activities.__all__

    def test_a_store_outage_fails_adding_columns(
        self, monkeypatch, settings, add_columns_input
    ):
        settings.SIMULATE_USAGE_PRECHECK_ENFORCE_NEW_SITES = False

        def check(*_):
            raise RedisConnectionError("redis is down")

        _install_usage_modules(monkeypatch, check)
        task = MagicMock()
        monkeypatch.setattr(
            "simulate.tasks.scenario_tasks.add_scenario_columns_task", task
        )

        with pytest.raises(UsageCheckUnavailable):
            _run_activity(activities.add_scenario_columns_activity, add_columns_input)

        task.assert_not_called()

    def test_adding_columns_over_the_limit_is_refused_when_enforced(
        self, monkeypatch, settings, organization, add_columns_input
    ):
        settings.SIMULATE_USAGE_PRECHECK_ENFORCE_NEW_SITES = True
        seen = []
        _install_usage_modules(
            monkeypatch, lambda org, event: seen.append(org) or _refuse("Over limit")
        )
        task = MagicMock()
        monkeypatch.setattr(
            "simulate.tasks.scenario_tasks.add_scenario_columns_task", task
        )

        with pytest.raises(ApplicationError) as refused:
            _run_activity(activities.add_scenario_columns_activity, add_columns_input)

        assert "Over limit" in str(refused.value)
        assert refused.value.non_retryable
        assert seen == [str(organization.id)]
        task.assert_not_called()

    def test_adding_columns_over_the_limit_is_logged_when_the_setting_is_off(
        self, monkeypatch, settings, organization, add_columns_input
    ):
        settings.SIMULATE_USAGE_PRECHECK_ENFORCE_NEW_SITES = False
        _install_usage_modules(monkeypatch, lambda *_: _refuse("Over limit"))
        task = MagicMock()
        monkeypatch.setattr(
            "simulate.tasks.scenario_tasks.add_scenario_columns_task", task
        )

        with structlog.testing.capture_logs() as logs:
            _run_activity(activities.add_scenario_columns_activity, add_columns_input)

        task.assert_called_once()
        would_refuse = [e for e in logs if e["event"] == "usage_precheck_would_refuse"]
        assert [e["organization_id"] for e in would_refuse] == [str(organization.id)]
        assert [e for e in logs if e["event"] == "usage_precheck_failed"] == []

    def test_adding_columns_inside_the_limit_goes_ahead_when_enforced(
        self, monkeypatch, settings, add_columns_input
    ):
        settings.SIMULATE_USAGE_PRECHECK_ENFORCE_NEW_SITES = True
        _install_usage_modules(monkeypatch, lambda *_: _allow())
        task = MagicMock()
        monkeypatch.setattr(
            "simulate.tasks.scenario_tasks.add_scenario_columns_task", task
        )

        _run_activity(activities.add_scenario_columns_activity, add_columns_input)

        task.assert_called_once()

    def test_adding_columns_for_a_scenario_that_is_gone_fails_loudly(
        self, monkeypatch, settings
    ):
        settings.SIMULATE_USAGE_PRECHECK_ENFORCE_NEW_SITES = True
        _install_usage_modules(monkeypatch, lambda *_: _allow())
        task = MagicMock()
        monkeypatch.setattr(
            "simulate.tasks.scenario_tasks.add_scenario_columns_task", task
        )
        missing = AddScenarioColumnsInput(
            dataset_id=str(uuid.uuid4()),
            scenario_id=str(uuid.uuid4()),
            columns_info=[],
            column_ids=[],
        )

        with pytest.raises(Scenarios.DoesNotExist):
            _run_activity(activities.add_scenario_columns_activity, missing)

        task.assert_not_called()

    @pytest.mark.parametrize(
        ("activity_name", "input_type", "payload"),
        [
            (
                "generate_synthetic_data_activity",
                GenerateSyntheticDataInput,
                {"generation_payload": {"rows": 1}, "branch_metadata": []},
            ),
            (
                "generate_column_data_activity",
                GenerateColumnDataInput,
                {"generation_payload": {"columns": ["a"]}},
            ),
        ],
    )
    def test_generation_with_a_cold_cache_gets_the_checks_answer(
        self, monkeypatch, organization, activity_name, input_type, payload
    ):
        """A check that reads Postgres (a cold cache) refuses cleanly, not as a failure."""

        def check_that_reads_the_database(org, event):
            assert Organization.objects.filter(id=org).exists()
            return _refuse("Plan limit reached")

        _install_usage_modules(monkeypatch, check_that_reads_the_database)
        activity_input = input_type(organization_id=str(organization.id), **payload)

        result = _run_activity(getattr(activities, activity_name), activity_input)

        assert result.status == "FAILED"
        assert result.error == "Plan limit reached"

    def test_the_cleanup_activity_tries_both_steps_and_raises_so_it_is_retried(
        self, monkeypatch, half_made_columns
    ):
        data = half_made_columns
        monkeypatch.setattr(
            "simulate.tasks.scenario_tasks._end_running_cells",
            MagicMock(side_effect=OperationalError("stale connection")),
        )

        with pytest.raises(OperationalError):
            _run_activity(activities.end_unfinished_columns_activity, data.input)

        # The other step still ran, so a retry only has the cells left
        assert set(
            Column.objects.filter(id__in=[c.id for c in data.new]).values_list(
                "status", flat=True
            )
        ) == {StatusType.FAILED.value}

    def test_the_cleanup_only_touches_columns_of_its_own_dataset(
        self, organization, workspace, user, half_made_columns
    ):
        data = half_made_columns
        other = Dataset.no_workspace_objects.create(
            name="Another dataset",
            organization=organization,
            workspace=workspace,
            user=user,
            source=DatasetSourceChoices.SCENARIO.value,
        )
        elsewhere = Column.objects.create(
            dataset=other,
            name="tone",
            data_type="text",
            source=SourceChoices.OTHERS.value,
            status=StatusType.RUNNING.value,
        )
        wrong_dataset = AddScenarioColumnsInput(
            dataset_id=str(other.id),
            scenario_id=data.input.scenario_id,
            columns_info=data.input.columns_info,
            column_ids=data.input.column_ids,
        )

        _run_activity(activities.end_unfinished_columns_activity, wrong_dataset)

        # The ids named belong to another dataset: they stay as they were
        assert set(
            Column.objects.filter(id__in=[c.id for c in data.new]).values_list(
                "status", flat=True
            )
        ) == {StatusType.RUNNING.value}
        assert Column.objects.get(id=elsewhere.id).status == StatusType.RUNNING.value

    def test_the_cleanup_closes_connections_before_and_after(
        self, monkeypatch, half_made_columns
    ):
        closed = MagicMock()
        monkeypatch.setattr("django.db.close_old_connections", closed)

        _run_activity(
            activities.end_unfinished_columns_activity, half_made_columns.input
        )

        assert closed.call_count >= 2

    @pytest.mark.parametrize(
        ("activity_name", "input_type", "payload"),
        [
            (
                "generate_synthetic_data_activity",
                GenerateSyntheticDataInput,
                {"generation_payload": {"rows": 1}, "branch_metadata": []},
            ),
            (
                "generate_column_data_activity",
                GenerateColumnDataInput,
                {"generation_payload": {"columns": ["a"]}},
            ),
        ],
    )
    def test_generation_during_a_store_outage_fails_the_attempt_for_a_retry(
        self, monkeypatch, organization, activity_name, input_type, payload
    ):
        def check(*_):
            raise RedisConnectionError("redis is down")

        _install_usage_modules(monkeypatch, check)
        activity_input = input_type(organization_id=str(organization.id), **payload)

        with pytest.raises(UsageCheckUnavailable):
            _run_activity(getattr(activities, activity_name), activity_input)

    def test_preparing_a_scenario_during_a_store_outage_fails_the_attempt_for_a_retry(
        self, monkeypatch, scenario
    ):
        def check(*_):
            raise RedisConnectionError("redis is down")

        _install_usage_modules(monkeypatch, check)

        with pytest.raises(UsageCheckUnavailable):
            _run_activity(
                activities.prepare_scenario_activity,
                PrepareScenarioInput(scenario_id=str(scenario.id), validated_data={}),
            )

    def test_an_outage_after_setup_comes_back_failed_and_is_not_retried(
        self, monkeypatch, scenario
    ):
        """Setup has generated the graph by then, so a retry would generate it again."""
        _install_usage_modules(monkeypatch, lambda *_: _allow())
        setups = []

        def setup(scenario_id, validated_data):
            setups.append(scenario_id)
            return {"status": "COMPLETED", "graph_id": "graph-1"}

        def intents(*args, **kwargs):
            raise UsageCheckUnavailable("redis is down")

        monkeypatch.setattr(activities, "_setup_graph_scenario_sync", setup)
        monkeypatch.setattr(activities, "_extract_intents_sync", intents)
        monkeypatch.setattr(
            activities,
            "_get_branches_sync",
            lambda *a, **k: {"status": "COMPLETED", "branches": []},
        )

        result = _run_activity(
            activities.prepare_scenario_activity,
            PrepareScenarioInput(scenario_id=str(scenario.id), validated_data={}),
        )

        assert result.status == "FAILED"
        assert "redis is down" in result.error
        assert setups == [str(scenario.id)]

    def test_preparing_a_scenario_over_the_limit_still_comes_back_failed(
        self, monkeypatch, scenario
    ):
        _install_usage_modules(monkeypatch, lambda *_: _refuse("Plan limit reached"))

        result = _run_activity(
            activities.prepare_scenario_activity,
            PrepareScenarioInput(scenario_id=str(scenario.id), validated_data={}),
        )

        assert result.status == "FAILED"
        assert "Plan limit reached" in result.error

    def test_generating_cases_during_a_store_outage_fails_the_attempt_for_a_retry(
        self, monkeypatch, organization
    ):
        def check(*_):
            raise RedisConnectionError("redis is down")

        _install_usage_modules(monkeypatch, check)

        with pytest.raises(UsageCheckUnavailable):
            _run_activity(
                activities.generate_cases_for_intent_activity,
                GenerateCasesForIntentInput(
                    intent_id="intent-1",
                    intent_value="refund",
                    branches_metadata=[],
                    agent_definition_data={},
                    batch_size=1,
                    agent_context={"organization_id": str(organization.id)},
                ),
            )

    def test_generating_cases_over_the_limit_still_comes_back_failed(
        self, monkeypatch, organization
    ):
        _install_usage_modules(monkeypatch, lambda *_: _refuse("Plan limit reached"))

        result = _run_activity(
            activities.generate_cases_for_intent_activity,
            GenerateCasesForIntentInput(
                intent_id="intent-1",
                intent_value="refund",
                branches_metadata=[],
                agent_definition_data={},
                batch_size=1,
                agent_context={"organization_id": str(organization.id)},
            ),
        )

        assert result.status == "FAILED"

    @pytest.fixture
    def graph_input(self, half_made_columns):
        return CreateGraphScenarioWorkflowInput(
            validated_data={}, scenario_id=half_made_columns.input.scenario_id
        )

    def test_the_graph_activity_over_the_limit_comes_back_failed(
        self, monkeypatch, graph_input
    ):
        _install_usage_modules(monkeypatch, lambda *_: _refuse("Plan limit reached"))
        body = MagicMock()
        monkeypatch.setattr(activities, "_create_graph_scenario_sync", body)

        result = _run_activity(activities.create_graph_scenario_activity, graph_input)

        assert result.status == "FAILED"
        assert result.error == "Plan limit reached"
        body.assert_not_called()

    def test_the_graph_activity_reads_the_organization_on_a_worker_thread(
        self, monkeypatch, graph_input, half_made_columns
    ):
        seen = []

        def check(org, event):
            seen.append(org)
            return _allow()

        _install_usage_modules(monkeypatch, check)
        monkeypatch.setattr(
            activities,
            "_create_graph_scenario_sync",
            MagicMock(return_value={"status": "COMPLETED", "scenario_id": "s-1"}),
        )

        result = _run_activity(activities.create_graph_scenario_activity, graph_input)

        assert result.status == "COMPLETED"
        assert seen == [str(half_made_columns.dataset.organization_id)]

    def test_the_graph_activity_keeps_a_store_outage_as_failed(
        self, monkeypatch, graph_input
    ):
        """The v1 graph activity returns FAILED for any error, as it always has."""

        def check(*_):
            raise RedisConnectionError("redis is down")

        _install_usage_modules(monkeypatch, check)

        result = _run_activity(activities.create_graph_scenario_activity, graph_input)

        assert result.status == "FAILED"

    def test_generation_without_an_organization_is_not_blocked(self, monkeypatch):
        check = MagicMock()
        _install_usage_modules(monkeypatch, check)
        monkeypatch.setitem(
            sys.modules, "ee.agenthub.synthetic_data_agent.synthetic_data_agent", None
        )
        activity_input = GenerateSyntheticDataInput(
            generation_payload={"rows": 1},
            branch_metadata=[],
            organization_id=None,
        )

        with structlog.testing.capture_logs() as logs:
            _run_activity(activities.generate_synthetic_data_activity, activity_input)

        check.assert_not_called()
        assert any(e["event"] == "usage_check_skipped_no_org_id" for e in logs)


# ---------------------------------------------------------------------------
# Pins on the file, so the catch-all and the stray calls do not come back
# ---------------------------------------------------------------------------


def _activities_tree():
    return ast.parse(ACTIVITIES_FILE.read_text())


class TestTheActivitiesFile:
    def test_no_usage_check_is_called_outside_the_helper(self):
        tree = _activities_tree()
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        imported = {
            alias.name
            for n in ast.walk(tree)
            if isinstance(n, ast.ImportFrom)
            for alias in n.names
        }

        assert "check_usage" not in names
        assert "check_usage" not in imported

    def test_nothing_logs_the_old_swallowed_pre_check(self):
        assert "usage_precheck_failed" not in ACTIVITIES_FILE.read_text()

    def test_every_site_that_checks_goes_through_the_helper(self):
        tree = _activities_tree()
        sites = [
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name)
            and n.func.id == "check_synthetic_data_usage"
        ]
        wrapped = [
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Call)
            and isinstance(n.func.func, ast.Name)
            and n.func.func.id == "otel_sync_to_async"
            and n.func.args
            and isinstance(n.func.args[0], ast.Name)
            and n.func.args[0].id == "check_synthetic_data_usage"
        ]

        # 13 checks in all: 9 plain functions call it, 4 async bodies wrap it.
        assert len(sites) == 9
        assert len(wrapped) == 4

    def test_no_async_body_calls_the_helper_on_the_event_loop(self):
        tree = _activities_tree()
        for fn in (n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef)):
            for call in (n for n in ast.walk(fn) if isinstance(n, ast.Call)):
                if (
                    isinstance(call.func, ast.Name)
                    and call.func.id == "check_synthetic_data_usage"
                ):
                    raise AssertionError(
                        f"{fn.name} calls the usage check on the event loop"
                    )

    def test_the_helper_swallows_nothing(self):
        """Its handlers: a missing enterprise module, and the store outages it re-raises."""
        tree = ast.parse(Path(usage_precheck.__file__).read_text())
        handlers = [n for n in ast.walk(tree) if isinstance(n, ast.ExceptHandler)]

        caught = {}
        for handler in handlers:
            assert handler.type is not None, "a bare except"
            names = {p.id for p in ast.walk(handler.type) if isinstance(p, ast.Name)}
            assert "Exception" not in names
            assert "BaseException" not in names
            caught[frozenset(names)] = handler

        assert set(caught) == {
            frozenset({"ModuleNotFoundError"}),
            frozenset({"_STORE_OUTAGES"}),
        }
        outage_handler = caught[frozenset({"_STORE_OUTAGES"})]
        assert any(isinstance(n, ast.Raise) for n in ast.walk(outage_handler))

    def test_the_async_sites_hand_the_helper_to_a_worker_thread(self):
        tree = _activities_tree()
        wrappers = [
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Call)
            and isinstance(n.func.func, ast.Name)
            and n.func.func.id == "otel_sync_to_async"
            and n.func.args
            and isinstance(n.func.args[0], ast.Name)
            and n.func.args[0].id == "check_synthetic_data_usage"
        ]

        assert len(wrappers) == 4
        for wrapper in wrappers:
            keywords = {k.arg: k.value for k in wrapper.func.keywords}
            assert isinstance(keywords.get("thread_sensitive"), ast.Constant)
            assert keywords["thread_sensitive"].value is False

    @pytest.mark.parametrize(
        "name",
        [
            "generate_synthetic_data_activity",
            "generate_column_data_activity",
            "generate_cases_for_intent_activity",
            "prepare_scenario_activity",
            "_generate_cases_for_intent_sync",
        ],
    )
    def test_the_sites_that_are_retried_let_an_unavailable_check_leave(self, name):
        tree = _activities_tree()
        (fn,) = [
            n
            for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name
        ]
        handlers = [
            h
            for t in ast.walk(fn)
            if isinstance(t, ast.Try)
            for h in t.handlers
            if isinstance(h.type, ast.Name) and h.type.id == "UsageCheckUnavailable"
        ]

        assert handlers
        assert all(isinstance(h.body[-1], ast.Raise) for h in handlers)


# ---------------------------------------------------------------------------
# The add-columns workflow ends what its activity left behind
# ---------------------------------------------------------------------------


def _workflow_input():
    return AddColumnsWorkflowInput(
        dataset_id="dataset-1",
        scenario_id="scenario-1",
        columns_info=[{"name": "tone", "data_type": "text"}],
        column_ids=["col-1"],
    )


def _run_workflow(execute_activity, patched=True):
    with (
        patch.object(workflows.workflow, "execute_activity", execute_activity),
        patch.object(workflows.workflow, "patched", return_value=patched),
    ):
        return asyncio.run(
            workflows.AddScenarioColumnsWorkflow().run(_workflow_input())
        )


def _activity_error():
    return ActivityError(
        "cleanup failed",
        scheduled_event_id=1,
        started_event_id=2,
        identity="worker",
        activity_type="end_unfinished_columns_activity",
        activity_id="2",
        retry_state=None,
    )


class TestTheWorkflowEndsWhatTheActivityLeft:
    def test_a_failed_activity_is_followed_by_the_cleanup_and_the_same_error(self):
        calls = []

        async def execute_activity(name, activity_input, **kwargs):
            calls.append((name, activity_input, kwargs))
            if name == "add_scenario_columns_activity":
                raise RuntimeError("redis is down")

        with pytest.raises(RuntimeError, match="redis is down"):
            _run_workflow(execute_activity)

        assert [c[0] for c in calls] == [
            "add_scenario_columns_activity",
            "end_unfinished_columns_activity",
        ]
        assert calls[1][1].dataset_id == "dataset-1"
        assert calls[1][1].column_ids == ["col-1"]
        # The cleanup is its own short activity, not part of the 12-hour attempt
        assert calls[1][2]["start_to_close_timeout"].total_seconds() == 120

    def test_a_workflow_that_succeeds_runs_no_cleanup(self):
        execute_activity = AsyncMock(return_value=None)

        result = _run_workflow(execute_activity)

        assert result.status == "COMPLETED"
        assert [c.args[0] for c in execute_activity.await_args_list] == [
            "add_scenario_columns_activity"
        ]

    def test_a_cleanup_that_fails_does_not_replace_the_activitys_error(self):
        async def execute_activity(name, activity_input, **kwargs):
            if name == "add_scenario_columns_activity":
                raise RuntimeError("redis is down")
            raise _activity_error()

        with pytest.raises(RuntimeError, match="redis is down"):
            _run_workflow(execute_activity)

    def test_a_run_started_before_the_cleanup_existed_replays_as_it_did(self):
        execute_activity = AsyncMock(side_effect=RuntimeError("redis is down"))

        with pytest.raises(RuntimeError, match="redis is down"):
            _run_workflow(execute_activity, patched=False)

        assert execute_activity.await_count == 1

    def test_the_cleanup_runs_after_the_activity_not_during_its_retries(self):
        """The activity's own retry policy is unchanged; the cleanup is outside it."""
        kwargs_seen = {}

        async def execute_activity(name, activity_input, **kwargs):
            kwargs_seen[name] = kwargs
            if name == "add_scenario_columns_activity":
                raise RuntimeError("redis is down")

        with pytest.raises(RuntimeError):
            _run_workflow(execute_activity)

        retry = kwargs_seen["add_scenario_columns_activity"]["retry_policy"]
        assert retry.maximum_attempts == 3
