from functools import partial
from types import SimpleNamespace

import pytest
from django.contrib import admin
from django.contrib.admin.utils import get_deleted_objects
from django.db import connection
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse

from model_hub.models.prompt_label import (
    PromptLabel,
    PromptLabelEvent,
    PromptLabelEventAction,
    PromptLabelEventActorKind,
)
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.services.prompt_label import (
    assign_labels_to_version,
    label_event_actor_kind,
)

ADD, MOVE, REMOVE = "add", "move", "remove"
LABELS = "/model-hub/prompt-labels"


@pytest.fixture
def versions(organization, workspace):
    template = PromptTemplate.no_workspace_objects.create(
        name="Label history", organization=organization, workspace=workspace
    )
    create = PromptVersion.no_workspace_objects.create
    v1 = create(original_template=template, template_version="v1")
    v2 = create(original_template=template, template_version="v2")
    return template, v1, v2


@pytest.fixture
def production(db):
    PromptLabel.create_default_system_labels()
    return PromptLabel.no_workspace_objects.get(
        name="Production", organization__isnull=True, type="system"
    )


def _events(template):
    rows = PromptLabelEvent.objects.filter(version__original_template=template)
    rows = rows.order_by("action", "version__template_version")
    names = ("label__name", "moved_from__template_version", "actor_id")
    return list(rows.values_list("action", "version__template_version", *names))


@pytest.mark.django_db
@pytest.mark.parametrize(
    "holder, action, moved_from", [(None, ADD, None), ("v1", MOVE, "v1")]
)
def test_assign_by_id_records_add_or_move_once(
    auth_client, user, versions, production, holder, action, moved_from
):
    template, v1, _ = versions
    if holder:
        v1.labels.add(production)
    url = f"{LABELS}/{template.id}/{production.id}/assign-label-by-id/"

    # The second call re-assigns the label where it already is: no event.
    for _ in range(2):
        response = auth_client.post(url, {"version": "v2"}, format="json")
        assert response.status_code == 200

    assert _events(template) == [(action, "v2", "Production", moved_from, user.id)]


@pytest.mark.django_db
def test_remove_records_an_event_only_when_a_label_was_removed(
    auth_client, user, versions, production
):
    template, v1, _ = versions
    v1.labels.add(production)
    payload = {"label_id": str(production.id), "version_id": str(v1.id)}

    for _ in range(2):
        response = auth_client.post(f"{LABELS}/remove/", payload, format="json")
        assert response.status_code == 200

    assert _events(template) == [(REMOVE, "v1", "Production", None, user.id)]


@pytest.mark.django_db
def test_assign_multiple_records_move_and_remove_and_skips_repeat(
    organization, workspace, user, versions, production
):
    template, v1, v2 = versions
    canary = PromptLabel.no_workspace_objects.create(
        name="Canary", organization=organization, workspace=workspace, type="custom"
    )
    v1.labels.add(production)
    v2.labels.add(canary)

    # v2 takes Production from v1 and drops Canary; the repeat changes nothing.
    for _ in range(2):
        assign_labels_to_version(str(v2.id), [str(production.id)], user, workspace)

    assert _events(template) == [
        (MOVE, "v2", "Production", "v1", user.id),
        (REMOVE, "v2", "Canary", None, user.id),
    ]


@pytest.mark.django_db
def test_label_events_are_append_only(user, versions, production):
    event = PromptLabelEvent.objects.create(
        version=versions[1], label=production, action=ADD, actor=user
    )
    rows = PromptLabelEvent.objects.filter(pk=event.pk)
    update = partial(rows.update, action=PromptLabelEventAction.REMOVE)

    for write in (event.save, event.delete, update, rows.delete):
        with pytest.raises(TypeError, match="append-only"):
            write()

    assert rows.get().action == ADD


@pytest.mark.django_db
def test_deleting_a_version_cascades_to_its_events(user, versions, production):
    template, v1, v2 = versions
    create = PromptLabelEvent.objects.create
    create(version=v1, label=production, action=ADD, actor=user)
    create(version=v2, label=production, action=MOVE, moved_from=v1, actor=user)

    # A hard delete (the model's own delete() is soft) of v1 removes its event
    # and clears moved_from on v2's, past the append-only guards.
    PromptVersion.no_workspace_objects.filter(pk=v1.pk).delete()

    assert _events(template) == [(MOVE, "v2", "Production", None, user.id)]
    # Read the stored columns without joins: neither column has a database
    # constraint, so a joined read would hide a row the delete left behind.
    stored = PromptLabelEvent.objects.values_list(
        "action", "version_id", "moved_from_id"
    )
    assert list(stored) == [(MOVE, v2.id, None)]


@pytest.mark.django_db
def test_event_admin_refuses_its_own_deletes_but_not_parent_cascades(
    organization, workspace, user, versions
):
    label = PromptLabel.no_workspace_objects.create(
        name="Canary", organization=organization, workspace=workspace, type="custom"
    )
    event = PromptLabelEvent.objects.create(
        version=versions[1], label=label, action=ADD, actor=user
    )
    user.is_superuser = True

    def admin_request(url_name, *args):
        request = RequestFactory().post(reverse(f"admin:{url_name}", args=args))
        request.user = user
        request.resolver_match = resolve(request.path)
        return request

    label_delete = admin_request("model_hub_promptlabel_delete", label.pk)
    _, _, perms_needed, _ = get_deleted_objects([label], label_delete, admin.site)
    # PromptLabelAdmin itself refuses admin deletes; PromptLabelEventAdmin does not
    # block parent-cascade permission checks.
    assert perms_needed == {"prompt label"}

    event_admin = admin.site._registry[PromptLabelEvent]
    assert event_admin.has_delete_permission(label_delete, event) is True
    own_pages = [
        admin_request("model_hub_promptlabelevent_changelist"),
        admin_request("model_hub_promptlabelevent_delete", event.pk),
    ]
    assert [event_admin.has_delete_permission(r) for r in own_pages] == [False] * 2


@pytest.mark.django_db
@pytest.mark.parametrize("path", ["assign-label-by-id", "remove"])
def test_single_label_paths_lock_the_template_row(
    auth_client, versions, production, path
):
    template, v1, _ = versions
    v1.labels.add(production)
    if path == "remove":
        url = f"{LABELS}/remove/"
        payload = {"label_id": str(production.id), "version_id": str(v1.id)}
    else:
        url = f"{LABELS}/{template.id}/{production.id}/assign-label-by-id/"
        payload = {"version": "v2"}

    with CaptureQueriesContext(connection) as captured:
        response = auth_client.post(url, payload, format="json")

    assert response.status_code == 200
    lock = 'FOR UPDATE OF "model_hub_prompttemplate"'
    assert any(lock in query["sql"] for query in captured.captured_queries)


@pytest.mark.parametrize(
    ("name", "on_delete"), [("version", "CASCADE"), ("moved_from", "SET_NULL")]
)
def test_version_columns_have_no_database_constraint(name, on_delete):
    # A constraint check would lock the version at commit; see the model.
    field = PromptLabelEvent._meta.get_field(name)
    assert field.db_constraint is False
    assert field.remote_field.on_delete.__name__ == on_delete


def test_label_event_actor_kind_marks_system_keys_only():
    def kind(key_type):
        request = SimpleNamespace(org_api_key=SimpleNamespace(type=key_type))
        return label_event_actor_kind(request)

    assert kind("system") == PromptLabelEventActorKind.SYSTEM_KEY
    assert kind("user") == PromptLabelEventActorKind.USER
    assert label_event_actor_kind(SimpleNamespace()) == PromptLabelEventActorKind.USER


@pytest.mark.django_db
def test_system_key_changes_record_no_actor(
    auth_client, monkeypatch, versions, production
):
    template, _, v2 = versions
    monkeypatch.setattr(
        "model_hub.views.prompt_labels.label_event_actor_kind",
        lambda request: PromptLabelEventActorKind.SYSTEM_KEY,
    )
    label_id = str(production.id)
    calls = [
        (f"{LABELS}/{template.id}/{label_id}/assign-label-by-id/", {"version": "v1"}),
        (
            f"{LABELS}/assign-multiple-labels/",
            {"template_version_id": str(v2.id), "label_ids": [label_id]},
        ),
        (f"{LABELS}/remove/", {"label_id": label_id, "version_id": str(v2.id)}),
    ]

    # Add to v1, move to v2, remove from v2: three events, none naming a user.
    for url, payload in calls:
        response = auth_client.post(url, payload, format="json")
        assert response.status_code == 200, response.content

    rows = PromptLabelEvent.objects.filter(version__original_template=template)
    system_key = PromptLabelEventActorKind.SYSTEM_KEY
    assert sorted(rows.values_list("action", "actor_id", "actor_kind")) == [
        (ADD, None, system_key),
        (MOVE, None, system_key),
        (REMOVE, None, system_key),
    ]
