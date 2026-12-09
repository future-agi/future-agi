"""Public eval task routes: list, read, create, pause and resume with an API key."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from accounts.tests.personal_keys import session_client_for
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import (
    EvalTask,
    EvalTaskCost,
    EvalTaskStatus,
    RunType,
)
from tracer.models.project import Project
from tracer.services.eval_tasks.gates import recorded_spend, week_start
from tracer.tests.eval_task_factories import make_config, make_template
from tracer.tests.test_public_api_viewer_write import (
    _demote,
    _mint,
    member,  # noqa: F401
    viewer,  # noqa: F401
)

BASE = "/tracer/public/v1/projects"
PROMPT_TEXT = "DISTINCTIVE-EVAL-PROMPT-7f3a9c"
MODEL_TEXT = "DISTINCTIVE-PROVIDER-MODEL-51be02"
# A stored policy as ``validate_policy`` leaves it. Stratum predicates carry
# literal attribute values; only the policy's shape may be shown.
POLICY = {
    "version": 1,
    "sampling_unit": "trace",
    "missing_id": "exclude",
    "mode": "live",
    "window": {"start": "2026-11-01T00:00:00+00:00", "end": None},
    "strata": [
        {
            "name": "vip",
            "filters": [
                {
                    "source": "span",
                    "key": "customer.tier",
                    "op": "in",
                    "values": [PROMPT_TEXT],
                }
            ],
            "rate": 50,
        },
        {
            "name": "slow",
            "filters": [
                {"source": "span", "key": "latency_ms", "op": "gt", "values": [900]}
            ],
            "rate": 100,
        },
    ],
    "group_by": [{"source": "span", "key": "region"}],
    "default": {"rate": 10, "filters": []},
}
FIELDS = {
    "id",
    "name",
    "status",
    "run_type",
    "sampling",
    "weekly_spend_limit_usd",
    "spend_this_week_usd",
    "spend_limit_reached",
    "has_run_condition",
    "created_at",
    "updated_at",
}

pytestmark = pytest.mark.django_db


def _project(organization, workspace, label="Eval Tasks"):
    return Project.no_workspace_objects.create(
        name=f"{label} {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _task(project, **fields):
    values = {
        "name": f"task {uuid.uuid4().hex[:6]}",
        "filters": {},
        "sampling_rate": 25.0,
        "run_type": RunType.CONTINUOUS,
        "status": EvalTaskStatus.RUNNING,
        "evals_details": [{"prompt": PROMPT_TEXT, "model": MODEL_TEXT}],
        "webhook_url": f"https://example.com/{MODEL_TEXT}",
    }
    values.update(fields)
    return EvalTask.objects.create(project=project, **values)


def _spend_row(task, cost, at=None):
    return EvalTaskCost.objects.create(
        task_id=task.id,
        entry_id=uuid.uuid4(),
        billable_run_id=uuid.uuid4(),
        cost=cost,
        incurred_at=at or datetime.now(UTC),
    )


def _workspace(organization, creator, label, *, is_default=False):
    return Workspace.no_workspace_objects.create(
        name=f"{label} {uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=is_default,
        is_active=True,
        created_by=creator,
    )


def _other_org_project():
    """A project of a second organization, with its own owner and workspace."""
    other_org = Organization.objects.create(name=f"Other Org {uuid.uuid4().hex[:8]}")
    other_user = User.objects.create_user(
        email=f"et-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Other User",
        organization=other_org,
    )
    workspace = _workspace(other_org, other_user, "Foreign", is_default=True)
    return _project(other_org, workspace, "Foreign")


def _spend(row):
    value = row["spend_this_week_usd"]
    return None if value is None else Decimal(value)


def _url(project, task=None, action=""):
    tail = f"{task.id}/{action}" if task is not None else ""
    return f"{BASE}/{project.id}/eval-tasks/{tail}"


@pytest.fixture
def project(organization, workspace):
    return _project(organization, workspace)


@pytest.fixture
def read_client(user, organization, workspace):
    return _mint(user, organization, workspace, scope="observe:read").client


@pytest.fixture
def full_client(user, organization, workspace):
    return _mint(user, organization, workspace).client


@pytest.fixture
def signals(monkeypatch):
    sent = {"pause": [], "start": []}
    monkeypatch.setattr(
        "tfc.temporal.eval_tasks.client.signal_pause_eval_task_workflow",
        lambda task_id: sent["pause"].append(str(task_id)),
        raising=False,
    )
    monkeypatch.setattr(
        "tfc.temporal.eval_tasks.client.start_eval_task_workflow_sync",
        lambda task, **kwargs: sent["start"].append((str(task.id), kwargs)),
        raising=False,
    )
    return sent


class TestRead:
    def test_read_key_lists_with_exact_fields(self, read_client, project):
        task = _task(project, weekly_spend_limit_usd=Decimal("5"))

        response = read_client.get(_url(project))

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert set(body) == {"data", "next_cursor", "has_more"}
        assert body["has_more"] is False and body["next_cursor"] is None
        (row,) = body["data"]
        assert set(row) == FIELDS
        assert row["id"] == str(task.id)
        assert row["status"] == "running" and row["run_type"] == "continuous"
        assert row["sampling"] == {"sampling_rate": 25.0, "sampling_policy": None}
        assert Decimal(row["weekly_spend_limit_usd"]) == Decimal("5")
        assert row["spend_limit_reached"] is False
        assert row["has_run_condition"] is False

    def test_read_key_reads_one(self, read_client, project):
        task = _task(project, run_condition={"op": "all"})

        response = read_client.get(_url(project, task))

        assert response.status_code == status.HTTP_200_OK, response.content
        row = response.json()
        assert set(row) == FIELDS
        assert row["id"] == str(task.id)
        assert row["has_run_condition"] is True
        assert row["weekly_spend_limit_usd"] is None

    def test_spend_equals_the_gates_recorded_spend(self, read_client, project):
        task = _task(project, weekly_spend_limit_usd=Decimal("1.5"))
        now = datetime.now(UTC)
        for cost in ("0.75", "0.80"):
            EvalTaskCost.objects.create(
                task_id=task.id,
                entry_id=uuid.uuid4(),
                billable_run_id=uuid.uuid4(),
                cost=Decimal(cost),
                incurred_at=now,
            )
        EvalTaskCost.objects.create(
            task_id=task.id,
            entry_id=uuid.uuid4(),
            billable_run_id=uuid.uuid4(),
            cost=Decimal("9"),
            incurred_at=week_start(now) - timedelta(days=1),
        )
        expected = recorded_spend(task.id, week_start(now))
        assert expected == Decimal("1.55")

        row = read_client.get(_url(project, task)).json()

        assert Decimal(row["spend_this_week_usd"]) == expected
        assert row["spend_limit_reached"] is True

    def test_an_unknown_spend_row_makes_spend_null(self, read_client, project):
        task = _task(project, weekly_spend_limit_usd=Decimal("1"))
        EvalTaskCost.objects.create(
            task_id=task.id,
            entry_id=uuid.uuid4(),
            billable_run_id=uuid.uuid4(),
            cost=None,
        )

        row = read_client.get(_url(project, task)).json()

        assert row["spend_this_week_usd"] is None
        assert row["spend_limit_reached"] is True

    def test_pages_by_cursor_without_gaps(self, read_client, project):
        tasks = [_task(project) for _ in range(3)]

        first = read_client.get(_url(project) + "?limit=2").json()
        assert len(first["data"]) == 2 and first["has_more"] is True
        second = read_client.get(
            _url(project) + "?limit=2&cursor=" + first["next_cursor"]
        ).json()

        ids = [row["id"] for row in first["data"] + second["data"]]
        assert sorted(ids) == sorted(str(task.id) for task in tasks)
        assert second["has_more"] is False and second["next_cursor"] is None

    def test_cursor_of_another_project_is_refused(
        self, read_client, organization, workspace, project
    ):
        for _ in range(2):
            _task(project)
        other = _project(organization, workspace, "Other")
        cursor = read_client.get(_url(project) + "?limit=1").json()["next_cursor"]

        response = read_client.get(_url(other) + "?limit=1&cursor=" + cursor)

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_no_prompt_or_model_text_in_any_response(
        self, read_client, full_client, organization, workspace, project, signals
    ):
        task = _task(
            project,
            filters={"span_attributes": {"customer.tier": PROMPT_TEXT}},
            sampling_policy=POLICY,
        )
        config = CustomEvalConfig.objects.create(
            name=f"{PROMPT_TEXT} config",
            project=project,
            eval_template=make_template(organization=organization, workspace=workspace),
            config={"prompt": PROMPT_TEXT, "model": MODEL_TEXT},
            mapping={"input": PROMPT_TEXT},
            filters={"value": PROMPT_TEXT},
            model=MODEL_TEXT,
        )
        task.evals.add(config)
        responses = [
            read_client.get(_url(project)),
            read_client.get(_url(project, task)),
            full_client.post(_url(project, task, "pause/"), {}, format="json"),
            full_client.post(_url(project, task, "resume/"), {}, format="json"),
        ]
        bodies = [response.content for response in responses]

        assert all(response.status_code == 200 for response in responses)
        for body in bodies:
            assert PROMPT_TEXT.encode() not in body
            assert MODEL_TEXT.encode() not in body

    def test_sampling_policy_is_a_summary_without_values(self, read_client, project):
        task = _task(project, sampling_policy=POLICY)
        legacy = _task(project, sampling_policy={"mode": "odd", "strata": "x"})

        row = read_client.get(_url(project, task)).json()
        old = read_client.get(_url(project, legacy)).json()

        assert row["sampling"] == {
            "sampling_rate": 25.0,
            "sampling_policy": {
                "mode": "live",
                "sampling_unit": "trace",
                "default_rate": 10.0,
                "group_by": [{"source": "span", "key": "region"}],
                "strata_count": 2,
            },
        }
        assert old["sampling"]["sampling_policy"] == {
            "mode": None,
            "sampling_unit": None,
            "default_rate": None,
            "group_by": [],
            "strata_count": 0,
        }

    def test_spend_is_plain_fixed_point_text(self, read_client, project):
        zero = _task(project, weekly_spend_limit_usd=Decimal("0.5"))
        _spend_row(zero, Decimal("0"))
        tiny = _task(project)
        _spend_row(tiny, Decimal("0.0000001"))

        rows = {row["id"]: row for row in read_client.get(_url(project)).json()["data"]}

        assert rows[str(zero.id)]["spend_this_week_usd"] == "0"
        assert rows[str(zero.id)]["weekly_spend_limit_usd"] == "0.5"
        assert rows[str(zero.id)]["spend_limit_reached"] is False
        assert rows[str(tiny.id)]["spend_this_week_usd"] == "0.0000001"

    def test_a_page_reads_spend_in_a_bounded_number_of_queries(
        self, read_client, project, django_assert_max_num_queries
    ):
        now = datetime.now(UTC)
        tasks = [_task(project, weekly_spend_limit_usd=Decimal("1")) for _ in range(50)]
        for index, task in enumerate(tasks):
            if index % 5 == 0:
                continue  # no charge this week: 0
            if index % 5 == 1:
                _spend_row(task, Decimal("0"), now)
            elif index % 5 == 2:
                _spend_row(task, Decimal("0.4"), now)
                _spend_row(task, Decimal("0.7"), now)
            elif index % 5 == 3:
                _spend_row(task, Decimal("0.2"), now)
                _spend_row(task, None, now)
            # Last week's charge never counts.
            _spend_row(task, Decimal("5"), week_start(now) - timedelta(days=1))
        read_client.get(_url(project) + "?limit=1")  # warm any per-key caches

        with CaptureQueriesContext(connection) as one_task:
            assert read_client.get(_url(project) + "?limit=1").status_code == 200
        with django_assert_max_num_queries(len(one_task.captured_queries)):
            response = read_client.get(_url(project) + "?limit=50")

        assert response.status_code == status.HTTP_200_OK, response.content
        rows = response.json()["data"]
        assert len(rows) == 50
        start = week_start(now)
        for row in rows:
            expected = recorded_spend(uuid.UUID(row["id"]), start)
            assert _spend(row) == expected, row
            assert row["spend_limit_reached"] is (
                expected is None or expected >= Decimal("1")
            ), row

    def test_another_projects_task_is_not_found(
        self, read_client, organization, workspace, project
    ):
        other = _project(organization, workspace, "Other")
        theirs = _task(other)
        missing = read_client.get(_url(project) + f"{uuid.uuid4()}/")

        response = read_client.get(_url(project, theirs))

        assert read_client.get(_url(other, theirs)).status_code == 200
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert missing.status_code == status.HTTP_404_NOT_FOUND
        assert response.json() == missing.json()
        assert read_client.get(_url(project)).json()["data"] == []


class TestPauseAndResume:
    def test_full_key_pauses_a_running_task_and_stops_the_workflow(
        self, full_client, project, signals
    ):
        task = _task(project)

        response = full_client.post(_url(project, task, "pause/"), {}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["task"]["status"] == "paused"
        task.refresh_from_db()
        assert task.status == EvalTaskStatus.PAUSED
        assert signals["pause"] == [str(task.id)]

    def test_resume_restores_the_apps_state(self, full_client, project, signals):
        task = _task(project, status=EvalTaskStatus.PAUSED)

        response = full_client.post(_url(project, task, "resume/"), {}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["task"]["status"] == "pending"
        task.refresh_from_db()
        assert task.status == EvalTaskStatus.PENDING
        assert signals["start"] == [(str(task.id), {"replace_existing": True})]

    def test_a_failed_task_resumes(self, full_client, project, signals):
        task = _task(project, status=EvalTaskStatus.FAILED)

        response = full_client.post(_url(project, task, "resume/"), {}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.content
        task.refresh_from_db()
        assert task.status == EvalTaskStatus.PENDING

    def test_refused_transitions_answer_the_apps_400_message(
        self, full_client, project, signals
    ):
        done = _task(project, status=EvalTaskStatus.COMPLETED)
        paused = _task(project, status=EvalTaskStatus.PAUSED)

        resume = full_client.post(_url(project, done, "resume/"), {}, format="json")
        pause = full_client.post(_url(project, paused, "pause/"), {}, format="json")

        assert resume.status_code == status.HTTP_400_BAD_REQUEST
        assert "Cannot unpause eval task with status 'completed'. " in str(
            resume.json()
        )
        assert pause.status_code == status.HTTP_400_BAD_REQUEST
        assert "Cannot pause eval task with status 'paused'. " in str(pause.json())
        done.refresh_from_db()
        paused.refresh_from_db()
        assert done.status == EvalTaskStatus.COMPLETED
        assert paused.status == EvalTaskStatus.PAUSED
        assert signals == {"pause": [], "start": []}

    def test_member_key_can_pause_like_a_member_in_the_app(
        self,
        member,  # noqa: F811
        organization,
        workspace,
        project,
        signals,
    ):
        client = _mint(member, organization, workspace).client
        task = _task(project)

        response = client.post(_url(project, task, "pause/"), {}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.content

    def test_read_scope_key_is_refused(self, read_client, project, signals):
        task = _task(project)
        paused = _task(project, status=EvalTaskStatus.PAUSED)

        pause = read_client.post(_url(project, task, "pause/"), {}, format="json")
        resume = read_client.post(_url(project, paused, "resume/"), {}, format="json")

        assert pause.status_code == status.HTTP_403_FORBIDDEN
        assert resume.status_code == status.HTTP_403_FORBIDDEN
        task.refresh_from_db()
        paused.refresh_from_db()
        assert task.status == EvalTaskStatus.RUNNING
        assert paused.status == EvalTaskStatus.PAUSED

    def test_viewer_key_is_refused(
        self,
        viewer,  # noqa: F811
        organization,
        workspace,
        project,
        signals,
    ):
        client = _mint(viewer, organization, workspace).client
        task = _task(project)
        paused = _task(project, status=EvalTaskStatus.PAUSED)

        pause = client.post(_url(project, task, "pause/"), {}, format="json")
        resume = client.post(_url(project, paused, "resume/"), {}, format="json")

        assert pause.status_code == status.HTTP_403_FORBIDDEN
        assert resume.status_code == status.HTTP_403_FORBIDDEN
        task.refresh_from_db()
        paused.refresh_from_db()
        assert task.status == EvalTaskStatus.RUNNING
        assert paused.status == EvalTaskStatus.PAUSED
        assert signals == {"pause": [], "start": []}

    def test_another_projects_task_is_not_found_and_unchanged(
        self, full_client, organization, workspace, project, signals
    ):
        other = _project(organization, workspace, "Other")
        theirs = _task(other)
        paused = _task(other, status=EvalTaskStatus.PAUSED)

        pause = full_client.post(_url(project, theirs, "pause/"), {}, format="json")
        resume = full_client.post(_url(project, paused, "resume/"), {}, format="json")

        assert pause.status_code == status.HTTP_404_NOT_FOUND
        assert resume.status_code == status.HTTP_404_NOT_FOUND
        theirs.refresh_from_db()
        paused.refresh_from_db()
        assert theirs.status == EvalTaskStatus.RUNNING
        assert paused.status == EvalTaskStatus.PAUSED
        assert signals == {"pause": [], "start": []}
        # The same task is reachable through its own project.
        own = full_client.post(_url(other, theirs, "pause/"), {}, format="json")
        assert own.status_code == status.HTTP_200_OK, own.content

    def test_a_body_is_refused(self, full_client, project, signals):
        task = _task(project)

        response = full_client.post(
            _url(project, task, "pause/"), {"status": "running"}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        task.refresh_from_db()
        assert task.status == EvalTaskStatus.RUNNING


class TestTenantScope:
    def _refused(self, read_client, full_client, home, foreign, signals):
        running = _task(foreign)
        paused = _task(foreign, status=EvalTaskStatus.PAUSED)
        responses = [
            read_client.get(_url(foreign)),
            read_client.get(_url(foreign, running)),
            read_client.get(_url(home, running)),
            full_client.post(_url(foreign, running, "pause/"), {}, format="json"),
            full_client.post(_url(home, running, "pause/"), {}, format="json"),
            full_client.post(_url(foreign, paused, "resume/"), {}, format="json"),
            full_client.post(_url(home, paused, "resume/"), {}, format="json"),
        ]

        for response in responses:
            assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
        assert read_client.get(_url(home)).json()["data"] == []
        running.refresh_from_db()
        paused.refresh_from_db()
        assert running.status == EvalTaskStatus.RUNNING
        assert paused.status == EvalTaskStatus.PAUSED
        assert signals == {"pause": [], "start": []}

    def test_a_task_in_another_workspace_of_the_org_is_not_found(
        self, read_client, full_client, organization, user, project, signals
    ):
        hidden = _project(organization, _workspace(organization, user, "Hidden"))

        self._refused(read_client, full_client, project, hidden, signals)

    def test_a_task_of_another_organization_is_not_found(
        self, read_client, full_client, project, signals
    ):
        self._refused(read_client, full_client, project, _other_org_project(), signals)


# ---------------------------------------------------------------------------
# create
# ---------------------------------------------------------------------------

APP_CREATE_URL = "/tracer/eval-task/"


def _config(project, label="Online check"):
    template = make_template(
        organization=project.organization, workspace=project.workspace
    )
    return make_config(
        project=project, template=template, name=f"{label} {uuid.uuid4().hex[:6]}"
    )


def _create_body(config, **fields):
    body = {
        "name": f"online check {uuid.uuid4().hex[:6]}",
        "eval_config_ids": [str(config.id)],
        "filters": {"trace_id": [str(uuid.uuid4())]},
        "sampling_rate": 40.0,
        "run_type": "continuous",
    }
    body.update(fields)
    return body


def _rows(project):
    return EvalTask.objects.filter(project=project).count()


@pytest.fixture
def starts(monkeypatch):
    """Workflow starts the create path asks for, by task id."""
    started = []
    monkeypatch.setattr(
        "tracer.views.eval_task.start_eval_task_workflow_sync",
        lambda task, **kwargs: started.append(str(task.id)),
        raising=False,
    )
    return started


class TestCreate:
    def _created(self, client, project, config=None, **fields):
        """``client`` creates a task on ``project``: the route serves it."""
        config = config or _config(project)
        response = client.post(
            _url(project), _create_body(config, **fields), format="json"
        )
        assert response.status_code == status.HTTP_201_CREATED, response.content
        return response

    def test_full_key_creates_a_task_like_the_app(
        self, full_client, read_client, project, starts
    ):
        config = _config(project)
        body = _create_body(config, weekly_spend_limit_usd="12.5")

        response = full_client.post(_url(project), body, format="json")

        assert response.status_code == status.HTTP_201_CREATED, response.content
        shown = response.json()
        task = EvalTask.objects.get(id=shown["id"])
        assert task.project_id == project.id
        assert task.name == body["name"]
        assert task.status == EvalTaskStatus.PENDING
        assert task.run_type == RunType.CONTINUOUS
        assert task.sampling_rate == 40.0
        assert task.weekly_spend_limit_usd == Decimal("12.5")
        assert task.filters["trace_id"] == body["filters"]["trace_id"]
        assert task.filters["project_id"] == str(project.id)
        assert [str(item.id) for item in task.evals.all()] == [str(config.id)]
        assert starts == [str(task.id)]
        # The same shape as the detail route's, for the same task.
        detail = read_client.get(_url(project, task))
        assert detail.status_code == status.HTTP_200_OK, detail.content
        assert set(shown) == FIELDS
        assert shown == detail.json()

    def test_a_task_that_does_not_start_is_left_failed_and_resumable(
        self, full_client, project, starts, signals, monkeypatch
    ):
        config = _config(project)
        self._created(full_client, project, config)

        def refuse(task, **kwargs):
            raise RuntimeError("workflow service unavailable")

        monkeypatch.setattr(
            "tracer.views.eval_task.start_eval_task_workflow_sync",
            refuse,
            raising=False,
        )
        before = _rows(project)

        response = full_client.post(_url(project), _create_body(config), format="json")

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, (
            response.content
        )
        assert response.json()["code"] == "eval_task_not_started"
        assert _rows(project) == before + 1
        task = EvalTask.objects.filter(project=project).order_by("-created_at")[0]
        assert task.status == EvalTaskStatus.FAILED
        assert str(task.id) in response.content.decode()

        resumed = full_client.post(_url(project, task, "resume/"), {}, format="json")

        assert resumed.status_code == status.HTTP_200_OK, resumed.content
        assert [started for started, _ in signals["start"]] == [str(task.id)]

    def test_member_key_creates_like_a_member_in_the_app(
        self,
        member,  # noqa: F811
        organization,
        workspace,
        project,
        starts,
    ):
        client = _mint(member, organization, workspace).client

        self._created(client, project)

        assert _rows(project) == 1

    def test_an_unknown_field_is_refused_and_nothing_written(
        self, full_client, project, starts
    ):
        self._created(full_client, project)
        body = _create_body(_config(project), spans_limit=10)

        response = full_client.post(_url(project), body, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert _rows(project) == 1
        assert len(starts) == 1

    def test_app_validation_answers_the_apps_message(
        self, full_client, user, organization, workspace, project, starts
    ):
        self._created(full_client, project)
        config = _config(project)
        session = session_client_for(user, organization, workspace)

        public = full_client.post(
            _url(project), _create_body(config, sampling_rate=0.5), format="json"
        )
        app = session.post(
            APP_CREATE_URL,
            {
                "project": str(project.id),
                "name": "online check",
                "run_type": "continuous",
                "sampling_rate": 0.5,
                "evals": [str(config.id)],
            },
            format="json",
        )

        assert public.status_code == status.HTTP_400_BAD_REQUEST, public.content
        assert app.status_code == status.HTTP_400_BAD_REQUEST, app.content
        assert public.json()["message"] == app.json()["message"]
        assert _rows(project) == 1

    def test_filters_that_are_not_an_object_are_refused(
        self, full_client, project, starts
    ):
        self._created(full_client, project)
        body = _create_body(_config(project), filters=["trace_id"])

        response = full_client.post(_url(project), body, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "Eval task filters must be an object." in str(response.json())
        assert _rows(project) == 1
        assert len(starts) == 1

    def test_an_eval_config_of_another_project_is_refused_as_the_app_does(
        self, full_client, user, organization, workspace, project, starts
    ):
        self._created(full_client, project)
        other = _project(organization, workspace, "Other")
        theirs = _config(other)
        session = session_client_for(user, organization, workspace)

        public = full_client.post(_url(project), _create_body(theirs), format="json")
        app = session.post(
            APP_CREATE_URL,
            {
                "project": str(project.id),
                "name": "online check",
                "run_type": "continuous",
                "sampling_rate": 40.0,
                "evals": [str(theirs.id)],
            },
            format="json",
        )

        assert public.status_code == status.HTTP_400_BAD_REQUEST, public.content
        assert app.status_code == status.HTTP_400_BAD_REQUEST, app.content
        message = public.json()["message"]
        assert message == app.json()["message"]
        assert message == f"Eval configs not found for project: {theirs.id}"
        assert _rows(project) == 1
        assert _rows(other) == 0
        assert len(starts) == 1

    def test_a_project_in_another_workspace_is_not_found(
        self, full_client, organization, user, project, starts
    ):
        self._created(full_client, project)
        hidden = _project(organization, _workspace(organization, user, "Hidden"))
        config = _config(hidden)

        valid = full_client.post(_url(hidden), _create_body(config), format="json")
        invalid = full_client.post(_url(hidden), {"bogus": 1}, format="json")

        assert valid.status_code == status.HTTP_404_NOT_FOUND, valid.content
        assert invalid.status_code == status.HTTP_404_NOT_FOUND, invalid.content
        assert valid.json() == invalid.json()
        assert valid.json()["code"] == "not_found"
        assert _rows(hidden) == 0
        assert len(starts) == 1

    def test_a_project_of_another_organization_is_not_found(
        self, full_client, project, starts
    ):
        self._created(full_client, project)
        foreign = _other_org_project()
        config = _config(foreign)

        valid = full_client.post(_url(foreign), _create_body(config), format="json")
        invalid = full_client.post(_url(foreign), {"bogus": 1}, format="json")

        assert valid.status_code == status.HTTP_404_NOT_FOUND, valid.content
        assert invalid.status_code == status.HTTP_404_NOT_FOUND, invalid.content
        assert valid.json() == invalid.json()
        assert valid.json()["code"] == "not_found"
        assert _rows(foreign) == 0
        assert len(starts) == 1

    def test_read_scope_key_is_refused(self, full_client, read_client, project, starts):
        # The same person's full key creates here; the read key reads here.
        self._created(full_client, project)
        assert read_client.get(_url(project)).status_code == status.HTTP_200_OK

        response = read_client.post(
            _url(project), _create_body(_config(project)), format="json"
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert _rows(project) == 1
        assert len(starts) == 1

    def test_viewer_key_is_refused(
        self,
        member,  # noqa: F811
        viewer,  # noqa: F811
        organization,
        workspace,
        project,
        starts,
    ):
        # A Member of the same workspace creates here; the Viewer's key reads.
        self._created(_mint(member, organization, workspace).client, project)
        client = _mint(viewer, organization, workspace).client
        assert client.get(_url(project)).status_code == status.HTTP_200_OK

        response = client.post(
            _url(project), _create_body(_config(project)), format="json"
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert _rows(project) == 1
        assert len(starts) == 1

    def test_demoted_key_is_refused(
        self,
        member,  # noqa: F811
        user,
        organization,
        workspace,
        project,
        starts,
    ):
        client = _mint(member, organization, workspace).client
        self._created(client, project)

        _demote(user, organization, member, Level.VIEWER)

        response = client.post(
            _url(project), _create_body(_config(project)), format="json"
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert _rows(project) == 1
        assert len(starts) == 1
        assert client.get(_url(project)).status_code == status.HTTP_200_OK

    def test_create_has_its_own_write_throttle_and_reads_keep_theirs(self):
        from tracer.views import public_eval_tasks, public_query

        view = public_eval_tasks.PublicEvalTaskListView()
        view.request = SimpleNamespace(method="POST")
        (throttle,) = view.get_throttles()
        assert type(throttle) is public_eval_tasks.PublicEvalTaskCreateThrottle
        assert throttle.scope_name not in (
            public_query.THROTTLE_SCOPE,
            public_query.DELETE_THROTTLE_SCOPE,
            public_query.EXPORT_THROTTLE_SCOPE,
        )
        assert throttle.org_rate == (
            "TRACER_PUBLIC_EVAL_TASK_CREATE_ORG_THROTTLE_RATE",
            "30/min",
        )
        assert throttle.key_rate == (
            "TRACER_PUBLIC_EVAL_TASK_CREATE_KEY_THROTTLE_RATE",
            "10/min",
        )
        permissions = {type(item) for item in view.get_permissions()}
        assert public_query.PublicApiWriteScope in permissions

        view.request = SimpleNamespace(method="GET")
        (read_throttle,) = view.get_throttles()
        assert type(read_throttle) is public_query.PublicQueryThrottle
        assert public_query.PublicApiWriteScope not in {
            type(item) for item in view.get_permissions()
        }
