"""Insights reports over the calls of a simulation run: what a launch reads,
what it refuses, and that a run's reports and Observe's never reach each
other through any route."""

# ruff: noqa: F811 (fixtures are imported and used by name)

from __future__ import annotations

import ast
import re
import uuid
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from simulate.models.test_execution import CallExecution, TestExecution
from tracer import urls as tracer_urls
from tracer.models.insights import InsightConfig, InsightRun, InsightUnit
from tracer.models.project import Project
from tracer.services import run_insights
from tracer.tests.run_insight_support import (  # noqa: F401
    chat_call,
    execution,
    make_execution,
)
from tracer.tests.test_insights_api import (  # noqa: F401
    CONFIGS,
    RUNS,
    insight_enabled,
    new_run_body,
)
from tracer.views import insights as observe

SPEC = {
    "name": "Why do calls fail?",
    "lens": "failures",
    "question": "Why do calls fail?",
}


def at(execution, tail=""):
    return f"/simulate/v3/test-executions/{execution.id}/insights/{tail}"


def calls_of(execution, count, **fields):
    scenario = execution.scenario
    CallExecution.objects.bulk_create(
        CallExecution(
            test_execution=execution,
            scenario=scenario,
            status=fields.get("status", CallExecution.CallStatus.COMPLETED),
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
        )
        for _ in range(count)
    )


def launch(client, execution, **extra):
    return client.post(at(execution, "runs/"), {"config": SPEC, **extra}, format="json")


def made(response):
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()["result"]


@pytest.fixture
def two_runs(execution, organization, workspace, user, auth_client):
    """Two finished runs of the organisation, each with a report started."""
    second = make_execution(organization, workspace, user, name="Other run")
    calls_of(execution, 3)
    calls_of(second, 2)
    return (
        execution,
        made(launch(auth_client, execution)),
        second,
        made(launch(auth_client, second)),
    )


# --- what a launch reads ---------------------------------------------------


@pytest.mark.django_db
class TestLaunch:
    def test_a_report_reads_every_finished_call_of_the_run(
        self, auth_client, execution, insight_enabled
    ):
        calls_of(execution, 3)
        calls_of(execution, 2, status=CallExecution.CallStatus.PENDING)
        gone = CallExecution.objects.filter(
            test_execution=execution, status=CallExecution.CallStatus.COMPLETED
        ).first()
        CallExecution.objects.filter(id=gone.id).update(deleted=True)
        result = made(launch(auth_client, execution))
        report = InsightRun.objects.get(id=result["run_id"])
        assert report.unit == "calls"
        assert report.test_execution_id == execution.id
        assert report.sample_size == report.population_size == 2
        assert report.settings["sampling"] == "all"
        assert report.settings["engine"]["kind"] == "builtin"
        assert InsightUnit.objects.filter(run=report).count() == 2
        config = InsightConfig.objects.get(id=result["config_id"])
        assert config.test_execution_id == execution.id and config.unit == "calls"
        # The report lives in the agent's hidden project.
        assert (
            Project.with_simulation.get(simulation_agent=execution.agent_definition).id
            == report.project_id
        )
        assert insight_enabled == [report.id]

    def test_the_server_sets_the_sample_the_engine_and_the_calls(
        self, auth_client, execution
    ):
        calls_of(execution, 4)
        result = made(
            launch(
                auth_client,
                execution,
                sample_size=1,
                unit="traces",
                engine={"kind": "omega"},
                population=[{"id": "x"}],
            )
        )
        report = InsightRun.objects.get(id=result["run_id"])
        assert report.sample_size == 4 and report.unit == "calls"
        assert report.settings["engine"]["kind"] == "builtin"
        assert not InsightUnit.objects.filter(run=report, unit_id="x").exists()

    def test_five_hundred_calls_are_read_and_five_hundred_and_one_refused(
        self, auth_client, execution
    ):
        calls_of(execution, run_insights.MAX_CALLS)
        report = InsightRun.objects.get(
            id=made(launch(auth_client, execution))["run_id"]
        )
        assert report.sample_size == 500 and report.settings["sampling"] == "all"
        InsightRun.objects.filter(id=report.id).update(status="completed")

        calls_of(execution, 1)
        refused = launch(auth_client, execution)
        assert refused.status_code == status.HTTP_400_BAD_REQUEST
        assert refused.json()["code"] == "too_many_calls"
        assert refused.json()["message"] == (
            "A report reads every call and can take at most 500; this run has 501."
        )
        assert InsightRun.objects.count() == 1

    def test_a_run_that_has_not_finished_is_refused(self, auth_client, execution):
        calls_of(execution, 2)
        TestExecution.objects.filter(id=execution.id).update(
            status=TestExecution.ExecutionStatus.RUNNING
        )
        refused = launch(auth_client, execution)
        assert refused.status_code == status.HTTP_409_CONFLICT
        assert refused.json()["code"] == "run_not_finished"
        for tail in ("estimate/",):
            assert (
                auth_client.post(at(execution, tail), {}, format="json").status_code
                == status.HTTP_409_CONFLICT
            )
        assert not InsightConfig.objects.exists()

    def test_a_run_with_no_finished_call_is_refused(self, auth_client, execution):
        refused = launch(auth_client, execution)
        assert refused.status_code == status.HTTP_400_BAD_REQUEST
        assert refused.json()["code"] == "no_calls"

    def test_the_estimate_counts_the_calls(self, auth_client, execution):
        calls_of(execution, 7)
        estimate = made(auth_client.post(at(execution, "estimate/"), {}, format="json"))
        assert estimate["calls"] == 7 and estimate["max_calls"] == 500

    def test_a_launch_is_refused_first_when_the_calls_are_past_retention(
        self, auth_client, execution
    ):
        calls_of(execution, 2)
        cutoff = timezone.now() + timedelta(days=1)
        with patch(
            "tracer.views.run_insights.trace_retention_cutoff", return_value=cutoff
        ):
            refused = launch(auth_client, execution)
        assert refused.status_code == status.HTTP_409_CONFLICT
        assert refused.json()["code"] == "source_expired"
        # Nothing was made that the first stage would retire.
        assert not InsightConfig.objects.exists()
        assert not InsightRun.objects.exists()

    def test_a_run_whose_agent_has_no_project_is_refused_without_a_guess(
        self, auth_client, execution
    ):
        from accounts.models.user import User
        from accounts.models.workspace import Workspace
        from tracer.services.simulation_project import SimulationProjectError

        calls_of(execution, 2)
        # A project of another organisation is in the table, as rows other
        # tests leave behind are on a shared run: the count must not depend on
        # which organisation the test client's request leaves in context.
        other = Organization.objects.create(name="Other organisation")
        owner = User.objects.create_user(
            email=f"o-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="x",
            name="Owner",
            organization=other,
        )
        Project.no_workspace_objects.create(
            name="Theirs",
            organization=other,
            workspace=Workspace.objects.create(
                name="Other",
                organization=other,
                is_default=True,
                is_active=True,
                created_by=owner,
            ),
            model_type="GenerativeLLM",
            trace_type="observe",
        )
        before = Project.with_simulation.count()
        with patch(
            "tracer.services.simulation_project.ensure_simulation_project",
            side_effect=SimulationProjectError("no"),
        ):
            refused = launch(auth_client, execution)
        assert refused.status_code == status.HTTP_409_CONFLICT
        assert refused.json()["code"] == "no_project"
        assert Project.with_simulation.count() == before
        assert not InsightConfig.objects.exists()

    def test_a_saved_setup_shows_the_calls_a_report_reads_not_a_default_sample(
        self, auth_client, execution
    ):
        calls_of(execution, 3)
        saved = made(auth_client.post(at(execution, "configs/"), SPEC, format="json"))
        assert saved["sample_size"] == 3
        calls_of(execution, 2)
        made(launch(auth_client, execution, config_id=saved["id"]))
        (listed,) = made(auth_client.get(at(execution, "configs/")))["configs"]
        assert listed["sample_size"] == 5

    def test_a_saved_report_runs_again_and_joins_the_one_in_flight(
        self, auth_client, execution
    ):
        calls_of(execution, 2)
        saved = made(auth_client.post(at(execution, "configs/"), SPEC, format="json"))
        listed = made(auth_client.get(at(execution, "configs/")))
        assert [c["id"] for c in listed["configs"]] == [saved["id"]]
        first = made(
            auth_client.post(
                at(execution, "runs/"), {"config_id": saved["id"]}, format="json"
            )
        )
        again = made(
            auth_client.post(
                at(execution, "runs/"), {"config_id": saved["id"]}, format="json"
            )
        )
        assert again["run_id"] == first["run_id"]


# --- the two kinds of report never reach each other --------------------------


@pytest.mark.django_db
class TestSeparation:
    def test_a_report_of_another_run_is_not_found_through_this_runs_address(
        self, auth_client, two_runs
    ):
        a, a_made, b, b_made = two_runs
        config, report = b_made["config_id"], b_made["run_id"]
        for method, tail, body in (
            ("get", f"configs/{config}/", None),
            ("delete", f"configs/{config}/", None),
            ("get", f"runs/{report}/", None),
            ("get", f"runs/{report}/units/", None),
            ("post", f"runs/{report}/ask/", {"question": "Why?"}),
            ("post", "runs/", {"config_id": config}),
        ):
            if method == "post":
                response = auth_client.post(at(a, tail), body, format="json")
            else:
                response = getattr(auth_client, method)(at(a, tail))
            assert response.status_code == status.HTTP_404_NOT_FOUND, (method, tail)
        # Neither was touched, and both still answer on their own run.
        assert InsightConfig.objects.filter(id=config, deleted=False).exists()
        assert (
            auth_client.get(at(b, f"runs/{report}/")).status_code == status.HTTP_200_OK
        )
        listed = made(auth_client.get(at(a, "configs/")))
        assert [c["id"] for c in listed["configs"]] == [str(a_made["config_id"])]

    def test_another_organisations_run_is_not_found(self, auth_client, execution):
        other = Organization.objects.create(name="Other organisation")
        from accounts.models.user import User
        from accounts.models.workspace import Workspace

        owner = User.objects.create_user(
            email=f"o-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="x",
            name="Owner",
            organization=other,
        )
        elsewhere = Workspace.objects.create(
            name="Other",
            organization=other,
            is_default=True,
            is_active=True,
            created_by=owner,
        )
        theirs = make_execution(other, elsewhere, owner, name="Theirs")
        calls_of(theirs, 2)
        for tail in ("configs/", f"configs/{uuid.uuid4()}/", f"runs/{uuid.uuid4()}/"):
            assert auth_client.get(at(theirs, tail)).status_code == 404
        assert (
            auth_client.post(
                at(theirs, "runs/"), {"config": SPEC}, format="json"
            ).status_code
            == 404
        )
        assert (
            auth_client.post(at(theirs, "estimate/"), {}, format="json").status_code
            == 404
        )
        assert not InsightConfig.objects.exists()

    def test_a_deleted_run_is_not_found(self, auth_client, execution):
        calls_of(execution, 2)
        TestExecution.objects.filter(id=execution.id).update(deleted=True)
        assert auth_client.get(at(execution, "configs/")).status_code == 404

    def test_observes_reports_are_not_found_through_a_run(
        self, auth_client, observe_project, execution
    ):
        body = new_run_body(observe_project)
        result = made(auth_client.post(RUNS, body, format="json"))
        assert (
            auth_client.get(
                at(execution, f"configs/{result['config_id']}/")
            ).status_code
            == 404
        )
        assert (
            auth_client.get(at(execution, f"runs/{result['run_id']}/")).status_code
            == 404
        )

    def test_a_runs_reports_are_not_found_through_any_of_observes_routes(
        self, auth_client, observe_project, execution
    ):
        """Every Observe route that takes a config or a report in its address,
        found from the route list, answers 404 for a run's own."""
        calls_of(execution, 2)
        result = made(launch(auth_client, execution))
        ids = {"config_id": result["config_id"], "run_id": result["run_id"]}
        tried = 0
        for pattern in tracer_urls.urlpatterns:
            route = str(pattern.pattern)
            names = re.findall(r"<uuid:(\w+)>", route)
            if not route.startswith("insights/") or not set(names) & set(ids):
                continue
            kwargs = {name: ids.get(name) or str(uuid.uuid4()) for name in names}
            path = "/tracer/" + route
            for name, value in kwargs.items():
                path = path.replace(f"<uuid:{name}>", str(value))
            view = pattern.callback.view_class
            for method in ("get", "post", "put", "patch", "delete"):
                if not hasattr(view, method):
                    continue
                payload = {
                    "project_id": str(observe_project.id),
                    "question": "Why?",
                    "name": "x",
                    "unit_id": "u",
                    "media": "m1",
                }
                if route.endswith("/stop/"):
                    # This route takes no body.
                    response = auth_client.post(path)
                elif method == "get":
                    response = auth_client.get(path, payload)
                else:
                    response = getattr(auth_client, method)(
                        path, payload, format="json"
                    )
                assert response.status_code == 404, (method, route, response.content)
                tried += 1
        assert tried >= 8
        assert InsightRun.objects.get(id=result["run_id"]).status in (
            "pending",
            "running",
        )
        assert InsightConfig.objects.filter(id=result["config_id"], deleted=False)

    def test_observe_lists_and_launches_never_take_a_runs_report(
        self, auth_client, observe_project, execution
    ):
        calls_of(execution, 2)
        made_ = made(launch(auth_client, execution))
        # Even in a project of its own, a run's saved report is not Observe's.
        InsightConfig.objects.filter(id=made_["config_id"]).update(
            project=observe_project
        )
        assert (
            made(auth_client.get(CONFIGS, {"project_id": str(observe_project.id)}))[
                "configs"
            ]
            == []
        )
        again = auth_client.post(
            RUNS,
            {"project_id": str(observe_project.id), "config_id": made_["config_id"]},
            format="json",
        )
        assert again.status_code == 404

    def test_observe_refuses_the_calls_unit(self, auth_client, observe_project):
        body = new_run_body(observe_project)
        body["config"]["unit"] = "calls"
        assert auth_client.post(RUNS, body, format="json").status_code == 400
        draft = auth_client.post(
            "/tracer/insights/draft/",
            {
                "project_id": str(observe_project.id),
                "unit": "calls",
                "lens": "failures",
            },
            format="json",
        )
        assert draft.status_code == 400
        estimate = auth_client.post(
            "/tracer/insights/estimate/",
            {"project_id": str(observe_project.id), "unit": "calls"},
            format="json",
        )
        assert estimate.status_code == 400


# --- the shared readers: the only way to a run's rows ------------------------

VIEWS = Path(__file__).resolve().parents[1] / "views"
# Where a view reaches the Insights tables, and why each is safe: a lookup
# pair, a read of a report already found through a pair, or a write.
READERS = {
    # The two workspace-scoped bases ``observe_config`` and ``observe_report``
    # read through; each of them adds ``test_execution__isnull=True``.
    ("insights.py", "InsightConfig", "_configs"),
    ("insights.py", "InsightRun", "_runs"),
    # Observe's project list and its launch by config id read this one, which
    # carries ``test_execution__isnull=True`` (checked below).
    ("insights.py", "InsightConfig", "observe_project_configs"),
    # The launch's taxonomy reset, of the config it found through that one.
    ("insights.py", "InsightConfig", "InsightRunCreateView.post"),
    # Reports of a config already found through the pair or observe_project_configs.
    ("insights.py", "InsightRun", "_config_list"),
    ("insights.py", "InsightRun", "InsightConfigDetailView.delete"),
    ("insights.py", "InsightRun", "InsightRunDetailView.get"),
    # Hub bridge lookup: workspace-scoped and excludes simulation runs (test_execution__isnull=True).
    ("insights_bridge.py", "InsightRun", "_readable_run"),
    # A run's views: writes, and the delete of a config found through the pair.
    ("run_insights.py", "InsightConfig", "RunInsightConfigsView.post"),
    ("run_insights.py", "InsightConfig", "RunInsightRunsView.post"),
    ("run_insights.py", "InsightRun", "RunInsightConfigDetailView.delete"),
}


def _table_sites(path):
    tree = ast.parse(path.read_text())
    found = set()

    def walk(node, stack):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                walk(child, [*stack, child.name])
                continue
            if (
                isinstance(child, ast.Attribute)
                and isinstance(child.value, ast.Name)
                and child.value.id in ("InsightConfig", "InsightRun")
                and child.attr in ("objects", "no_workspace_objects", "_base_manager")
            ):
                found.add((path.name, child.value.id, ".".join(stack)))
            walk(child, stack)

    walk(tree, [])
    return found


def test_no_view_reaches_the_insights_tables_except_through_the_lookups():
    sites = set()
    for path in sorted(VIEWS.glob("*.py")):
        sites |= _table_sites(path)
    assert sites == READERS


def _base_sites(path):
    """Every use of ``_configs`` or ``_runs`` in ``path``, and the function it
    is used in. A call, an alias, an import or ``module._runs`` all count."""
    found = set()

    def walk(node, stack):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                walk(child, [*stack, child.name])
                continue
            if isinstance(child, ast.Name):
                name = child.id
            elif isinstance(child, ast.Attribute):
                name = child.attr
            elif isinstance(child, ast.alias):
                name = child.name
            else:
                name = None
            if name in ("_configs", "_runs"):
                found.add((path.name, name, ".".join(stack)))
            walk(child, stack)

    walk(ast.parse(path.read_text()), [])
    return found


def test_only_the_observe_lookups_use_the_workspace_scoped_bases():
    """``_configs`` and ``_runs`` keep to the caller's workspace but not to
    Observe's rows, so a view that used one directly would reach a run's."""
    sites = set()
    for path in sorted(VIEWS.glob("*.py")):
        sites |= _base_sites(path)
    assert sites == {
        ("insights.py", "_configs", "observe_config"),
        ("insights.py", "_runs", "observe_report"),
    }


def test_observes_two_project_keyed_reads_leave_a_runs_rows_out():
    """Observe's report list and its launch by report id read one function,
    which leaves a run's rows out; the rule is written there and nowhere else
    in the two views."""
    source = (VIEWS / "insights.py").read_text()
    for owner in ("class InsightConfigListView", "class InsightRunCreateView"):
        body = source.split(owner, 1)[1].split("\nclass ", 1)[0]
        assert "observe_project_configs(project)" in body, owner
        assert "test_execution__isnull" not in body, owner
    for name in (
        "def observe_project_configs",
        "def observe_config",
        "def observe_report",
    ):
        body = source.split(name, 1)[1].split("\ndef ", 1)[0]
        assert "test_execution__isnull=True" in body, name
    assert source.count("test_execution__isnull") == 3


def _enterprise_imports(path):
    """The lines of ``path`` that import the enterprise package."""
    found = []
    for node in ast.walk(ast.parse(Path(path).read_text())):
        if isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        elif isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        else:
            continue
        if any(name.split(".")[0] == "ee" for name in names):
            found.append(node.lineno)
    return found


def test_the_runs_files_import_nothing_from_the_enterprise_package():
    """What a run's report needs from the enterprise package comes through
    tracer's boundary module."""
    from tracer.views import run_insights as views

    for module in (views, run_insights):
        assert _enterprise_imports(module.__file__) == [], module.__name__


def test_observes_views_import_the_enterprise_package_no_more_than_before():
    # Thirteen on the base this change started from.
    assert len(_enterprise_imports(VIEWS / "insights.py")) <= 13


@pytest.mark.django_db
def test_without_the_enterprise_engine_the_runs_paid_routes_say_not_available(
    auth_client, execution, monkeypatch
):
    """With the licence passing but the engine's code absent, the preview,
    the estimate and the launch answer as Observe does, not with an error."""
    from tracer import ee_boundary

    calls_of(execution, 2)
    # Only the two boundary functions answer "absent"; the pipeline imports.
    monkeypatch.setattr(ee_boundary, "insights_builtin_engine_version", lambda: None)
    monkeypatch.setattr(ee_boundary, "insights_spend_type", lambda: None)
    for tail, body in (
        ("preview/", {"config": SPEC}),
        ("estimate/", {}),
        ("runs/", {"config": SPEC}),
    ):
        response = auth_client.post(at(execution, tail), body, format="json")
        assert response.status_code == status.HTTP_403_FORBIDDEN, (
            tail,
            response.content,
        )
        assert response.json()["code"] == "feature_unavailable", tail
    assert not InsightConfig.objects.exists()
    assert not InsightRun.objects.exists()


@pytest.mark.django_db
def test_without_the_spend_tally_a_runs_preview_and_observes_say_not_available(
    auth_client, execution, monkeypatch
):
    from tracer import ee_boundary

    calls_of(execution, 2)
    monkeypatch.setattr(ee_boundary, "insights_spend_type", lambda: None)
    monkeypatch.setattr(observe, "_credits_refused", lambda *a, **k: None)
    response = auth_client.post(
        at(execution, "preview/"), {"config": SPEC}, format="json"
    )
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["code"] == "feature_unavailable"


def test_a_runs_reads_all_filter_on_the_runs_own_key():
    source = Path(run_insights.__file__).read_text()
    for name in ("def run_configs", "def run_reports"):
        body = source.split(name, 1)[1].split("\ndef ", 1)[0]
        assert "test_execution_id=scope.execution.id" in body
        assert "organization=scope.organization" in body


def test_each_route_that_can_refuse_with_409_documents_it():
    """A route that reads the run's calls or its project can answer 409 (the
    run has not finished, its project can't be had, its calls are past
    retention); the generated contract the screen is built on must say so."""
    from tracer.views import run_insights as views

    refusing = {
        views.RunInsightConfigsView.post,
        views.RunInsightPreviewView.post,
        views.RunInsightEstimateView.post,
        views.RunInsightRunsView.post,
    }
    for handler in refusing:
        declared = handler._swagger_auto_schema["responses"]
        assert 409 in declared, handler.__qualname__
    for view in (
        views.RunInsightConfigsView,
        views.RunInsightConfigDetailView,
        views.RunInsightRunDetailView,
        views.RunInsightUnitsView,
        views.RunInsightAskView,
    ):
        for method in ("get", "patch", "delete", "post"):
            handler = getattr(view, method, None)
            if handler is None or handler in refusing:
                continue
            declared = handler._swagger_auto_schema["responses"]
            assert 409 not in declared, handler.__qualname__


@pytest.mark.django_db
def test_a_report_takes_at_most_eight_attributes(auth_client, execution):
    attribute = {"type": "string", "description": "d"}
    nine = [{**attribute, "key": f"k{n}"} for n in range(9)]
    refused = auth_client.post(
        at(execution, "configs/"), {**SPEC, "attributes": nine}, format="json"
    )
    assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.content
    assert not InsightConfig.objects.exists()
    saved = made(
        auth_client.post(
            at(execution, "configs/"), {**SPEC, "attributes": nine[:8]}, format="json"
        )
    )
    assert len(saved["attributes"]) == 8


# --- the table's own check ----------------------------------------------------


@pytest.mark.django_db
class TestTableCheck:
    def _config(self, execution, **fields):
        from tracer.services.simulation_project import ensure_simulation_project

        project = ensure_simulation_project(execution.agent_definition)
        values = {
            "project": project,
            "organization": execution.run_test.organization,
            "workspace": execution.run_test.workspace,
            "name": "r",
            "lens": "failures",
            "question": "Why?",
            "sample_size": 5,
            **fields,
        }
        return InsightConfig.objects.create(**values)

    def test_a_config_of_calls_needs_a_run_and_no_other_does(self, execution):
        with pytest.raises(IntegrityError), transaction.atomic():
            self._config(execution, unit="calls")
        with pytest.raises(IntegrityError), transaction.atomic():
            self._config(execution, unit="sessions", test_execution=execution)
        assert self._config(execution, unit="calls", test_execution=execution)
        assert self._config(execution, unit="sessions")

    def test_a_report_of_calls_needs_a_run_and_no_other_does(self, execution):
        config = self._config(execution, unit="calls", test_execution=execution)
        shared = {
            "config": config,
            "project": config.project,
            "organization": config.organization,
            "workspace": config.workspace,
        }
        with pytest.raises(IntegrityError), transaction.atomic():
            InsightRun.objects.create(unit="calls", **shared)
        with pytest.raises(IntegrityError), transaction.atomic():
            InsightRun.objects.create(
                unit="sessions", test_execution=execution, **shared
            )
        assert InsightRun.objects.create(
            unit="calls", test_execution=execution, **shared
        )

    def test_a_report_is_of_its_configs_run(self, execution):
        from ee.agenthub.insights import pipeline

        config = self._config(execution, unit="calls", test_execution=execution)
        run = pipeline.create_run(
            config=config,
            scope={},
            population=[{"id": str(uuid.uuid4())}],
            sample_size=1,
            user=None,
            engine=observe.builtin_engine(),
            retention_cutoff=None,
        )
        assert run.test_execution_id == config.test_execution_id == execution.id
        sessions = self._config(execution, unit="sessions")
        observed = pipeline.create_run(
            config=sessions,
            scope={},
            population=[{"id": "s1"}],
            sample_size=1,
            user=None,
            engine=observe.builtin_engine(),
            retention_cutoff=None,
        )
        assert observed.test_execution_id is None

    def test_deleting_a_run_for_good_takes_its_reports_with_it(
        self, auth_client, execution
    ):
        calls_of(execution, 2)
        result = made(launch(auth_client, execution))
        TestExecution.objects.filter(id=execution.id).delete()
        assert not InsightRun.objects.filter(id=result["run_id"]).exists()
        assert not InsightConfig.objects.filter(id=result["config_id"]).exists()

    def test_a_run_deleted_the_soft_way_serves_nothing(self, auth_client, execution):
        calls_of(execution, 2)
        result = made(launch(auth_client, execution))
        execution.delete()
        assert (
            auth_client.get(at(execution, f"runs/{result['run_id']}/")).status_code
            == 404
        )
        assert InsightRun.objects.filter(id=result["run_id"]).exists()


# --- a call deleted after a report read it -------------------------------------


@pytest.mark.django_db
class TestDeletedCall:
    def _report(self, auth_client, execution):
        calls_of(execution, 3)
        result = made(launch(auth_client, execution))
        run = InsightRun.objects.get(id=result["run_id"])
        InsightRun.objects.filter(id=run.id).update(status="completed")
        InsightUnit.objects.filter(run=run).update(status="done")
        return result, run

    def test_a_report_that_read_a_deleted_call_is_not_served(
        self, auth_client, execution
    ):
        result, run = self._report(auth_client, execution)
        listed = made(auth_client.get(at(execution, "configs/")))
        assert listed["configs"][0]["latest_run"]["id"] == str(run.id)
        call_id = InsightUnit.objects.filter(run=run).first().unit_id
        CallExecution.objects.filter(id=call_id).update(deleted=True)
        for tail in (f"runs/{run.id}/", f"runs/{run.id}/units/"):
            assert auth_client.get(at(execution, tail)).status_code == 404
        assert (
            auth_client.post(
                at(execution, f"runs/{run.id}/ask/"),
                {"question": "Why?"},
                format="json",
            ).status_code
            == 404
        )
        listed = made(auth_client.get(at(execution, "configs/")))
        assert listed["configs"][0]["latest_run"] is None

    def test_a_deleted_call_a_report_never_read_changes_nothing(
        self, auth_client, execution
    ):
        result, run = self._report(auth_client, execution)
        InsightUnit.objects.filter(run=run).first().delete()
        other = make_execution(
            execution.run_test.organization,
            execution.run_test.workspace,
            execution.run_test.workspace.created_by,
            name="x",
        )
        chat_call(other, ("user", "hi"))
        CallExecution.objects.filter(test_execution=other).update(deleted=True)
        assert auth_client.get(at(execution, f"runs/{run.id}/")).status_code == 200
