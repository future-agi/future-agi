"""Public, API-key management of a project's automation rules.

``GET /tracer/public/v1/projects/<project_id>/automation-rules/`` lists the
project's rules (filtered, sampled routing of traces or spans to an annotation
queue or a dataset) and ``GET .../<rule_id>/`` reads one. ``POST
.../<rule_id>/enable/`` and ``.../disable/`` switch a rule on and off, for a
full key whose person may change the rule in the app. Creating, editing and
deleting a rule stay in the app. A webhook rule's URL and signing secret are
never returned.
"""

import json
import uuid
from types import SimpleNamespace
from unittest import mock

import pytest
from rest_framework import status

from accounts.models.workspace import Workspace
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AutomationRule,
)
from model_hub.models.choices import AnnotatorRole
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.utils.annotation_queue_helpers import AUTOMATION_RULE_SCOPE_ERROR
from tfc.constants.levels import Level
from tracer.tests.test_public_api_viewer_write import (
    _demote,
    _mint,
    _person,
    project,  # noqa: F401
    viewer,  # noqa: F401
)
from tracer.tests.test_public_exports_api import _sibling

BASE = "/tracer/public/v1/projects"
VERBS = ("enable", "disable")

WEBHOOK_URL = "https://hooks.example.test/in/rule-sink-path-7731"
WEBHOOK_SECRET = "sealed-signing-secret-value-5519"
HIDDEN = (WEBHOOK_URL, WEBHOOK_SECRET, "rule-sink-path-7731", "hooks.example.test")

RULE_FIELDS = {
    "id",
    "name",
    "destination",
    "queue_id",
    "dataset_id",
    "conditions",
    "sampling_rate",
    "source_type",
    "enabled",
    "trigger_frequency",
    "column_span_mapping",
    "created_at",
}

DATASET_REFUSAL = (
    "Choose an accessible project and dataset in this workspace and map its "
    "columns to span input/output."
)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def open_entitlements():
    """The optional quota policy allows every rule unless a test says not."""
    with mock.patch(
        "model_hub.utils.annotation_queue_helpers.automation_rule_entitlement_check",
        return_value=None,
    ) as patched:
        yield patched


# ---------------------------------------------------------------------------
# rules, keys and requests
# ---------------------------------------------------------------------------


def _scope(project):  # noqa: F811
    return {"filter": [], "scope": {"project_id": str(project.id)}}


def _queue(project, name="Review queue"):  # noqa: F811
    return AnnotationQueue.no_workspace_objects.create(
        name=f"{name} {uuid.uuid4().hex[:8]}",
        organization=project.organization,
        workspace=project.workspace,
        project=project,
        auto_assign=False,
    )


def _dataset(project, name="Sink"):  # noqa: F811
    dataset = Dataset.no_workspace_objects.create(
        name=f"{name} {uuid.uuid4().hex[:8]}",
        organization=project.organization,
        workspace=project.workspace,
    )
    column = Column.no_workspace_objects.create(
        name="input", dataset=dataset, data_type="text", source="OTHERS"
    )
    return dataset, column


def _queue_rule(project, user, queue=None, **fields):  # noqa: F811
    values = {
        "name": "Errors to review",
        "destination": "queue",
        "queue": queue or _queue(project),
        "project": project,
        "organization": project.organization,
        "created_by": user,
        "source_type": "trace",
        "conditions": _scope(project),
        "sampling_rate": 25,
        "trigger_frequency": "hourly",
    }
    values.update(fields)
    return AutomationRule.no_workspace_objects.create(**values)


def _dataset_rule(project, user, sink=None, **fields):  # noqa: F811
    dataset, column = sink or _dataset(project)
    values = {
        "name": "Spans to dataset",
        "destination": "dataset",
        "dataset": dataset,
        "project": project,
        "organization": project.organization,
        "created_by": user,
        "source_type": "observation_span",
        "conditions": _scope(project),
        "sampling_rate": 50,
        "trigger_frequency": "daily",
        "column_span_mapping": [{"column_id": str(column.pk), "span_field": "input"}],
    }
    values.update(fields)
    return AutomationRule.no_workspace_objects.create(**values)


def _webhook_rule(project, user, **fields):  # noqa: F811
    values = {
        "name": "Traces to hook",
        "destination": "webhook",
        "webhook_url": WEBHOOK_URL,
        "webhook_secret": WEBHOOK_SECRET,
        "action_config": {"include_io": True, "rate_limit_per_hour": 60},
        "project": project,
        "organization": project.organization,
        "created_by": user,
        "source_type": "trace",
        "conditions": _scope(project),
        "trigger_frequency": "hourly",
    }
    values.update(fields)
    return AutomationRule.no_workspace_objects.create(**values)


def _stored(rule):
    return AutomationRule.all_objects.get(pk=rule.pk)


def _url(project, rule_id=None, verb=None):  # noqa: F811
    url = f"{BASE}/{project.id}/automation-rules/"
    if rule_id is not None:
        url += f"{rule_id}/"
    if verb:
        url += f"{verb}/"
    return url


def _list(client, project, **query):  # noqa: F811
    return client.get(_url(project), query)


def _read(client, project, rule):  # noqa: F811
    return client.get(_url(project, rule.id))


def _act(client, project, rule, verb, body=None):  # noqa: F811
    return client.post(_url(project, rule.id, verb), body or {}, format="json")


def _act_on_id(client, project, rule_id, verb, body=None):  # noqa: F811
    return client.post(_url(project, rule_id, verb), body or {}, format="json")


@pytest.fixture
def admin_key(user, organization, workspace):
    return _mint(user, organization, workspace)


@pytest.fixture
def read_key(user, organization, workspace):
    return _mint(user, organization, workspace, scope="observe:read")


@pytest.fixture
def member(organization, workspace):
    return _person(organization, workspace, Level.MEMBER, Level.WORKSPACE_MEMBER)


@pytest.fixture
def member_key(member, organization, workspace):
    return _mint(member, organization, workspace)


@pytest.fixture
def viewer_key(viewer, organization, workspace):  # noqa: F811
    return _mint(viewer, organization, workspace)


def _foreign_org_project():
    from accounts.models.organization import Organization
    from accounts.models.user import User

    stranger_org = Organization.objects.create(name=f"Other {uuid.uuid4().hex[:6]}")
    owner = User.objects.create_user(
        email=f"rule-other-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Other Owner",
        organization=stranger_org,
    )
    stranger_ws = Workspace.objects.create(
        name="Other ws", organization=stranger_org, created_by=owner
    )
    return _sibling(stranger_org, stranger_ws, "Foreign"), owner


# ---------------------------------------------------------------------------
# list and read
# ---------------------------------------------------------------------------


class TestRead:
    def test_read_key_lists_rules_newest_first_with_exact_fields(
        self,
        read_key,
        project,  # noqa: F811
        user,
    ):
        queue = _queue(project)
        dataset, column = _dataset(project)
        by_queue = _queue_rule(project, user, queue=queue)
        by_dataset = _dataset_rule(project, user, sink=(dataset, column))
        by_hook = _webhook_rule(project, user)

        response = _list(read_key.client, project)

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert set(body) == {"data", "next_cursor", "has_more"}
        assert body["has_more"] is False
        assert body["next_cursor"] is None
        rows = body["data"]
        assert [row["id"] for row in rows] == [
            str(by_hook.id),
            str(by_dataset.id),
            str(by_queue.id),
        ]
        for row in rows:
            assert set(row) == RULE_FIELDS
        hook, to_dataset, to_queue = rows
        assert to_queue["destination"] == "queue"
        assert to_queue["queue_id"] == str(queue.id)
        assert to_queue["dataset_id"] is None
        assert to_queue["sampling_rate"] == 25
        assert to_queue["source_type"] == "trace"
        assert to_queue["trigger_frequency"] == "hourly"
        assert to_queue["enabled"] is True
        assert to_queue["conditions"] == _scope(project)
        assert to_queue["column_span_mapping"] == []
        assert to_dataset["destination"] == "dataset"
        assert to_dataset["dataset_id"] == str(dataset.id)
        assert to_dataset["queue_id"] is None
        assert to_dataset["column_span_mapping"] == [
            {"column_id": str(column.pk), "span_field": "input"}
        ]
        assert hook["destination"] == "webhook"
        assert hook["queue_id"] is None
        assert hook["dataset_id"] is None

    def test_read_key_reads_one_rule(
        self,
        read_key,
        project,  # noqa: F811
        user,
    ):
        dataset, column = _dataset(project)
        rule = _dataset_rule(project, user, sink=(dataset, column), enabled=False)

        response = _read(read_key.client, project, rule)

        assert response.status_code == status.HTTP_200_OK, response.content
        data = response.json()["data"]
        assert set(data) == RULE_FIELDS
        assert data["id"] == str(rule.id)
        assert data["name"] == "Spans to dataset"
        assert data["destination"] == "dataset"
        assert data["dataset_id"] == str(dataset.id)
        assert data["enabled"] is False
        assert data["sampling_rate"] == 50
        assert data["source_type"] == "observation_span"
        assert data["trigger_frequency"] == "daily"
        assert data["created_at"]

    def test_webhook_url_and_secret_never_appear_in_any_response(
        self,
        admin_key,
        project,  # noqa: F811
        user,
    ):
        hook = _webhook_rule(project, user)
        responses = [
            _list(admin_key.client, project),
            _read(admin_key.client, project, hook),
            _act(admin_key.client, project, hook, "disable"),
            _act(admin_key.client, project, hook, "enable"),
            _act(admin_key.client, project, hook, "disable"),
            _act(admin_key.client, project, hook, "disable"),
            _list(admin_key.client, project, limit=1),
        ]

        assert responses[0].status_code == status.HTTP_200_OK, responses[0].content
        assert responses[1].status_code == status.HTTP_200_OK, responses[1].content
        assert responses[2].status_code == status.HTTP_200_OK, responses[2].content
        read = responses[1].json()["data"]
        assert read["destination"] == "webhook"
        assert "webhook_url" not in read
        assert "webhook_secret" not in read
        assert "action_config" not in read
        for response in responses:
            text = response.content.decode()
            for value in HIDDEN:
                assert value not in text, (response.status_code, value)
            assert "webhook_url" not in text
            assert "webhook_secret" not in text
            assert "has_webhook_secret" not in text

    def test_list_pages_with_a_signed_cursor(
        self,
        read_key,
        project,  # noqa: F811
        user,
    ):
        made = [_queue_rule(project, user, name=f"Rule {n}") for n in range(3)]

        seen, cursor, pages = [], None, 0
        while True:
            query = {"limit": 1}
            if cursor:
                query["cursor"] = cursor
            response = _list(read_key.client, project, **query)
            assert response.status_code == status.HTTP_200_OK, response.content
            body = response.json()
            seen.extend(row["id"] for row in body["data"])
            pages += 1
            cursor = body["next_cursor"]
            if not body["has_more"]:
                assert cursor is None
                break
            assert cursor

        assert pages == 3
        assert seen == [str(rule.id) for rule in reversed(made)]

    def test_tampered_cursor_is_refused(
        self,
        read_key,
        project,  # noqa: F811
        user,
    ):
        for n in range(2):
            _queue_rule(project, user, name=f"Rule {n}")
        first = _list(read_key.client, project, limit=1)
        assert first.status_code == status.HTTP_200_OK, first.content
        cursor = first.json()["next_cursor"]
        assert cursor
        assert _list(read_key.client, project, limit=1, cursor=cursor).status_code == (
            status.HTTP_200_OK
        )
        middle = len(cursor) // 2
        flipped = "A" if cursor[middle] != "A" else "B"
        tampered = cursor[:middle] + flipped + cursor[middle + 1 :]

        response = _list(read_key.client, project, limit=1, cursor=tampered)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert _list(read_key.client, project, limit=2, cursor=cursor).status_code == (
            status.HTTP_400_BAD_REQUEST
        )

    def test_cursor_of_another_key_is_refused(
        self,
        read_key,
        admin_key,
        project,  # noqa: F811
        user,
    ):
        for n in range(2):
            _queue_rule(project, user, name=f"Rule {n}")
        cursor = _list(read_key.client, project, limit=1).json()["next_cursor"]
        assert cursor
        own = _list(admin_key.client, project, limit=1)
        assert own.status_code == status.HTTP_200_OK, own.content

        response = _list(admin_key.client, project, limit=1, cursor=cursor)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content

    def test_unknown_query_fields_are_rejected(
        self,
        read_key,
        project,  # noqa: F811
    ):
        assert _list(read_key.client, project).status_code == status.HTTP_200_OK
        response = _list(read_key.client, project, destination="queue")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content

    def test_deleted_rule_is_404_like_a_missing_one(
        self,
        admin_key,
        project,  # noqa: F811
        user,
    ):
        live = _queue_rule(project, user)
        gone = _queue_rule(project, user, deleted=True, enabled=False)
        assert _read(admin_key.client, project, live).status_code == 200

        missing_id = uuid.uuid4()
        missing = admin_key.client.get(_url(project, missing_id))
        assert missing.status_code == status.HTTP_404_NOT_FOUND
        assert _read(admin_key.client, project, gone).content == missing.content
        for verb in VERBS:
            own = _act(admin_key.client, project, live, verb)
            assert own.status_code == status.HTTP_200_OK, own.content
            refused = _act(admin_key.client, project, gone, verb)
            absent = _act_on_id(admin_key.client, project, missing_id, verb)
            assert refused.status_code == status.HTTP_404_NOT_FOUND
            assert refused.content == absent.content
        ids = [row["id"] for row in _list(admin_key.client, project).json()["data"]]
        assert ids == [str(live.id)]
        assert _stored(gone).enabled is False

    def test_other_projects_rule_is_404(
        self,
        admin_key,
        project,  # noqa: F811
        user,
        organization,
        workspace,
    ):
        own = _queue_rule(project, user)
        other = _sibling(organization, workspace)
        foreign = _queue_rule(other, user, enabled=False)
        missing_id = uuid.uuid4()

        assert _read(admin_key.client, project, own).status_code == 200
        assert _read(admin_key.client, other, foreign).status_code == 200
        crossed = _read(admin_key.client, project, foreign)
        missing = admin_key.client.get(_url(project, missing_id))
        assert crossed.status_code == status.HTTP_404_NOT_FOUND
        assert crossed.content == missing.content
        for verb in VERBS:
            served = _act(admin_key.client, project, own, verb)
            assert served.status_code == status.HTTP_200_OK, served.content
            refused = _act(admin_key.client, project, foreign, verb)
            absent = _act_on_id(admin_key.client, project, missing_id, verb)
            assert refused.status_code == status.HTTP_404_NOT_FOUND
            assert refused.content == absent.content
        assert _stored(foreign).enabled is False
        ids = [row["id"] for row in _list(admin_key.client, project).json()["data"]]
        assert ids == [str(own.id)]

    def test_key_of_a_second_workspace_is_404_on_this_projects_rule(
        self,
        project,  # noqa: F811
        organization,
        user,
    ):
        second = Workspace.no_workspace_objects.create(
            name=f"Second {uuid.uuid4().hex[:8]}",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        person = _person(organization, second, Level.MEMBER, Level.WORKSPACE_ADMIN)
        key = _mint(person, organization, second, workspace_id=str(second.id))
        theirs = _sibling(organization, second)
        their_rule = _dataset_rule(theirs, user, enabled=False)
        assert _read(key.client, theirs, their_rule).status_code == 200
        served = _act(key.client, theirs, their_rule, "enable")
        assert served.status_code == status.HTTP_200_OK, served.content
        rule = _dataset_rule(project, user, enabled=False)
        missing = key.client.get(f"{BASE}/{uuid.uuid4()}/automation-rules/")

        for response in (
            _list(key.client, project),
            _read(key.client, project, rule),
            _act(key.client, project, rule, "enable"),
            _act(key.client, project, rule, "disable"),
        ):
            assert response.status_code == status.HTTP_404_NOT_FOUND
            assert response.json() == missing.json()
        assert _stored(rule).enabled is False

    def test_other_organizations_project_and_rule_are_404(
        self,
        admin_key,
        project,  # noqa: F811
        user,
    ):
        foreign, owner = _foreign_org_project()
        theirs = _queue_rule(foreign, owner, enabled=False)
        mine = _queue_rule(project, user, enabled=False)
        assert _read(admin_key.client, project, mine).status_code == 200
        served = _act(admin_key.client, project, mine, "enable")
        assert served.status_code == status.HTTP_200_OK, served.content
        missing = admin_key.client.get(f"{BASE}/{uuid.uuid4()}/automation-rules/")
        assert missing.status_code == status.HTTP_404_NOT_FOUND

        for response in (
            _list(admin_key.client, foreign),
            _read(admin_key.client, foreign, theirs),
            _act(admin_key.client, foreign, theirs, "enable"),
            _act(admin_key.client, foreign, theirs, "disable"),
            _read(admin_key.client, project, theirs),
            _act(admin_key.client, project, theirs, "enable"),
        ):
            assert response.status_code == status.HTTP_404_NOT_FOUND
            assert response.json()["code"] == "not_found"
        assert _read(admin_key.client, foreign, theirs).json() == missing.json()
        assert _stored(theirs).enabled is False

    def test_create_update_and_delete_are_not_allowed(
        self,
        admin_key,
        project,  # noqa: F811
        user,
    ):
        rule = _queue_rule(project, user)
        assert _read(admin_key.client, project, rule).status_code == 200
        body = {"name": "Renamed", "enabled": False}

        responses = (
            admin_key.client.post(_url(project), body, format="json"),
            admin_key.client.put(_url(project, rule.id), body, format="json"),
            admin_key.client.patch(_url(project, rule.id), body, format="json"),
            admin_key.client.delete(_url(project, rule.id)),
        )

        for response in responses:
            assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED
        stored = _stored(rule)
        assert (stored.name, stored.enabled, stored.deleted) == (
            "Errors to review",
            True,
            False,
        )
        assert AutomationRule.no_workspace_objects.filter(project=project).count() == 1


# ---------------------------------------------------------------------------
# enable and disable
# ---------------------------------------------------------------------------


class TestSwitch:
    @pytest.mark.parametrize("kind", ["queue", "dataset"])
    def test_admin_key_disables_and_enables(
        self,
        admin_key,
        project,  # noqa: F811
        user,
        kind,
    ):
        rule = (_queue_rule if kind == "queue" else _dataset_rule)(project, user)

        off = _act(admin_key.client, project, rule, "disable")
        assert off.status_code == status.HTTP_200_OK, off.content
        assert off.json()["data"]["enabled"] is False
        assert set(off.json()["data"]) == RULE_FIELDS
        assert _stored(rule).enabled is False

        on = _act(admin_key.client, project, rule, "enable")
        assert on.status_code == status.HTTP_200_OK, on.content
        assert on.json()["data"]["enabled"] is True
        assert _stored(rule).enabled is True

    def test_enable_writes_only_the_switch(
        self,
        admin_key,
        project,  # noqa: F811
        user,
    ):
        rule = _queue_rule(project, user, enabled=False)
        before = _stored(rule)

        response = _act(admin_key.client, project, rule, "enable")

        assert response.status_code == status.HTTP_200_OK, response.content
        after = _stored(rule)
        assert after.enabled is True
        for field in (
            "name",
            "conditions",
            "sampling_rate",
            "trigger_frequency",
            "source_type",
            "queue_id",
            "dataset_id",
            "column_span_mapping",
            "trigger_count",
            "last_triggered_at",
        ):
            assert getattr(after, field) == getattr(before, field), field

    @pytest.mark.parametrize("verb", VERBS)
    def test_a_no_op_answers_200_unchanged(
        self,
        admin_key,
        project,  # noqa: F811
        user,
        verb,
    ):
        rule = _queue_rule(project, user, enabled=verb == "enable")
        before = _stored(rule).updated_at

        response = _act(admin_key.client, project, rule, verb)

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["data"]["enabled"] is (verb == "enable")
        assert _stored(rule).updated_at == before

    @pytest.mark.parametrize("verb", VERBS)
    def test_read_key_is_403(
        self,
        read_key,
        admin_key,
        project,  # noqa: F811
        user,
        verb,
    ):
        rule = _queue_rule(project, user, enabled=verb == "enable")
        assert _read(read_key.client, project, rule).status_code == 200
        served = _act(admin_key.client, project, rule, verb)
        assert served.status_code == status.HTTP_200_OK, served.content
        state = _stored(rule).enabled
        flipped = not state
        AutomationRule.no_workspace_objects.filter(pk=rule.pk).update(enabled=flipped)

        response = _act(read_key.client, project, rule, verb)

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert _stored(rule).enabled is flipped

    @pytest.mark.parametrize("verb", VERBS)
    def test_viewer_key_is_403(
        self,
        viewer_key,
        admin_key,
        project,  # noqa: F811
        user,
        verb,
    ):
        rule = _dataset_rule(project, user, enabled=verb == "disable")
        assert _read(admin_key.client, project, rule).status_code == 200
        # Reads need workspace write access too, as in the app.
        assert _read(viewer_key.client, project, rule).status_code == 403
        assert _list(viewer_key.client, project).status_code == 403

        response = _act(viewer_key.client, project, rule, verb)

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert _stored(rule).enabled is (verb == "disable")
        served = _act(admin_key.client, project, rule, verb)
        assert served.status_code == status.HTTP_200_OK, served.content

    def test_demoted_member_key_is_403(
        self,
        member,
        member_key,
        project,  # noqa: F811
        user,
        organization,
    ):
        rule = _dataset_rule(project, user)
        served = _act(member_key.client, project, rule, "disable")
        assert served.status_code == status.HTTP_200_OK, served.content
        assert _stored(rule).enabled is False

        _demote(user, organization, member, Level.VIEWER)

        response = _act(member_key.client, project, rule, "enable")
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert _stored(rule).enabled is False

    def test_member_needs_a_queue_manager_role_for_a_queue_rule(
        self,
        member,
        member_key,
        project,  # noqa: F811
        user,
    ):
        # The app's rule: a workspace writer changes project rules, and only a
        # queue manager changes a rule attached to a queue.
        by_dataset = _dataset_rule(project, user)
        served = _act(member_key.client, project, by_dataset, "disable")
        assert served.status_code == status.HTTP_200_OK, served.content
        queue = _queue(project)
        by_queue = _queue_rule(project, user, queue=queue)

        refused = _act(member_key.client, project, by_queue, "disable")
        assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.content
        assert _stored(by_queue).enabled is True

        role = AnnotatorRole.MANAGER.value
        AnnotationQueueAnnotator.objects.create(
            queue=queue, user=member, role=role, roles=[role]
        )
        allowed = _act(member_key.client, project, by_queue, "disable")
        assert allowed.status_code == status.HTTP_200_OK, allowed.content
        assert _stored(by_queue).enabled is False

    def test_checks_run_project_then_body_then_rule_then_role(
        self,
        member_key,
        project,  # noqa: F811
        user,
    ):
        # A Member writes to the workspace but does not manage this rule's
        # queue, so the route's own role check is what refuses it.
        own = _dataset_rule(project, user)
        served = _act(member_key.client, project, own, "disable")
        assert served.status_code == status.HTTP_200_OK, served.content
        rule = _queue_rule(project, user)
        missing_id = uuid.uuid4()
        bad = {"enabled": False}
        unknown_project = SimpleNamespace(id=uuid.uuid4())

        # An unknown project answers 404 whatever the body says.
        response = _act_on_id(
            member_key.client, unknown_project, rule.id, "disable", bad
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
        # A bad body answers 400 before the rule is looked up.
        response = _act_on_id(member_key.client, project, missing_id, "disable", bad)
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        # A missing rule answers 404 before the role is checked.
        response = _act_on_id(member_key.client, project, missing_id, "disable")
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
        # Only a rule that is there tells the caller its role is short.
        response = _act(member_key.client, project, rule, "disable")
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert _stored(rule).enabled is True

    @pytest.mark.parametrize("verb", VERBS)
    def test_unknown_body_fields_are_rejected(
        self,
        admin_key,
        project,  # noqa: F811
        user,
        verb,
    ):
        rule = _queue_rule(project, user, enabled=verb == "disable")
        before = _stored(rule).updated_at

        response = _act(admin_key.client, project, rule, verb, {"sampling_rate": 1})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        stored = _stored(rule)
        assert stored.enabled is (verb == "disable")
        assert stored.sampling_rate == 25
        assert stored.updated_at == before
        served = _act(admin_key.client, project, rule, verb)
        assert served.status_code == status.HTTP_200_OK, served.content


class TestEnableValidation:
    def test_enable_is_refused_when_the_queue_was_deleted(
        self,
        admin_key,
        project,  # noqa: F811
        user,
    ):
        live = _queue_rule(project, user, enabled=False)
        served = _act(admin_key.client, project, live, "enable")
        assert served.status_code == status.HTTP_200_OK, served.content
        queue = _queue(project)
        rule = _queue_rule(project, user, queue=queue, enabled=False)
        AnnotationQueue.all_objects.filter(pk=queue.pk).update(deleted=True)
        before = _stored(rule).updated_at

        response = _act(admin_key.client, project, rule, "enable")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert AUTOMATION_RULE_SCOPE_ERROR in response.content.decode()
        stored = _stored(rule)
        assert stored.enabled is False
        assert stored.updated_at == before

    def test_enable_is_refused_when_the_dataset_was_deleted(
        self,
        admin_key,
        project,  # noqa: F811
        user,
    ):
        live = _dataset_rule(project, user, enabled=False)
        served = _act(admin_key.client, project, live, "enable")
        assert served.status_code == status.HTTP_200_OK, served.content
        dataset, column = _dataset(project)
        rule = _dataset_rule(project, user, sink=(dataset, column), enabled=False)
        Dataset.all_objects.filter(pk=dataset.pk).update(deleted=True)
        before = _stored(rule).updated_at

        response = _act(admin_key.client, project, rule, "enable")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert DATASET_REFUSAL in response.content.decode()
        stored = _stored(rule)
        assert stored.enabled is False
        assert stored.updated_at == before

    def test_enable_of_an_enabled_rule_with_a_deleted_queue_is_400(
        self,
        admin_key,
        project,  # noqa: F811
        user,
    ):
        queue = _queue(project)
        rule = _queue_rule(project, user, queue=queue)
        assert _act(admin_key.client, project, rule, "enable").status_code == 200
        AnnotationQueue.all_objects.filter(pk=queue.pk).update(deleted=True)

        response = _act(admin_key.client, project, rule, "enable")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert _stored(rule).enabled is True

    @pytest.mark.parametrize("kind", ["queue", "dataset"])
    def test_disable_is_never_blocked_by_a_deleted_destination(
        self,
        admin_key,
        project,  # noqa: F811
        user,
        kind,
    ):
        if kind == "queue":
            queue = _queue(project)
            rule = _queue_rule(project, user, queue=queue)
            AnnotationQueue.all_objects.filter(pk=queue.pk).update(deleted=True)
        else:
            dataset, column = _dataset(project)
            rule = _dataset_rule(project, user, sink=(dataset, column))
            Dataset.all_objects.filter(pk=dataset.pk).update(deleted=True)

        response = _act(admin_key.client, project, rule, "disable")

        assert response.status_code == status.HTTP_200_OK, response.content
        assert _stored(rule).enabled is False

    def test_enable_is_refused_by_the_rule_entitlement_check(
        self,
        admin_key,
        project,  # noqa: F811
        user,
        open_entitlements,
    ):
        live = _queue_rule(project, user, enabled=False)
        served = _act(admin_key.client, project, live, "enable")
        assert served.status_code == status.HTTP_200_OK, served.content
        rule = _queue_rule(project, user, enabled=False)
        reason = "Automation rule limit reached for this plan tier."
        open_entitlements.return_value = SimpleNamespace(allowed=False, reason=reason)

        response = _act(admin_key.client, project, rule, "enable")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert reason in response.content.decode()
        assert _stored(rule).enabled is False
        assert open_entitlements.called
        off = _act(admin_key.client, project, live, "disable")
        assert off.status_code == status.HTTP_200_OK, off.content


# ---------------------------------------------------------------------------
# rate limits
# ---------------------------------------------------------------------------


class TestThrottle:
    def test_switches_have_their_own_rate_limit(
        self,
        admin_key,
        project,  # noqa: F811
        user,
        settings,
    ):
        settings.TRACER_PUBLIC_AUTOMATION_RULE_WRITE_KEY_THROTTLE_RATE = "1/min"
        rule = _queue_rule(project, user)

        first = _act(admin_key.client, project, rule, "disable")
        second = _act(admin_key.client, project, rule, "enable")

        assert first.status_code == status.HTTP_200_OK, first.content
        assert second.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert _stored(rule).enabled is False

    def test_reads_do_not_spend_the_switch_budget(
        self,
        admin_key,
        project,  # noqa: F811
        user,
        settings,
    ):
        settings.TRACER_PUBLIC_AUTOMATION_RULE_WRITE_KEY_THROTTLE_RATE = "1/min"
        settings.TRACER_PUBLIC_AUTOMATION_RULE_WRITE_ORG_THROTTLE_RATE = "1/min"
        rule = _queue_rule(project, user)

        statuses = (
            _list(admin_key.client, project).status_code,
            _read(admin_key.client, project, rule).status_code,
            _act(admin_key.client, project, rule, "disable").status_code,
        )

        assert statuses == (200, 200, 200)

    def test_throttle_classes_are_wired(self):
        from tracer.views import public_automation_rules as views
        from tracer.views import public_query

        for view in (
            views.PublicAutomationRuleEnableView,
            views.PublicAutomationRuleDisableView,
        ):
            (throttle,) = view.throttle_classes
            assert throttle.scope_name not in (
                public_query.THROTTLE_SCOPE,
                public_query.DELETE_THROTTLE_SCOPE,
                public_query.EXPORT_THROTTLE_SCOPE,
            )
            assert throttle.org_rate == (
                "TRACER_PUBLIC_AUTOMATION_RULE_WRITE_ORG_THROTTLE_RATE",
                "60/min",
            )
            assert throttle.key_rate == (
                "TRACER_PUBLIC_AUTOMATION_RULE_WRITE_KEY_THROTTLE_RATE",
                "30/min",
            )
            assert public_query.PublicApiWriteScope in view.permission_classes
        for view in (
            views.PublicAutomationRuleListView,
            views.PublicAutomationRuleDetailView,
        ):
            assert view.throttle_classes == [public_query.PublicQueryThrottle]

    def test_env_reference_documents_the_switch_budget(self):
        from pathlib import Path

        reference = (
            Path(__file__).resolve().parents[3] / "deploy" / "env-reference.toml"
        ).read_text()
        assert (
            'keys = ["TRACER_PUBLIC_AUTOMATION_RULE_WRITE_ORG_THROTTLE_RATE", '
            '"TRACER_PUBLIC_AUTOMATION_RULE_WRITE_KEY_THROTTLE_RATE"]'
        ) in reference


def test_strict_routes_list_the_switches():
    from pathlib import Path

    routes = (
        Path(__file__).resolve().parents[3]
        / "frontend"
        / "src"
        / "api"
        / "contracts"
        / "strictRoutes.generated.js"
    ).read_text()
    for verb in VERBS:
        path = f"/tracer/public/v1/projects/{{project_id}}/automation-rules/{{rule_id}}/{verb}/"
        assert json.dumps(path) in routes
