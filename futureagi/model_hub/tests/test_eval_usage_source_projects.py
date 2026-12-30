"""TH-4804: Usage lists a trace-attached eval log by the source it ran on.

Owner rule (13 Nov 2026): "the eval should be attached to the source where the
eval was ran, not the eval config". The Usage page used to list a trace log
only while its trace's project held a *current* config of this eval, so a log
whose config later moved to another project, or was deleted, vanished from
Usage. A log that recorded its project is now listed by that project, never
from a project the caller cannot read. An older log recorded no project, so
nothing can name its source: it keeps the rule Usage had before (the trace
held by exactly one project running the eval), limited to readable projects.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from inspect import unwrap
from types import SimpleNamespace

import pytest

from accounts.models.workspace import Workspace
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.serializers.contracts import EvalUsageQuerySerializer
from model_hub.views import separate_evals
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project
from tracer.services import exact_aggregation_cache

pytest.importorskip("ee.usage.models.usage", reason="requires ee/")
pytestmark = [pytest.mark.django_db, pytest.mark.integration]

USAGE_QUERY = {"page": 0, "page_size": 25, "period": "30d", "refresh": True}


@pytest.fixture
def template(organization, workspace):
    return EvalTemplate.no_workspace_objects.create(
        name=f"usage-source-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "Pass/Fail", "eval_type_id": "AgentEvaluator"},
        eval_tags=["llm"],
        criteria="Check {{response}}",
        model="turing_large",
        visible_ui=True,
    )


def _project(organization, workspace, name, **fields):
    return Project.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
        **fields,
    )


def _config(project, template, name):
    return CustomEvalConfig.objects.create(
        name=name,
        project=project,
        eval_template=template,
        config={},
        mapping={"output": "output"},
        filters={},
    )


class _Ledger:
    """Builds usage rows the way PeerDB mirrors ``usage_apicalllog``."""

    def __init__(self, organization, workspace, template):
        self.organization = organization
        self.workspace = workspace
        self.template = template
        self.now = datetime.now(UTC).replace(microsecond=0)
        self.next_id = 0

    def row(
        self,
        *,
        trace_id=None,
        config_id=None,
        project_id=None,
        double_encoded=False,
        workspace=None,
    ):
        self.next_id += 1
        config = {
            "source": "tracer",
            "output": {"output": "Passed"},
        }
        if trace_id is not None:
            config.update(
                trace_id=str(trace_id),
                span_id=uuid.uuid4().hex[:16],
                custom_eval_config_id=str(config_id),
            )
        if project_id is not None:
            # Logs written since TH-4804 record the project the eval ran in.
            config["project_id"] = str(project_id)
        encoded = json.dumps(config)
        log_id = uuid.uuid4()
        return log_id, (
            self.next_id,
            log_id,
            self.organization.id,
            (workspace or self.workspace).id,
            str(self.template.id),
            "success",
            json.dumps(encoded) if double_encoded else encoded,
            0,
            self.now - timedelta(hours=self.next_id),
            0,
            1,
        )


def _usage(template, organization, workspace):
    """The payload the exact-aggregation worker publishes for a 30D read."""

    query = EvalUsageQuerySerializer(data=USAGE_QUERY)
    query.is_valid(raise_exception=True)
    request = SimpleNamespace(
        validated_query_data=query.validated_data,
        organization=organization,
        workspace=workspace,
        user=SimpleNamespace(organization=organization),
        _exact_aggregation_worker=True,
    )
    response = unwrap(separate_evals.EvalUsageStatsView.get)(
        separate_evals.EvalUsageStatsView(), request, template.id
    )
    assert response.status_code == 200, response.data
    return response.data["result"]


def _listed(result):
    return {row["row_id"] for row in result["table"]}


def _cache_only_usage(auth_client, template, monkeypatch):
    """GET the Usage page serving the exact-snapshot cache only; return the
    response payload and the cache identity the view asked for."""
    asked = []
    cache_only = exact_aggregation_cache.read_or_schedule_exact_snapshot

    def read(namespace, identity, **kwargs):
        asked.append(identity)
        return cache_only(namespace, identity, **{**kwargs, "schedule_on_miss": False})

    monkeypatch.setattr(separate_evals, "read_or_schedule_exact_snapshot", read)
    monkeypatch.setattr(
        separate_evals, "eval_usage_snapshot_is_stale", lambda **kwargs: False
    )
    response = auth_client.get(
        f"/model-hub/eval-templates/{template.id}/usage/",
        {"page": 0, "page_size": 25, "period": "30d"},
    )
    assert response.status_code == 200, response.content
    return response.json()["result"], asked[-1]


def _cached_payload(template, stamp=None):
    payload = {
        "template_id": str(template.id),
        "stats": {"runs_period": 7, "success_count": 7, "error_count": 0},
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
        # Payloads this code computes also name how their range ends.
        "range_end": separate_evals.EVAL_USAGE_RANGE_END,
    }
    if stamp is not None:
        payload["trace_logs_by"] = stamp
    return payload


def _older_log_scenarios(organization, user, workspace, template):
    """Older logs (no recorded project) in every shape the gate named.

    Returns the projects, the ledger rows and the trace rows, and the log ids
    GitHub dev (6cd28b4a1) lists for this seed: ``latest_live_trace_projects_sql``
    over the projects holding a config of the eval in this workspace, a trace
    held (live or tombstoned) by exactly one of them and live there. Every
    configured project here is readable, so "limited to readable projects"
    removes nothing and dev's rows are the expected rows exactly.
    """
    a = _project(organization, workspace, "A runs the eval")
    b = _project(organization, workspace, "B runs the eval")
    c = _project(organization, workspace, "C readable, no config")
    moved_from = _project(organization, workspace, "Config moved away")
    hidden_workspace = Workspace.no_workspace_objects.create(
        name=str(uuid.uuid4()),
        organization=organization,
        created_by=user,
        is_default=False,
        is_active=True,
    )
    hidden = _project(organization, hidden_workspace, "Inaccessible workspace")
    configs = {
        project.id: _config(project, template, project.name)
        for project in (a, b, moved_from, hidden)
    }
    ledger = _Ledger(organization, workspace, template)
    names = (
        "only_a",
        "in_a_and_b",
        "tombstoned_a_live_b",
        "tombstoned_a",
        "a_and_unconfigured_c",
        "only_unconfigured_c",
        "only_moved_from",
        "a_and_hidden",
        "no_trace_anywhere",
    )
    traces = {name: uuid.uuid4() for name in names}
    logs, rows = {}, []
    for name in names:
        log_id, row = ledger.row(trace_id=traces[name], config_id=configs[a.id].id)
        logs[name] = str(log_id)
        rows.append(row)
    t = traces
    trace_rows = [
        (t["only_a"], a.id, 0, 1),
        (t["in_a_and_b"], a.id, 0, 1),
        (t["in_a_and_b"], b.id, 0, 1),
        (t["tombstoned_a_live_b"], a.id, 0, 1),
        (t["tombstoned_a_live_b"], a.id, 1, 2),
        (t["tombstoned_a_live_b"], b.id, 0, 1),
        (t["tombstoned_a"], a.id, 0, 1),
        (t["tombstoned_a"], a.id, 1, 2),
        (t["a_and_unconfigured_c"], a.id, 0, 1),
        (t["a_and_unconfigured_c"], c.id, 0, 1),
        (t["only_unconfigured_c"], c.id, 0, 1),
        (t["only_moved_from"], moved_from.id, 0, 1),
        (t["a_and_hidden"], a.id, 0, 1),
    ]
    dev_rows = {
        logs[name] for name in ("only_a", "a_and_unconfigured_c", "a_and_hidden")
    }
    return SimpleNamespace(
        a=a,
        hidden=hidden,
        moved_config=configs[moved_from.id],
        b=b,
        logs=logs,
        rows=rows,
        trace_rows=trace_rows,
        traces=traces,
        dev_rows=dev_rows,
    )


def _usage_without_workspace(template, organization, caller):
    """The Usage page an HTTP caller with no current workspace receives."""

    query = EvalUsageQuerySerializer(data=USAGE_QUERY)
    query.is_valid(raise_exception=True)
    request = SimpleNamespace(
        validated_query_data=query.validated_data,
        organization=organization,
        workspace=None,
        user=caller,
    )
    response = unwrap(separate_evals.EvalUsageStatsView.get)(
        separate_evals.EvalUsageStatsView(), request, template.id
    )
    assert response.status_code == 200, response.data
    return response.data["result"]


def _record_snapshot_calls(monkeypatch):
    """Record every exact-snapshot lookup, schedule and publish of the view."""

    calls = []
    for name in (
        "read_exact_snapshot",
        "read_or_schedule_exact_snapshot",
        "publish_exact_snapshot",
    ):
        monkeypatch.setattr(
            separate_evals,
            name,
            lambda *args, _name=name, **kwargs: calls.append(_name),
        )
    return calls


def test_a_usage_refresh_without_a_workspace_is_refused(organization, template):
    """A Usage refresh reads one workspace; an identity without one is refused
    before any read."""
    from tracer.tasks.exact_aggregation import _load_exact_payload

    with pytest.raises(ValueError, match="needs a workspace"):
        _load_exact_payload(
            "eval-usage",
            {
                "organization_id": str(organization.id),
                "workspace_id": None,
                "template_id": str(template.id),
                "page": USAGE_QUERY["page"],
                "page_size": USAGE_QUERY["page_size"],
                "period": USAGE_QUERY["period"],
            },
        )


