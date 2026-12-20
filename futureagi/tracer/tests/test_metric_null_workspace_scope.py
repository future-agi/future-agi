"""Legacy projects without a workspace publish under the org's default workspace.

The save path authorizes such a project's metrics under the organization's
default workspace. The scheduled pass must scope its writer the same way, or
the writer refuses every pass as a scope mismatch and nothing ever publishes.
"""

from types import SimpleNamespace

import pytest
from django.utils import timezone

from accounts.models.workspace import Workspace
from tracer.models.derived_metric import MetricProjectRefresh, MetricStateConflict
from tracer.models.project import Project
from tracer.services.derived_metrics import admission
from tracer.tasks import derived_metric as tasks

pytestmark = pytest.mark.django_db(transaction=True)


def _legacy(project):
    Project.no_workspace_objects.filter(pk=project.pk).update(workspace=None)
    return Project.no_workspace_objects.get(pk=project.pk)


def test_a_project_with_a_workspace_keeps_it(project):
    assert project.workspace_id is not None
    assert admission.publication_workspace_id(project) == project.workspace_id


def test_a_legacy_project_resolves_the_default_workspace(project, workspace):
    assert workspace.is_default
    assert admission.publication_workspace_id(_legacy(project)) == workspace.id


@pytest.mark.parametrize(
    "change", [{"is_default": False}, {"is_active": False}, {"deleted": True}]
)
def test_a_legacy_project_without_an_active_default_fails_closed(
    project, workspace, change
):
    legacy = _legacy(project)
    Workspace.all_objects.filter(pk=workspace.pk).update(**change)
    with pytest.raises(MetricStateConflict, match="one active default workspace"):
        admission.publication_workspace_id(legacy)


def test_the_scheduled_pass_scopes_a_legacy_project_to_the_default_workspace(
    project, workspace, settings, monkeypatch
):
    import clickhouse_driver

    from tracer.services.derived_metrics import publication

    settings.METRICS_ENABLED = 1
    settings.METRICS_MAX_CONCURRENT_PROJECTS = 1
    settings.METRICS_RETENTION_DAYS_PROVIDER = "fixture.unlimited"
    legacy = _legacy(project)
    now = timezone.now()
    MetricProjectRefresh.objects.create(
        project=legacy, pending_backfill=True, refresh_requested_at=now
    )
    (reservation,) = admission.reserve_projects(clock=lambda: now)
    assert reservation.grant.project_id == legacy.pk

    class Stop(Exception):
        pass

    seen = []

    def writer(lease, store, **kwargs):
        # The writer is built from the pass's scope: record it, then stop
        # before any ClickHouse work (none is needed to prove the scope).
        seen.append((kwargs["org_id"], kwargs["workspace_id"]))
        raise Stop

    client = SimpleNamespace(
        execute=lambda *args, **kwargs: [], disconnect=lambda: None
    )
    monkeypatch.setattr(clickhouse_driver, "Client", lambda **kwargs: client)
    monkeypatch.setattr(admission, "ensure_installed", lambda execute: None)
    monkeypatch.setattr(admission, "import_string", lambda path: lambda org: 0)
    monkeypatch.setattr(
        publication, "ClickHousePublicationStore", lambda *args, **kwargs: object()
    )
    monkeypatch.setattr(admission, "_ScheduledRefreshWriter", writer)
    try:
        tasks.refresh_derived_metric_project._original_func(reservation.payload())
    except Stop:
        pass
    assert seen == [(legacy.organization_id, workspace.id)]
