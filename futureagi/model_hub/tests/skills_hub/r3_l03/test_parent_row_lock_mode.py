"""Workspace and org mutex locks never deadlock on each other's foreign key checks.

Foreign keys are checked at COMMIT with FOR KEY SHARE on the parent row. A
plain FOR UPDATE on that row blocks the check, so a transaction holding the
workspace row and inserting an org-owned row, and one holding the org row and
inserting a workspace-owned row, wait on each other at COMMIT. These tests run
both sides with real code on two real PostgreSQL connections.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import close_old_connections, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from model_hub.models.ai_model import AIModel
from model_hub.models.skills_hub import HubSkill
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.events import endpoints
from model_hub.services.skills_hub.v12 import credentials
from model_hub.services.skills_hub.v12.authoring import create_context
from tracer.models.project import Project
from tracer.models.sql_query import SQLExecution
from tracer.sql_workbench import service
from tracer.sql_workbench.access import Actor

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def project(organization, workspace, monkeypatch):
    monkeypatch.setenv("SQL_WORKBENCH_DERIVED_METRICS_ENABLED", "false")
    project = Project(
        id=uuid4(),
        name=f"lock-order-{uuid4()}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    Project.no_workspace_objects.bulk_create([project])
    return project


def _pause_after_insert(table, barrier):
    """Hold the transaction open right after its first INSERT into ``table``."""
    paused = []

    def wrapper(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if not paused and sql.startswith(f'INSERT INTO "{table}"'):
            paused.append(True)
            barrier.wait(timeout=15)
        return result

    return wrapper


def _outcome(call, table, barrier):
    close_old_connections()
    try:
        with connection.execute_wrapper(_pause_after_insert(table, barrier)):
            call()
        return "committed"
    except Exception as error:  # Report the failure, e.g. a deadlock, as data.
        return f"failed: {type(error).__name__}: {error}".splitlines()[0]
    finally:
        close_old_connections()


def test_context_create_and_sql_admission_commit_concurrently(
    principal, project, user, organization, workspace
):
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL row locks")
    actor = Actor(user.id, organization.id, workspace.id)
    barrier = Barrier(2)
    now = timezone.now()

    def make_context():
        create_context(
            principal=principal,
            name="lock-order-context",
            description="Support handling with a reviewed shared policy.",
            tags=[],
            files=None,
            idempotency_key=uuid4(),
        )

    def submit_sql():
        service.submit(
            actor,
            project_id=project.id,
            sql="SELECT count() FROM spans",
            start=now - timedelta(hours=1),
            end=now,
            reuse=False,
        )

    with (
        patch("tracer.sql_workbench.service.connection_config"),
        patch("tracer.sql_workbench.tasks.execute_sql.apply_async"),
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        # The context create holds the workspace row and inserts an org-owned
        # row; the admission holds the org row and inserts a workspace-owned
        # row. Both pause after that insert, then both commit.
        context_done = pool.submit(
            _outcome, make_context, HubSkill._meta.db_table, barrier
        )
        sql_done = pool.submit(
            _outcome, submit_sql, SQLExecution._meta.db_table, barrier
        )
        outcomes = [context_done.result(timeout=60), sql_done.result(timeout=60)]

    assert outcomes == ["committed", "committed"]
    assert HubSkill.no_workspace_objects.filter(
        workspace=workspace, name="lock-order-context"
    ).exists()
    assert SQLExecution.objects.filter(project=project).count() == 1


def _parent_locks(captured, table):
    return [
        query["sql"]
        for query in captured
        if f'FROM "{table}"' in query["sql"] and " FOR " in query["sql"]
    ]


def _in_transaction(call):
    with transaction.atomic():
        call()


def test_every_skills_workspace_mutex_takes_no_key_update(
    principal, workspace, settings
):
    settings.SKILLS_CONTEXT_CONSUMPTION_ENABLED = True
    table = workspace._meta.db_table
    calls = [
        lambda: create_context(
            principal=principal,
            name="no-key-context",
            description="Support handling with a reviewed shared policy.",
            tags=[],
            files=None,
            idempotency_key=uuid4(),
        ),
        lambda: credentials.issue_credential(
            principal=principal,
            request={
                "purpose": "consume",
                "grants": [],
                "binding_ids": [],
                "expires_at": timezone.now() + timedelta(hours=1),
            },
            idempotency_key=uuid4(),
        ),
        lambda: _in_transaction(lambda: endpoints._lock_workspace(principal)),
    ]
    for call in calls:
        with CaptureQueriesContext(connection) as captured:
            try:
                call()
            except SkillsHubError:
                pass  # Only the lock taken before validation matters here.
        locks = _parent_locks(captured, table)
        assert locks, "the workspace mutex was not taken"
        assert all("FOR NO KEY UPDATE" in sql for sql in locks), locks


def test_sql_admission_mutex_takes_no_key_update(
    project, user, organization, workspace
):
    actor = Actor(user.id, organization.id, workspace.id)
    now = timezone.now()
    with (
        patch("tracer.sql_workbench.service.connection_config"),
        patch("tracer.sql_workbench.tasks.execute_sql.apply_async"),
        CaptureQueriesContext(connection) as captured,
    ):
        service.submit(
            actor,
            project_id=project.id,
            sql="SELECT count() FROM spans",
            start=now - timedelta(hours=1),
            end=now,
            reuse=False,
        )
    locks = _parent_locks(captured, organization._meta.db_table)
    assert locks and all("FOR NO KEY UPDATE" in sql for sql in locks), locks
