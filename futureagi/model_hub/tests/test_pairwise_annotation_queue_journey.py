"""A pairwise annotation queue, from its creation to its results.

Its items are pairs of sources, and its annotators vote A, B or tie on each. The
votes are not label scores, so everything that reads what annotators handed in
(the workspace, review, agreement, analytics, exports) has to read them too.
"""

from __future__ import annotations

import csv
import io
import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import connection
from django.db.models import F
from django.test.utils import CaptureQueriesContext

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AnnotationQueueLabel,
    AutomationRule,
    PairwiseAnnotation,
    QueueItem,
    QueueItemAssignment,
)
from model_hub.models.choices import DataTypeChoices
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.score import Score
from model_hub.tests.annotation_queue_auth import (
    create_workspace_viewer,
    jwt_workspace_client,
)
from model_hub.tests.test_annotation_automation_and_pairwise_queues import (
    _api_call,
    _setup_tenant,
)
from model_hub.tests.test_annotation_queue_recording_gate import _PageReaderCM
from model_hub.tests.test_ch25_annotation_collector_source_resolution import (
    _make_chspan,
    _make_project,
)
from model_hub.tests.test_eval_playground_call_recording_gate import (
    ALL_RECORDING_URLS,
    NO_RECORDING_LEVELS,
    RECORDING_LEVELS,
    RECORDING_URL,
)
from model_hub.utils import annotation_queue_helpers as helpers
from simulate.tests.test_call_recording_read_paths import _own, _voice_run
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

QUEUES = "/model-hub/annotation-queues/"
PAIRS_ONLY = "This is a pairwise queue. Add two sources as a pair, not single items."


@pytest.fixture(autouse=True)
def allow_queue_features():
    allowed = SimpleNamespace(allowed=True, reason=None)
    with (
        patch("tfc.ee_gating.check_ee_can_create"),
        patch("tfc.ee_gating.check_ee_feature"),
        patch(
            "ee.usage.services.entitlements.Entitlements.check_feature",
            return_value=allowed,
        ),
        patch(
            "ee.usage.services.entitlements.Entitlements.can_create",
            return_value=allowed,
        ),
    ):
        yield


class _Workspace:
    """An organization with a dataset, and calls to the queue routes in it."""

    def __init__(self):
        self.org, self.ws, self.manager, self.project = _setup_tenant()
        self.dataset = Dataset.no_workspace_objects.create(
            name=f"DS-{uuid.uuid4().hex[:8]}",
            organization=self.org,
            workspace=self.ws,
            model_type="GenerativeLLM",
        )
        self.columns = {
            name: Column.no_workspace_objects.create(
                dataset=self.dataset,
                name=name,
                data_type=DataTypeChoices.TEXT.value,
                source="OTHERS",
            )
            for name in ("input", "output")
        }
        self.orders = 0

    def row(self, text):
        self.orders += 1
        row = Row.no_workspace_objects.create(dataset=self.dataset, order=self.orders)
        for name, column in self.columns.items():
            Cell.no_workspace_objects.create(
                dataset=self.dataset, row=row, column=column, value=f"{name} {text}"
            )
        return row

    def member(self, name, role=OrganizationRoles.MEMBER):
        user = User.objects.create(
            email=f"{name}-{uuid.uuid4().hex[:8]}@example.com",
            name=name,
            organization=self.org,
            role=role,
            is_active=True,
        )
        OrganizationMembership.objects.create(
            organization=self.org, user=user, role=role
        )
        WorkspaceMembership.objects.create(
            workspace=self.ws, user=user, role=OrganizationRoles.WORKSPACE_MEMBER
        )
        return user

    def call(self, method, path, user=None, data=None):
        return _api_call(
            method,
            f"{QUEUES}{path}",
            user=user or self.manager,
            org=self.org,
            ws=self.ws,
            data=data,
        )

    def queue(self, *, roles=None, mode="pairwise", **settings):
        """An active queue whose items any of its annotators may take."""
        settings = {"annotations_required": 1, "auto_assign": True, **settings}
        queue = AnnotationQueue.no_workspace_objects.create(
            name=f"PW-{uuid.uuid4().hex[:8]}",
            mode=mode,
            status="active",
            organization=self.org,
            workspace=self.ws,
            created_by=self.manager,
            **settings,
        )
        for user, role in (roles or {}).items():
            AnnotationQueueAnnotator.no_workspace_objects.create(
                queue=queue, user=user, role=role, roles=[role]
            )
        return queue

    def source(self, row):
        return {"source_type": "dataset_row", "source_id": str(row.pk)}

    def add_pair(self, queue, text="one"):
        first, second = self.row(f"{text} first"), self.row(f"{text} second")
        response = self.call(
            "post",
            f"{queue.pk}/items/add-pairs/",
            data={
                "pairs": [
                    {"source_a": self.source(first), "source_b": self.source(second)}
                ]
            },
        )
        assert response.status_code == 200, response.data
        return QueueItem.no_workspace_objects.get(
            pk=response.data["result"]["items"][0]["id"]
        )

    def vote(self, queue, item, user, choice, comment="", **extra):
        return self.call(
            "post",
            f"{queue.pk}/items/{item.pk}/pairwise/submit/",
            user=user,
            data={"choice": choice, "comment": comment, **extra},
        )

    def detail(self, queue, item, user, query=""):
        response = self.call(
            "get", f"{queue.pk}/items/{item.pk}/annotate-detail/{query}", user=user
        )
        assert response.status_code == 200, response.data
        return response.data["result"]

    def review(self, queue, item, user, action, notes=""):
        return self.call(
            "post",
            f"{queue.pk}/items/{item.pk}/review/",
            user=user,
            data={"action": action, "notes": notes},
        )


@pytest.fixture
def space():
    return _Workspace()


# --- creating the queue -----------------------------------------------------


def test_a_pairwise_queue_is_created_without_labels(space):
    response = _api_call(
        "post",
        QUEUES,
        user=space.manager,
        org=space.org,
        ws=space.ws,
        data={"name": "Compare answers", "mode": "pairwise"},
    )

    assert response.status_code == 201, response.data
    assert response.data["mode"] == "pairwise"
    assert response.data["labels"] == []


def _label(space):
    return AnnotationsLabels.no_workspace_objects.create(
        name=f"Tone {uuid.uuid4().hex[:6]}",
        type="thumbs_up_down",
        organization=space.org,
        workspace=space.ws,
        settings={},
    )


def test_a_pairwise_queue_takes_no_labels(space):
    label = _label(space)
    created = _api_call(
        "post",
        QUEUES,
        user=space.manager,
        org=space.org,
        ws=space.ws,
        data={"name": "Compare", "mode": "pairwise", "label_ids": [str(label.pk)]},
    )
    queue = space.queue()
    added = space.call(
        "post", f"{queue.pk}/add-label/", data={"label_id": str(label.pk)}
    )

    assert created.status_code == 400, created.data
    assert "has no labels" in str(created.data)
    assert added.status_code == 400, added.data
    assert not queue.queue_labels.filter(deleted=False).exists()


@pytest.mark.parametrize(
    ("mode", "other"), [("pairwise", "standard"), ("standard", "pairwise")]
)
def test_the_mode_of_a_queue_cannot_be_changed(space, mode, other):
    queue = space.queue(mode=mode)

    refused = space.call("patch", f"{queue.pk}/", data={"mode": other})
    kept = space.call("patch", f"{queue.pk}/", data={"mode": mode, "name": "Renamed"})

    assert refused.status_code == 400, refused.data
    assert kept.status_code == 200, kept.data
    queue.refresh_from_db()
    assert (queue.mode, queue.name) == (mode, "Renamed")


# --- filling it -------------------------------------------------------------


def test_single_items_are_refused(space):
    queue = space.queue()
    source = space.source(space.row("alone"))
    selection = {
        "mode": "filter",
        "source_type": "trace",
        "project_id": str(space.project.pk),
        "filter": [],
    }

    for path, data in (
        ("add-items/", {"items": [source]}),
        ("add-items/", {"selection": selection}),
        ("", source),
    ):
        response = space.call("post", f"{queue.pk}/items/{path}", data=data)
        assert response.status_code == 400, response.data
        assert PAIRS_ONLY in str(response.data)
    assert not QueueItem.no_workspace_objects.filter(queue=queue).exists()


def test_a_rule_does_not_fill_a_pairwise_queue(space):
    queue = space.queue()
    space.row("matched by the rule")
    conditions = {"scope": {"dataset_id": str(space.dataset.pk)}, "filter": []}

    created = space.call(
        "post",
        f"{queue.pk}/automation-rules/",
        data={
            "name": "All rows",
            "source_type": "dataset_row",
            "conditions": conditions,
        },
    )
    # A rule stored before the refusal.
    rule = AutomationRule.no_workspace_objects.create(
        name="Stored",
        queue=queue,
        source_type="dataset_row",
        conditions=conditions,
        organization=space.org,
        created_by=space.manager,
    )
    result = helpers.evaluate_rule(rule, user=space.manager)

    assert created.status_code == 400, created.data
    assert result["error"] == PAIRS_ONLY
    assert result["added"] == 0
    assert not QueueItem.no_workspace_objects.filter(queue=queue).exists()


def test_rules_with_another_action_still_work_in_a_pairwise_queue(space):
    queue = space.queue()
    path = f"{queue.pk}/automation-rules/"

    created = space.call(
        "post",
        path,
        data={
            "name": "Tag errors",
            "source_type": "trace",
            "destination": "add_tags",
            "action_config": {"tags": ["needs-review"]},
            "conditions": {
                "scope": {"project_id": str(space.project.pk)},
                "filter": [],
            },
        },
    )
    assert created.status_code == 201, created.data
    rule_path = f"{path}{created.data['id']}/"
    renamed = space.call("patch", rule_path, data={"name": "Tag failures"})
    rerouted = space.call("patch", rule_path, data={"destination": "queue"})

    assert renamed.status_code == 200, renamed.data
    assert rerouted.status_code == 400, rerouted.data
    assert PAIRS_ONLY in str(rerouted.data)


def test_a_stored_rule_that_adds_items_can_be_switched_off_but_not_on(space):
    rule = AutomationRule.no_workspace_objects.create(
        name="Stored",
        queue=space.queue(),
        source_type="dataset_row",
        conditions={"scope": {"dataset_id": str(space.dataset.pk)}, "filter": []},
        organization=space.org,
        created_by=space.manager,
        enabled=True,
    )
    path = f"{rule.queue_id}/automation-rules/{rule.pk}/"

    off = space.call("patch", path, data={"enabled": False})
    on = space.call("patch", path, data={"enabled": True})

    assert off.status_code == 200, off.data
    assert on.status_code == 400, on.data
    rule.refresh_from_db()
    assert rule.enabled is False


def test_a_project_rule_does_not_name_a_pairwise_queue(space):
    def create(queue):
        return _api_call(
            "post",
            f"/model-hub/projects/{space.project.pk}/automation-rules/",
            user=space.manager,
            org=space.org,
            ws=space.ws,
            data={
                "name": f"Rule {uuid.uuid4().hex[:6]}",
                "destination": "queue",
                "queue": str(queue.pk),
                "source_type": "trace",
                "conditions": {"filter": []},
            },
        )

    refused = create(space.queue())
    accepted = create(space.queue(mode="standard"))

    assert refused.status_code == 400, refused.data
    assert PAIRS_ONLY in str(refused.data)
    assert accepted.status_code == 201, accepted.data


def test_a_standard_queue_still_takes_single_items(space):
    queue = space.queue(mode="standard")

    response = space.call(
        "post",
        f"{queue.pk}/items/add-items/",
        data={"items": [space.source(space.row("alone"))]},
    )

    assert response.status_code == 200, response.data
    assert response.data["result"]["added"] == 1


def test_only_a_manager_adds_pairs(space):
    annotator = space.member("annotator")
    queue = space.queue(roles={annotator: "annotator"})
    pair = {
        "source_a": space.source(space.row("a")),
        "source_b": space.source(space.row("b")),
    }

    response = space.call(
        "post",
        f"{queue.pk}/items/add-pairs/",
        user=annotator,
        data={"pairs": [pair]},
    )

    assert response.status_code == 403, response.data
    assert not QueueItem.no_workspace_objects.filter(queue=queue).exists()


def test_a_missing_source_names_its_side_and_adds_nothing(space):
    queue = space.queue()
    row = space.row("there")
    good = {"source_a": space.source(row), "source_b": space.source(space.row("b"))}
    missing = {
        "source_a": space.source(row),
        "source_b": {"source_type": "dataset_row", "source_id": str(uuid.uuid4())},
    }

    alone = space.call(
        "post", f"{queue.pk}/items/add-pairs/", data={"pairs": [missing]}
    )
    second = space.call(
        "post", f"{queue.pk}/items/add-pairs/", data={"pairs": [good, missing]}
    )

    assert "Source B is missing" in str(alone.data)
    assert "Source B of pair 2 is missing" in str(second.data)
    assert not QueueItem.no_workspace_objects.filter(queue=queue).exists()


def test_a_source_of_another_organization_is_missing(space):
    other = _Workspace()
    queue = space.queue()

    response = space.call(
        "post",
        f"{queue.pk}/items/add-pairs/",
        data={
            "pairs": [
                {
                    "source_a": space.source(space.row("ours")),
                    "source_b": space.source(other.row("theirs")),
                }
            ]
        },
    )

    assert response.status_code == 400, response.data
    assert not QueueItem.no_workspace_objects.filter(queue=queue).exists()


@pytest.mark.parametrize("source_type", ["dataset_row", "call_execution"])
@pytest.mark.parametrize("side", ["source_a", "source_b"])
def test_a_mistyped_id_names_its_own_side(space, source_type, side):
    """It is the only wrong one, so the other side must not be blamed for it."""
    queue = space.queue()
    pair = {name: space.source(space.row(name)) for name in ("source_a", "source_b")}
    pair[side] = {"source_type": source_type, "source_id": str(uuid.uuid4())[:-1]}

    response = space.call(
        "post", f"{queue.pk}/items/add-pairs/", data={"pairs": [pair]}
    )

    assert response.status_code == 400, response.data
    name = "Source A" if side == "source_a" else "Source B"
    assert f"{name} is missing" in str(response.data)
    assert not QueueItem.no_workspace_objects.filter(queue=queue).exists()


@pytest.mark.parametrize("source_type", ["trace", "trace_session"])
def test_a_mistyped_id_in_a_project_is_not_a_failed_read(space, traces, source_type):
    """Trying again cannot help, so nobody is told to."""
    queue = space.queue()
    mistyped = {
        "source_type": source_type,
        "source_id": str(uuid.uuid4())[:-1],
        "project_id": str(traces.project.pk),
    }

    response = space.call(
        "post",
        f"{queue.pk}/items/add-pairs/",
        data={"pairs": [{"source_a": traces.sources[0], "source_b": mistyped}]},
    )

    assert response.status_code == 400, response.data
    assert "Source B is missing" in str(response.data)


@pytest.mark.parametrize("written", [lambda pk: str(pk).upper(), lambda pk: pk.hex])
def test_an_id_written_another_way_is_the_same_source(space, written):
    queue = space.queue()
    first, second = space.row("first"), space.row("second")
    typed = {"source_type": "dataset_row", "source_id": written(first.pk)}

    def add(source_a, source_b):
        return space.call(
            "post",
            f"{queue.pk}/items/add-pairs/",
            data={"pairs": [{"source_a": source_a, "source_b": source_b}]},
        )

    added = add(typed, space.source(second))
    again = add(space.source(first), space.source(second))
    itself = add(space.source(first), typed)

    assert added.status_code == 200, added.data
    [item] = added.data["result"]["items"]
    assert item["source_a"] == space.source(first)
    assert (again.data["result"]["added"], again.data["result"]["duplicates"]) == (0, 1)
    assert itself.status_code == 400, itself.data
    assert "two different sources" in str(itself.data)


@pytest.fixture
def traces(space, monkeypatch):
    """Finished traces of one project, read from a stand-in trace store."""
    project = _make_project(organization=space.org, workspace=space.ws)
    spans = [_make_chspan(project_id=project.pk) for _ in range(4)]
    reads = []

    class Reader(_PageReaderCM):
        def roots_by_trace_ids(self, trace_ids, **scope):
            wanted = {str(trace_id) for trace_id in trace_ids}
            reads.append(len(wanted))
            project_id = scope.get("project_id")
            return [
                span
                for span in spans
                if str(span.trace_id) in wanted
                and (project_id is None or str(project_id) == str(span.project_id))
            ]

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.get_reader", lambda: Reader(spans)
    )
    return SimpleNamespace(
        project=project,
        reads=reads,
        sources=[
            {
                "source_type": "trace",
                "source_id": str(span.trace_id),
                "project_id": str(project.pk),
            }
            for span in spans
        ],
    )


def test_the_traces_of_a_request_are_read_at_once(space, traces):
    queue = space.queue()
    a, b, c, d = traces.sources

    response = space.call(
        "post",
        f"{queue.pk}/items/add-pairs/",
        data={
            "pairs": [{"source_a": a, "source_b": b}, {"source_a": c, "source_b": d}]
        },
    )

    assert response.status_code == 200, response.data
    assert response.data["result"]["added"] == 2
    assert response.data["result"]["items"][0]["source_a"] == a
    assert traces.reads == [4]


def test_a_failed_trace_read_adds_nothing_and_can_be_retried(
    space, traces, monkeypatch
):
    queue = space.queue()
    a, b, *_ = traces.sources

    def down():
        raise ConnectionError("trace store down")

    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", down)
    response = space.call(
        "post",
        f"{queue.pk}/items/add-pairs/",
        data={"pairs": [{"source_a": a, "source_b": b}]},
    )

    assert response.status_code == 503, response.data
    assert "retry" in str(response.data)


# --- the item list ----------------------------------------------------------


def test_the_list_shows_both_sides_of_a_pair(space):
    queue = space.queue()
    item = space.add_pair(queue)

    response = space.call("get", f"{queue.pk}/items/?limit=25")

    assert response.status_code == 200, response.data
    [row] = response.data["results"]
    assert row["source_type"] == "pairwise"
    assert row["source_a"] == item.source_a
    preview = row["source_preview"]
    assert preview["type"] == "pairwise"
    for side in ("source_a", "source_b"):
        assert preview[side]["dataset_name"] == space.dataset.name
        assert preview[side]["source_id"] == getattr(item, side)["source_id"]
    assert preview["source_a"]["row_order"] != preview["source_b"]["row_order"]


def test_a_longer_list_of_pairs_costs_no_more_queries(space, traces):
    def queries(queue):
        with CaptureQueriesContext(connection) as captured:
            response = space.call("get", f"{queue.pk}/items/?limit=25")
        assert response.status_code == 200, response.data
        return len(response.data["results"]), len(captured)

    short, long = space.queue(), space.queue()
    space.add_pair(short, "short")
    for number in range(6):
        space.add_pair(long, f"long {number}")

    # The first request also fills caches that later ones read.
    queries(short)
    few_rows, few = queries(short)
    many_rows, many = queries(long)

    assert (few_rows, many_rows) == (1, 6)
    assert many == few


def test_the_traces_of_a_page_are_read_at_once(space, traces):
    queue = space.queue()
    a, b, c, d = traces.sources
    space.call(
        "post",
        f"{queue.pk}/items/add-pairs/",
        data={
            "pairs": [{"source_a": a, "source_b": b}, {"source_a": c, "source_b": d}]
        },
    )
    traces.reads.clear()

    response = space.call("get", f"{queue.pk}/items/?limit=25")

    assert response.status_code == 200, response.data
    names = [
        row["source_preview"][side].get("name")
        for row in response.data["results"]
        for side in ("source_a", "source_b")
    ]
    assert names == ["collector root span"] * 4
    assert traces.reads == [4]


def test_a_deleted_source_does_not_hide_the_other_one(space):
    queue = space.queue()
    item = space.add_pair(queue)
    Row._base_manager.filter(pk=item.source_b["source_id"]).delete()

    content = helpers.resolve_source_content(
        QueueItem.no_workspace_objects.get(pk=item.pk)
    )

    assert content["source_a"]["fields"]["input"] == "input one first"
    assert content["source_b"]["deleted"] is True


def test_a_copy_of_a_trace_in_another_project_is_not_mixed_up(space, monkeypatch):
    """A page cache holds one source for an id, and a trace id can be in two
    projects: the side then reads its own copy."""
    shown = SimpleNamespace(project_id="project-1")
    cache = helpers.CollectorSourceCache(trace_roots={"trace-1": shown})
    side = SimpleNamespace(
        trace_id="trace-1", observation_span_id=None, project_id="project-1"
    )

    assert helpers._side_source_cache(side, cache) is cache
    side.project_id = "project-2"
    assert helpers._side_source_cache(side, cache) is None


# --- voting -----------------------------------------------------------------


def test_a_vote_saves_the_reason_and_opens_the_next_pair(space):
    annotator = space.member("annotator")
    queue = space.queue(roles={annotator: "annotator"})
    last, first = space.add_pair(queue, "older"), space.add_pair(queue, "newer")

    opened = space.vote(queue, first, annotator, "B", "Shorter and right")
    closed = space.vote(queue, last, annotator, "tie")

    assert opened.status_code == 200, opened.data
    result = opened.data["result"]
    assert (result["choice"], result["comment"]) == ("B", "Shorter and right")
    assert result["status"] == "completed"
    assert result["next_item"]["id"] == str(last.pk)
    # The last vote completes the queue, and nothing is left to open.
    assert closed.data["result"]["next_item"] is None
    queue.refresh_from_db()
    assert queue.status == "completed"


def test_a_vote_can_be_changed_after_the_queue_completed(space):
    annotator = space.member("annotator")
    queue = space.queue(roles={annotator: "annotator"})
    item = space.add_pair(queue)

    space.vote(queue, item, annotator, "A")
    changed = space.vote(queue, item, annotator, "B", "Read it again")

    assert changed.status_code == 200, changed.data
    vote = PairwiseAnnotation.no_workspace_objects.get(queue_item=item)
    assert (vote.choice, vote.comment) == ("B", "Read it again")


@pytest.mark.parametrize("role", ["reviewer", None])
def test_only_annotators_and_managers_vote(space, role):
    user = space.member("other")
    queue = space.queue(roles={user: role} if role else {})
    item = space.add_pair(queue)

    response = space.vote(queue, item, user, "A")

    assert response.status_code == 403, response.data
    assert "Only queue annotators or managers" in str(response.data)
    assert not PairwiseAnnotation.no_workspace_objects.filter(queue_item=item).exists()


def test_a_removed_pair_takes_no_votes(space):
    queue = space.queue()
    item = space.add_pair(queue)
    space.call("delete", f"{queue.pk}/items/{item.pk}/")

    response = space.vote(queue, item, space.manager, "A")

    assert response.status_code == 404, response.data


def test_a_voter_keeps_access_to_an_unassigned_pair(space):
    """With manual assignment, the person who voted may read and change it."""
    annotator = space.member("annotator")
    queue = space.queue(
        roles={annotator: "annotator"}, auto_assign=False, annotations_required=2
    )
    item = space.add_pair(queue)
    refused = space.vote(queue, item, annotator, "A")
    PairwiseAnnotation.no_workspace_objects.create(
        queue_item=item,
        annotator=annotator,
        choice="A",
        organization=space.org,
        workspace=space.ws,
    )

    changed = space.vote(queue, item, annotator, "B")

    assert refused.status_code == 403, refused.data
    assert changed.status_code == 200, changed.data


def test_a_skipped_pair_is_voted_on_later(space):
    annotator = space.member("annotator")
    queue = space.queue(roles={annotator: "annotator"})
    older, newer = space.add_pair(queue, "older"), space.add_pair(queue, "newer")

    skipped = space.call(
        "post", f"{queue.pk}/items/{newer.pk}/skip/", user=annotator, data={}
    )
    space.vote(queue, older, annotator, "A")
    # A manager may complete a queue that still has skipped items.
    space.call("post", f"{queue.pk}/update-status/", data={"status": "completed"})
    resumed = space.vote(queue, newer, annotator, "B")

    assert skipped.status_code == 200, skipped.data
    assert skipped.data["result"]["next_item"]["id"] == str(older.pk)
    assert resumed.status_code == 200, resumed.data
    assert resumed.data["result"]["status"] == "completed"


def test_a_pair_that_has_its_votes_goes_only_to_its_voters(space):
    """Sent back for changes, a pair is offered first. Someone who cannot vote on
    it any more must get the next pair instead, and be told why if they open it."""
    voter, other = space.member("voter"), space.member("other")
    reviewer = space.member("reviewer")
    queue = space.queue(
        roles={voter: "annotator", other: "annotator", reviewer: "reviewer"},
        requires_review=True,
    )
    open_pair, voted = space.add_pair(queue, "open"), space.add_pair(queue, "voted")
    space.vote(queue, voted, voter, "A")
    space.review(queue, voted, reviewer, "request_changes", "Why A?")

    def next_for(user):
        response = space.call("get", f"{queue.pk}/items/next-item/", user=user)
        return response.data["result"]["item"]["id"]

    assert next_for(voter) == str(voted.pk)
    assert next_for(other) == str(open_pair.pk)
    assert space.detail(queue, open_pair, other)["prev_item_id"] is None
    # What the workspace says is what the server answers to a vote.
    reason = space.detail(queue, voted, other)["pairwise_vote_refusal"]
    refused = space.vote(queue, voted, other, "B")
    assert refused.status_code == 400, refused.data
    assert reason and reason in str(refused.data)
    assert space.detail(queue, voted, voter)["pairwise_vote_refusal"] is None


def _open_to_vote(space, queue, item, user):
    """Open a pair as the workspace does when it needs one vote; returns who
    holds it then."""
    space.detail(queue, item, user, "?reserve=true")
    item.refresh_from_db()
    return item.reserved_by


def test_an_open_pair_is_held_for_whoever_opens_it_to_vote(space):
    first, second = space.member("first"), space.member("second")
    queue = space.queue(roles={first: "annotator", second: "annotator"})
    item = space.add_pair(queue)

    assert _open_to_vote(space, queue, item, first) == first
    refused = space.vote(queue, item, second, "B")
    voted = space.vote(queue, item, first, "A")

    assert refused.status_code == 409, refused.data
    assert voted.status_code == 200, voted.data


@pytest.mark.parametrize("sent_back", [True, False])
def test_a_look_at_a_pair_with_all_its_votes_does_not_lock_out_its_voter(
    space, sent_back
):
    voter, other = space.member("voter"), space.member("other")
    reviewer = space.member("reviewer")
    queue = space.queue(
        roles={voter: "annotator", other: "annotator", reviewer: "reviewer"},
        requires_review=sent_back,
    )
    # A second pair keeps the queue open.
    space.add_pair(queue, "open")
    item = space.add_pair(queue, "voted")
    space.vote(queue, item, voter, "A")
    if sent_back:
        space.review(queue, item, reviewer, "request_changes", "Why A?")

    assert _open_to_vote(space, queue, item, other) is None
    changed = space.vote(queue, item, voter, "B", "Read it again")

    assert changed.status_code == 200, changed.data
    assert changed.data["result"]["choice"] == "B"


@pytest.mark.parametrize("role", ["reviewer", None])
def test_a_look_without_the_right_to_vote_does_not_lock_out_an_annotator(space, role):
    annotator, onlooker = space.member("annotator"), space.member("onlooker")
    roles = {annotator: "annotator", **({onlooker: role} if role else {})}
    queue = space.queue(roles=roles)
    item = space.add_pair(queue)
    # Assigned to nobody, anyone in the workspace may open it.
    QueueItemAssignment.objects.filter(queue_item=item).delete()

    assert _open_to_vote(space, queue, item, onlooker) is None
    assert space.vote(queue, item, annotator, "A").status_code == 200


def test_a_manager_s_look_at_an_assigned_pair_does_not_lock_out_its_annotator(space):
    annotator = space.member("annotator")
    queue = space.queue(roles={annotator: "annotator"}, auto_assign=False)
    item = space.add_pair(queue)
    QueueItemAssignment.objects.create(queue_item=item, user=annotator)

    assert _open_to_vote(space, queue, item, space.manager) is None
    refused = space.vote(queue, item, space.manager, "B")
    voted = space.vote(queue, item, annotator, "A")

    assert refused.status_code == 403, refused.data
    assert voted.status_code == 200, voted.data


# --- a workspace Viewer -----------------------------------------------------


@pytest.mark.parametrize("role", ["annotator", "manager"])
def test_a_workspace_viewer_votes_by_the_role_in_the_queue(space, role):
    """Signed in as in the browser: the sign-in refuses a Viewer's writes to the
    workspace, and leaves the work on queue items to the queue's own roles."""
    viewer = create_workspace_viewer(space.org, space.ws, email_prefix="viewer")
    queue = space.queue(roles={viewer: role})
    item = space.add_pair(queue)
    client = jwt_workspace_client(viewer, space.org, space.ws)

    voted = client.post(
        f"{QUEUES}{queue.pk}/items/{item.pk}/pairwise/submit/",
        {"choice": "A", "comment": "Clearer"},
        format="json",
    )

    assert voted.status_code == 200, voted.data
    vote = PairwiseAnnotation.no_workspace_objects.get(queue_item=item)
    assert (vote.annotator, vote.choice, vote.comment) == (viewer, "A", "Clearer")


def test_a_workspace_viewer_outside_the_queue_neither_votes_nor_adds_pairs(space):
    viewer = create_workspace_viewer(space.org, space.ws, email_prefix="viewer")
    queue = space.queue()
    item = space.add_pair(queue)
    client = jwt_workspace_client(viewer, space.org, space.ws)
    pair = {
        "source_a": space.source(space.row("a")),
        "source_b": space.source(space.row("b")),
    }

    voted = client.post(
        f"{QUEUES}{queue.pk}/items/{item.pk}/pairwise/submit/",
        {"choice": "A"},
        format="json",
    )
    added = client.post(
        f"{QUEUES}{queue.pk}/items/add-pairs/", {"pairs": [pair]}, format="json"
    )

    assert voted.status_code == 403, voted.data
    assert "Only queue annotators or managers" in str(voted.data)
    assert added.status_code == 403, added.data
    assert "Write access denied" in str(added.data)
    assert not PairwiseAnnotation.no_workspace_objects.filter(queue_item=item).exists()


@pytest.mark.parametrize("action", ["submit", "import"])
def test_label_answers_are_not_taken_for_a_pair(space, action):
    queue = space.queue()
    item = space.add_pair(queue)

    response = space.call(
        "post",
        f"{queue.pk}/items/{item.pk}/annotations/{action}/",
        data={"annotations": [{"label_id": str(uuid.uuid4()), "value": "up"}]},
    )

    assert response.status_code == 400, response.data
    assert "Vote A, B or tie" in str(response.data)
    item.refresh_from_db()
    assert item.status == "pending"


# --- the workspace ----------------------------------------------------------


def test_the_workspace_shows_own_votes_and_a_reviewer_sees_all(space):
    first, second = space.member("first"), space.member("second")
    reviewer = space.member("reviewer")
    queue = space.queue(
        roles={first: "annotator", second: "annotator", reviewer: "reviewer"},
        annotations_required=2,
        requires_review=True,
    )
    item = space.add_pair(queue)
    space.vote(queue, item, first, "A", "Clearer")
    space.vote(queue, item, second, "B", "Shorter")

    own = space.detail(queue, item, first)
    review = "?view_mode=review&review_status=pending_review"
    every = space.detail(queue, item, reviewer, review)

    assert [(v["choice"], v["comment"]) for v in own["pairwise_votes"]] == [
        ("A", "Clearer")
    ]
    assert [(v["annotator_name"], v["choice"]) for v in every["pairwise_votes"]] == [
        ("first", "A"),
        ("second", "B"),
    ]
    assert str(every["pairwise_votes"][0]["annotator"]) == str(first.pk)
    # Asking for the review view does not make a reviewer.
    asked = space.detail(queue, item, first, "?view_mode=review")
    assert len(asked["pairwise_votes"]) == 1
    content = every["item"]["source_content"]
    assert content["source_a"]["fields"]["output"] == "output one first"
    assert content["source_b"]["source_type"] == "dataset_row"


def test_the_workspace_of_an_ordinary_queue_is_unchanged(space):
    queue = space.queue(mode="standard")
    space.call(
        "post",
        f"{queue.pk}/items/add-items/",
        data={"items": [space.source(space.row("alone"))]},
    )
    item = QueueItem.no_workspace_objects.get(queue=queue)

    assert "pairwise_votes" not in space.detail(queue, item, space.manager)


# --- review -----------------------------------------------------------------


def _voted_for_review(space):
    voter, reviewer = space.member("voter"), space.member("reviewer")
    queue = space.queue(
        roles={voter: "annotator", reviewer: "reviewer"}, requires_review=True
    )
    item = space.add_pair(queue)
    response = space.vote(queue, item, voter, "A", "Clearer")
    assert response.status_code == 200, response.data
    item.refresh_from_db()
    assert (item.status, item.review_status) == ("in_progress", "pending_review")
    return queue, item, voter, reviewer


def test_a_reviewer_approves_a_vote(space):
    queue, item, _voter, reviewer = _voted_for_review(space)

    response = space.review(queue, item, reviewer, "approve")

    assert response.status_code == 200, response.data
    item.refresh_from_db()
    assert (item.status, item.review_status) == ("completed", "approved")


def test_requested_changes_bring_the_pair_back_to_its_voter(space):
    queue, item, voter, reviewer = _voted_for_review(space)

    sent_back = space.review(queue, item, reviewer, "request_changes", "Why A?")
    item.refresh_from_db()
    status_after = item.review_status
    voted = space.vote(queue, item, voter, "A", "It answers the question")
    approved = space.review(queue, item, reviewer, "approve")

    assert sent_back.status_code == 200, sent_back.data
    assert status_after == "rejected"
    assert voted.status_code == 200, voted.data
    assert approved.status_code == 200, approved.data
    item.refresh_from_db()
    assert item.review_status == "approved"


def test_nobody_reviews_their_own_vote(space):
    queue = space.queue(requires_review=True)
    item = space.add_pair(queue)
    space.vote(queue, item, space.manager, "A")

    single = space.review(queue, item, space.manager, "approve")
    bulk = space.call(
        "post",
        f"{queue.pk}/items/bulk-review/",
        data={"item_ids": [str(item.pk)], "action": "approve"},
    )

    assert single.status_code == 403, single.data
    assert bulk.data["result"]["reviewed"] == 0
    assert "your own" in str(bulk.data["result"]["errors"])
    item.refresh_from_db()
    assert item.review_status == "pending_review"


def test_pairs_are_approved_in_bulk(space):
    queue, item, _voter, reviewer = _voted_for_review(space)

    response = space.call(
        "post",
        f"{queue.pk}/items/bulk-review/",
        user=reviewer,
        data={"item_ids": [str(item.pk)], "action": "approve"},
    )

    assert response.data["result"]["reviewed_item_ids"] == [str(item.pk)]
    item.refresh_from_db()
    assert item.status == "completed"


def test_the_review_queue_leaves_out_pairs_the_reviewer_voted_on(space):
    voter = space.member("voter")
    queue = space.queue(roles={voter: "annotator"}, requires_review=True)
    others, own = space.add_pair(queue, "others"), space.add_pair(queue, "own")
    space.vote(queue, others, voter, "A")
    space.vote(queue, own, space.manager, "B")

    response = space.call(
        "get",
        f"{queue.pk}/items/next-item/?view_mode=review&review_status=pending_review",
    )

    assert response.data["result"]["item"]["id"] == str(others.pk)


# --- results ----------------------------------------------------------------


@pytest.fixture
def voted(space):
    """Two pairs with two votes each: one agreed on, one not."""
    first, second = space.member("first"), space.member("second")
    queue = space.queue(
        roles={first: "annotator", second: "annotator"}, annotations_required=2
    )
    agreed, split = space.add_pair(queue, "agreed"), space.add_pair(queue, "split")
    for item, votes in ((agreed, "AA"), (split, "AB")):
        for user, choice in zip((first, second), votes, strict=True):
            response = space.vote(queue, item, user, choice, f"{choice} it is")
            assert response.status_code == 200, response.data
    return SimpleNamespace(
        queue=queue, agreed=agreed, split=split, first=first, second=second
    )


def test_agreement_compares_the_votes(space, voted):
    response = space.call("get", f"{voted.queue.pk}/agreement/")

    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["overall_agreement"] == 0.5
    [choice] = result["labels"].values()
    assert choice["label_name"] == "Preferred side"
    assert choice["agreement_pct"] == 0.5
    assert choice["cohens_kappa"] is not None
    assert choice["disagreement_items"] == [str(voted.split.pk)]
    [pair] = result["annotator_pairs"]
    assert {pair["annotator_1_id"], pair["annotator_2_id"]} == {
        str(voted.first.pk),
        str(voted.second.pk),
    }
    names = {str(user.pk): user.name for user in (voted.first, voted.second)}
    assert pair["annotator_1_name"] == names[pair["annotator_1_id"]]
    assert pair["annotator_2_name"] == names[pair["annotator_2_id"]]
    assert (pair["agreement_pct"], pair["total_comparisons"]) == (0.5, 2)


def test_removed_pairs_leave_the_results(space, voted):
    space.call("delete", f"{voted.queue.pk}/items/{voted.split.pk}/")

    agreement = space.call("get", f"{voted.queue.pk}/agreement/").data["result"]
    results = space.call("get", f"{voted.queue.pk}/items/pairwise-results/")

    assert agreement["overall_agreement"] == 1.0
    assert results.data["result"]["overall"]["tallies"] == {"A": 2, "B": 0, "tie": 0}


def test_analytics_and_progress_count_the_votes(space, voted):
    analytics = space.call("get", f"{voted.queue.pk}/analytics/").data["result"]
    progress = space.call("get", f"{voted.queue.pk}/progress/").data["result"]

    completed = {
        entry["name"]: entry["completed"]
        for entry in analytics["annotator_performance"]
    }
    assert completed == {"first": 2, "second": 2}
    counts = {
        entry["name"]: entry["annotations_count"]
        for entry in progress["annotator_stats"]
    }
    assert counts == {"first": 2, "second": 2}


def test_the_export_holds_every_vote_and_both_sources(space, voted):
    rows = space.call("get", f"{voted.queue.pk}/export/").data["result"]

    assert [row["item_id"] for row in rows] == [
        str(voted.agreed.pk),
        str(voted.split.pk),
    ]
    split = rows[1]
    assert [
        (entry["annotator_name"], entry["value"], entry["notes"])
        for entry in split["annotations"]
    ] == [("first", "A", "A it is"), ("second", "B", "B it is")]
    assert split["annotations"][0]["label_name"] == "Preferred side"
    assert split["source"]["source_a"]["fields"]["input"] == "input split first"
    assert split["source"]["source_b"]["source_id"] == voted.split.source_b["source_id"]


def test_the_csv_export_has_a_line_for_every_vote(space, voted):
    response = space.call("get", f"{voted.queue.pk}/export/?export_format=csv")

    lines = list(csv.DictReader(io.StringIO(response.content.decode())))
    assert [(line["annotator_name"], line["value"]) for line in lines] == [
        ("first", "A"),
        ("second", "A"),
        ("first", "A"),
        ("second", "B"),
    ]
    source = json.loads(lines[0]["source"])
    assert source["source_a"]["fields"]["output"] == "output agreed first"


def test_votes_and_sources_are_exported_to_a_dataset(space, voted):
    response = space.call(
        "post",
        f"{voted.queue.pk}/export-to-dataset/",
        data={"dataset_name": f"Votes {uuid.uuid4().hex[:6]}"},
    )

    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["rows_created"] == 2
    cells = Cell.no_workspace_objects.filter(
        dataset_id=result["dataset_id"],
        row__metadata__queue_item_id=str(voted.split.pk),
    ).values_list("column__name", "value")
    row = dict(cells)
    assert row["source_a_input"] == "input split first"
    assert row["source_b_output"] == "output split second"
    assert row["source_b_id"] == voted.split.source_b["source_id"]
    assert (row["votes_a"], row["votes_b"], row["votes_tie"]) == ("1", "1", "0")
    assert row["Preferred side annotation 1 score"] == "A"
    assert row["Preferred side annotation 2 score"] == "B"
    assert row["Preferred side annotation 2 notes"] == "B it is"


def test_exported_rows_are_numbered_from_one_and_go_on_without_a_gap(space, voted):
    def export(**target):
        response = space.call(
            "post", f"{voted.queue.pk}/export-to-dataset/", data=target
        )
        assert response.status_code == 200, response.data
        dataset_id = response.data["result"]["dataset_id"]
        rows = Row.no_workspace_objects.filter(dataset_id=dataset_id, deleted=False)
        # The page shows order 0 as row 1.
        orders = rows.values_list("order", flat=True)
        return dataset_id, sorted(order + 1 for order in orders)

    dataset_id, numbers = export(dataset_name=f"Votes {uuid.uuid4().hex[:6]}")
    assert numbers == [1, 2]
    assert export(dataset_id=dataset_id)[1] == [1, 2, 3, 4]

    # A dataset exported before this kept its numbers, which start at 2.
    Row.no_workspace_objects.filter(dataset_id=dataset_id).update(order=F("order") + 1)
    assert export(dataset_id=dataset_id)[1] == [2, 3, 4, 5, 6, 7]


def test_the_export_fields_of_a_pair_name_both_sides(space, voted):
    response = space.call("get", f"{voted.queue.pk}/export-fields/")

    ids = {field["id"] for field in response.data["result"]["fields"]}
    assert {"source_a.input", "source_b.output", "pairwise_votes_tie"} <= ids
    assert "attr:source_a.fields.input" in ids
    # A single item's own fields would stay empty for every pair.
    assert not {"input", "latency_ms", "call_id"} & ids


def test_an_ordinary_queue_still_exports_its_scores(space):
    label = _label(space)
    queue = space.queue(mode="standard")
    AnnotationQueueLabel.no_workspace_objects.create(queue=queue, label=label, order=1)
    row = space.row("alone")
    space.call(
        "post",
        f"{queue.pk}/items/add-items/",
        data={"items": [space.source(row)]},
    )
    item = QueueItem.no_workspace_objects.get(queue=queue)
    Score.no_workspace_objects.create(
        source_type="dataset_row",
        dataset_row=row,
        queue_item=item,
        annotator=space.manager,
        label=label,
        value={"value": "up"},
        score_source="human",
        organization=space.org,
        workspace=space.ws,
    )

    [exported] = space.call("get", f"{queue.pk}/export/").data["result"]
    fields = space.call("get", f"{queue.pk}/export-fields/").data["result"]["fields"]

    assert exported["source_id"] == str(row.pk)
    assert [entry["label_id"] for entry in exported["annotations"]] == [str(label.pk)]
    ids = {field["id"] for field in fields}
    assert {"input", "latency_ms", f"label:{label.pk}:value"} <= ids
    assert not any(field_id.startswith("source_a") for field_id in ids)


# --- recordings -------------------------------------------------------------


@pytest.mark.parametrize(
    ("level", "kept"),
    [*((level, False) for level in NO_RECORDING_LEVELS), (RECORDING_LEVELS[0], True)],
)
def test_a_call_in_a_pair_is_served_with_its_run_s_recordings_or_none(
    space, level, kept
):
    """The run of the call decides: its recordings are in what a pair shows and
    exports, and in the text people wrote beside it, or nowhere."""
    run_test, _, (call,) = _voice_run(space.org, space.ws)
    _own(run_test, level, space.org, space.ws)
    voter = space.member("voter")
    queue = space.queue(roles={voter: "annotator"})
    added = space.call(
        "post",
        f"{queue.pk}/items/add-pairs/",
        data={
            "pairs": [
                {
                    "source_a": {
                        "source_type": "call_execution",
                        "source_id": str(call.pk),
                    },
                    "source_b": space.source(space.row("written answer")),
                }
            ]
        },
    )
    assert added.status_code == 200, added.data
    item = QueueItem.no_workspace_objects.get(queue=queue)
    space.vote(queue, item, voter, "A", f"Better at {RECORDING_URL}")
    QueueItem.no_workspace_objects.filter(pk=item.pk).update(
        review_notes=f"Checked against {RECORDING_URL}"
    )

    review = space.detail(queue, item, space.manager, "?view_mode=review")
    listed = space.call("get", f"{queue.pk}/items/?limit=25").data["results"]
    export = space.call("get", f"{queue.pk}/export/").data["result"]
    dataset = space.call(
        "post",
        f"{queue.pk}/export-to-dataset/",
        data={"dataset_name": f"Calls {uuid.uuid4().hex[:6]}"},
    )
    assert dataset.status_code == 200, dataset.data
    cells = Cell.no_workspace_objects.filter(
        dataset_id=dataset.data["result"]["dataset_id"]
    ).values_list("value", flat=True)

    for served in (review, listed, export, list(cells)):
        text = json.dumps(served, default=str)
        assert (RECORDING_URL in text) is kept
        if not kept:
            assert not [url for url in ALL_RECORDING_URLS if url in text]
    # The other side and the vote itself are served either way.
    assert review["pairwise_votes"][0]["choice"] == "A"
    written = review["item"]["source_content"]["source_b"]["fields"]
    assert written["output"] == "output written answer"


def test_text_beside_a_pair_is_served_as_both_its_sides_are():
    """A comment may quote a recording of either side, so it is served as it is
    only where both sides keep theirs."""
    url = "https://recordings.example.test/call.mp3"
    item = QueueItem(
        source_type="pairwise",
        source_a={"source_type": "call_execution", "source_id": str(uuid.uuid4())},
        source_b={"source_type": "dataset_row", "source_id": str(uuid.uuid4())},
    )
    call = helpers.pairwise_side_items(item)["source_a"]
    preview = {"type": "pairwise", "source_a": {"name": url}, "source_b": {"name": url}}

    kept, withheld = helpers.SourceRecordingGate(), helpers.SourceRecordingGate()
    kept._kept_items.add(call.id)
    withheld._withheld_items.add(call.id)

    assert kept.served_text(item, f"Heard at {url}") == f"Heard at {url}"
    assert url not in withheld.served_text(item, f"Heard at {url}")
    assert kept.preview(item, preview) == preview
    served = withheld.preview(item, preview)
    assert url not in str(served["source_a"])
    assert served["source_b"] == {"name": url}
