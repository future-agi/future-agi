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
import sys
import uuid
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest
import structlog
import structlog.testing
from django.core.exceptions import SynchronousOnlyOperation
from django.db import OperationalError
from redis.exceptions import ConnectionError as RedisConnectionError
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from accounts.models import Organization
from simulate.models import Scenarios
from tfc.temporal.simulate import activities, usage_precheck
from tfc.temporal.simulate.types import (
    AddScenarioColumnsInput,
    GenerateColumnDataInput,
    GenerateSyntheticDataInput,
)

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
            OperationalError("the database is down"),
        ],
    )
    def test_a_named_outage_lets_the_run_through_and_is_logged(
        self, monkeypatch, outage
    ):
        def check(*_):
            raise outage

        _install_usage_modules(monkeypatch, check)

        with structlog.testing.capture_logs() as logs:
            decision = usage_precheck.check_synthetic_data_usage("a", "org-1")

        assert decision.allowed
        errors = [
            e for e in logs if e["event"] == "usage_precheck_infrastructure_error"
        ]
        assert len(errors) == 1
        assert errors[0]["organization_id"] == "org-1"
        assert errors[0]["log_level"] == "error"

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

    def test_the_organization_is_logged_as_a_string(self, monkeypatch):
        seen = []
        _install_usage_modules(
            monkeypatch, lambda org, event: seen.append(org) or _allow()
        )
        org = uuid.uuid4()

        usage_precheck.check_synthetic_data_usage("a", org)

        assert seen == [str(org)]

    def test_new_sites_observe_until_the_setting_is_turned_on(self, settings):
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

    def test_adding_columns_over_the_limit_only_logs_while_observing(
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

    def test_the_helper_catches_only_the_named_errors(self):
        tree = ast.parse(Path(usage_precheck.__file__).read_text())
        handlers = [n for n in ast.walk(tree) if isinstance(n, ast.ExceptHandler)]

        names = []
        for handler in handlers:
            caught = handler.type
            assert caught is not None, "a bare except"
            for part in ast.walk(caught):
                if isinstance(part, ast.Name):
                    names.append(part.id)

        assert "Exception" not in names
        assert "BaseException" not in names
        assert set(names) == {"ImportError", "INFRASTRUCTURE_ERRORS"}
