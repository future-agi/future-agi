"""Postgres models for Topics: a project's settings, taxonomy versions,
topics, edits and review items.

PG-only: no ClickHouse is needed. Every check runs against real Postgres
constraints.
"""

import uuid

import pytest
from django.contrib import admin
from django.contrib.admin.utils import get_deleted_objects
from django.db import IntegrityError, transaction
from django.test import RequestFactory
from django.urls import resolve, reverse

from accounts.models import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tfc.middleware.workspace_context import set_workspace_context
from tracer.models.project import Project
from tracer.models.topics import (
    AppendOnly,
    CrossScopeLink,
    Topic,
    TopicConfig,
    TopicEdit,
    TopicReviewItem,
    TopicTaxonomyVersion,
)

pytestmark = [pytest.mark.unit, pytest.mark.django_db]

TOPICS_MODELS = [TopicConfig, TopicTaxonomyVersion, Topic, TopicEdit, TopicReviewItem]


def _edit(project, user, **fields):
    return TopicEdit.objects.create(
        project=project,
        lens="want",
        op="rename",
        payload={"topic": "t1", "from": "Billing", "to": "Refunds"},
        actor=user,
        **fields,
    )


def _project_in(organization, user, name, *, is_default=False):
    workspace = Workspace.no_workspace_objects.create(
        name=name,
        organization=organization,
        is_default=is_default,
        is_active=True,
        created_by=user,
    )
    return Project.no_workspace_objects.create(
        name=f"{name} project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _one_of_each(project, user):
    return {
        TopicConfig: TopicConfig.objects.create(project=project),
        TopicTaxonomyVersion: TopicTaxonomyVersion.objects.create(
            project=project, lens="want", version=1
        ),
        Topic: Topic.objects.create(project=project, lens="want", name="Refunds"),
        TopicEdit: _edit(project, user),
        TopicReviewItem: TopicReviewItem.objects.create(
            project=project, lens="want", proposed_name="Double charges"
        ),
    }


def _admin_request(user, url_name, *args):
    request = RequestFactory().get(reverse(f"admin:{url_name}", args=args))
    request.user = user
    request.resolver_match = resolve(request.path)
    return request


def test_a_new_config_is_off_and_reads_sessions_as_they_are(observe_project):
    config = TopicConfig.objects.create(project=observe_project)
    config.refresh_from_db()

    assert config.enabled is False
    assert config.status == "off"
    assert config.redact_pii is False
    assert config.readiness_s == 600
    assert config.coverage_rate == 1.0
    assert config.lenses == []
    assert config.last_swept_at is None
    assert observe_project.topic_config == config


def test_a_project_has_one_topic_config(observe_project):
    TopicConfig.objects.create(project=observe_project)

    with pytest.raises(IntegrityError), transaction.atomic():
        TopicConfig.objects.create(project=observe_project, enabled=True)
    assert TopicConfig._base_manager.filter(project=observe_project).count() == 1


@pytest.mark.parametrize("rate", [-0.1, 1.5])
def test_coverage_stays_between_none_and_all_sessions(observe_project, rate):
    with pytest.raises(IntegrityError), transaction.atomic():
        TopicConfig.objects.create(project=observe_project, coverage_rate=rate)


@pytest.mark.parametrize("rate", [0.0, 0.25, 1.0])
def test_coverage_at_or_inside_the_bounds_is_kept(observe_project, rate):
    config = TopicConfig.objects.create(project=observe_project, coverage_rate=rate)
    config.refresh_from_db()
    assert config.coverage_rate == rate


def test_a_merged_topic_needs_the_topic_it_went_into(observe_project):
    target = Topic.objects.create(project=observe_project, lens="want", name="Refunds")

    with pytest.raises(IntegrityError), transaction.atomic():
        Topic.objects.create(
            project=observe_project, lens="want", name="Refund", status="merged"
        )

    merged = Topic.objects.create(
        project=observe_project,
        lens="want",
        name="Refund",
        status="merged",
        merged_into=target,
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        Topic.objects.filter(id=merged.id).update(merged_into=None)
    assert list(target.merged_topics.all()) == [merged]


def test_a_new_topic_is_active_and_discovered(observe_project):
    topic = Topic.objects.create(project=observe_project, lens="want", name="Refunds")
    topic.refresh_from_db()

    assert topic.status == "active"
    assert topic.origin == "discovered"
    assert topic.human_locked is False
    assert topic.parent is None
    assert topic.merged_into is None


def test_a_sub_topic_keeps_its_parent(observe_project):
    parent = Topic.objects.create(project=observe_project, lens="want", name="Billing")
    child = Topic.objects.create(
        project=observe_project, lens="want", name="Refunds", parent=parent
    )

    child = Topic.objects.get(id=child.id)
    assert child.parent == parent
    assert list(parent.children.all()) == [child]

    # A soft delete of the parent leaves the link in place.
    parent.delete()
    child = Topic.objects.get(id=child.id)
    assert child.parent_id == parent.id
    assert Topic.all_objects.get(id=parent.id).deleted is True


def test_topic_links_stay_in_one_project_and_lens(observe_project, organization, user):
    other = _project_in(organization, user, "Other")
    billing = Topic.objects.create(project=observe_project, lens="want", name="Billing")
    other_project = Topic.objects.create(project=other, lens="want", name="Billing")
    other_lens = Topic.objects.create(
        project=observe_project, lens="feel", name="Billing"
    )

    for target in (other_project, other_lens):
        with pytest.raises(CrossScopeLink):
            Topic.objects.create(
                project=observe_project, lens="want", name="Refunds", parent=target
            )
        with pytest.raises(CrossScopeLink):
            Topic.objects.create(
                project=observe_project,
                lens="want",
                name="Refund",
                status="merged",
                merged_into=target,
            )
        with pytest.raises(CrossScopeLink):
            Topic.objects.filter(id=billing.id).update(parent=target)
        with pytest.raises(CrossScopeLink):
            Topic.objects.filter(id=billing.id).update(
                status="merged", merged_into=target.id
            )
        billing.parent = target
        with pytest.raises(CrossScopeLink):
            billing.save()
        billing.parent = None

    # A linked topic cannot move away from the topics it links to.
    child = Topic.objects.create(
        project=observe_project, lens="want", name="Refunds", parent=billing
    )
    billing.lens = "feel"
    with pytest.raises(CrossScopeLink):
        billing.save()
    with pytest.raises(CrossScopeLink):
        Topic.objects.filter(id=billing.id).update(lens="feel")
    with pytest.raises(CrossScopeLink):
        Topic.objects.filter(id=child.id).update(project=other)

    stored = Topic._base_manager.get(id=billing.id)
    assert (stored.project_id, stored.lens) == (observe_project.id, "want")
    assert stored.parent_id is None
    assert stored.merged_into_id is None
    assert Topic._base_manager.get(id=child.id).project_id == observe_project.id
    assert not Topic._base_manager.filter(name="Refund").exists()


def test_a_taxonomy_version_is_unique_per_project_and_lens(
    observe_project, organization, user
):
    TopicTaxonomyVersion.objects.create(project=observe_project, lens="want", version=1)

    with pytest.raises(IntegrityError), transaction.atomic():
        TopicTaxonomyVersion.objects.create(
            project=observe_project, lens="want", version=1, source="refit"
        )

    TopicTaxonomyVersion.objects.create(project=observe_project, lens="want", version=2)
    TopicTaxonomyVersion.objects.create(project=observe_project, lens="feel", version=1)
    assert TopicTaxonomyVersion.objects.filter(project=observe_project).count() == 3

    other = _project_in(organization, user, "Other")
    TopicTaxonomyVersion.objects.create(project=other, lens="want", version=1)
    assert (
        TopicTaxonomyVersion._base_manager.filter(lens="want", version=1).count() == 2
    )


def test_topics_reads_stay_in_the_current_workspace(
    observe_project, organization, workspace, user
):
    side = _project_in(organization, user, "Side")
    other_organization = Organization.objects.create(name="Other Organization")
    elsewhere = _project_in(other_organization, user, "Elsewhere", is_default=True)
    rows = {
        project.id: _one_of_each(project, user)
        for project in (observe_project, side, elsewhere)
    }

    def visible(manager_name):
        seen = {}
        for model in TOPICS_MODELS:
            manager = getattr(model, manager_name)
            seen[model] = {
                project_id
                for project_id, made in rows.items()
                if manager.filter(id=made[model].id).exists()
            }
        return seen

    def everywhere(project_ids):
        return {model: set(project_ids) for model in TOPICS_MODELS}

    contexts = [
        ({"workspace": workspace, "organization": organization}, observe_project),
        ({"workspace": side.workspace, "organization": organization}, side),
        (
            {"workspace": elsewhere.workspace, "organization": other_organization},
            elsewhere,
        ),
        ({"workspace": None, "organization": other_organization}, elsewhere),
    ]
    for context, project in contexts:
        set_workspace_context(**context)
        assert visible("objects") == everywhere([project.id])
        assert visible("all_objects") == everywhere([project.id])
        assert visible("no_workspace_objects") == everywhere(rows)

    # A direct lookup of another organization's review item finds nothing.
    set_workspace_context(workspace=workspace, organization=organization)
    with pytest.raises(TopicReviewItem.DoesNotExist):
        TopicReviewItem.objects.get(id=rows[elsewhere.id][TopicReviewItem].id)
    assert list(elsewhere.topic_review_items.all()) == []


def test_topic_edits_are_append_only(observe_project, user):
    edit = _edit(observe_project, user)

    for manager in (
        TopicEdit.objects,
        TopicEdit.all_objects,
        TopicEdit.no_workspace_objects,
    ):
        with pytest.raises(AppendOnly):
            manager.filter(id=edit.id).update(op="hide")
        with pytest.raises(AppendOnly):
            manager.filter(id=edit.id).delete()
    # bulk_update opens its own transaction, so give it a savepoint to undo.
    with pytest.raises(AppendOnly), transaction.atomic():
        TopicEdit.objects.bulk_update([edit], ["op"])

    edit.op = "hide"
    with pytest.raises(AppendOnly):
        edit.save()
    with pytest.raises(AppendOnly):
        edit.delete()

    stored = TopicEdit._base_manager.get(id=edit.id)
    assert stored.op == "rename"
    assert stored.deleted is False
    assert stored.payload == {"topic": "t1", "from": "Billing", "to": "Refunds"}


def test_a_stored_edit_cannot_be_overwritten_by_an_insert(observe_project, user):
    edit = _edit(observe_project, user)

    def clash():
        return TopicEdit(
            id=edit.id,
            project=observe_project,
            lens="want",
            op="hide",
            payload={"topic": "t2"},
            actor=user,
        )

    for manager in (
        TopicEdit.objects,
        TopicEdit.all_objects,
        TopicEdit.no_workspace_objects,
    ):
        with pytest.raises(AppendOnly), transaction.atomic():
            manager.bulk_create(
                [clash()],
                update_conflicts=True,
                update_fields=["op", "payload"],
                unique_fields=["id"],
            )
    with pytest.raises(AppendOnly), transaction.atomic():
        clash().save(force_update=True)
    with pytest.raises(AppendOnly), transaction.atomic():
        clash().save(update_fields=["op", "payload"])
    # A plain save only ever inserts, so the clash is refused by the key.
    with pytest.raises(IntegrityError), transaction.atomic():
        clash().save()

    stored = TopicEdit._base_manager.get(id=edit.id)
    assert stored.op == "rename"
    assert stored.payload == {"topic": "t1", "from": "Billing", "to": "Refunds"}

    # Insert-only batches still work.
    added = TopicEdit.objects.bulk_create(
        [TopicEdit(project=observe_project, lens="want", op="hide", actor=user)]
    )
    assert TopicEdit._base_manager.filter(id=added[0].id, op="hide").exists()


def test_topic_edits_keep_being_added(observe_project, user):
    first = _edit(observe_project, user)
    second = _edit(observe_project, user, taxonomy_version=2)

    assert TopicEdit.objects.filter(project=observe_project).count() == 2
    assert {first.id, second.id} == set(TopicEdit.objects.values_list("id", flat=True))
    assert second.at is not None


@pytest.mark.parametrize("model", [Topic, TopicEdit, TopicReviewItem])
def test_the_admin_shows_service_written_topics_read_only(observe_project, user, model):
    row = _one_of_each(observe_project, user)[model]
    user.is_superuser = True
    model_admin = admin.site._registry[model]
    name = model._meta.model_name
    pages = [
        _admin_request(user, f"tracer_{name}_changelist"),
        _admin_request(user, f"tracer_{name}_change", row.pk),
    ]

    for request in pages:
        assert model_admin.has_view_permission(request, row) is True
        assert model_admin.has_add_permission(request) is False
        assert model_admin.has_change_permission(request, row) is False
        assert model_admin.has_delete_permission(request, row) is False


@pytest.mark.parametrize("model", TOPICS_MODELS)
def test_no_topics_admin_deletes_from_its_own_pages(user, model):
    user.is_superuser = True
    model_admin = admin.site._registry[model]
    name = model._meta.model_name
    changelist = _admin_request(user, f"tracer_{name}_changelist")
    delete_page = _admin_request(user, f"tracer_{name}_delete", str(uuid.uuid4()))

    assert model_admin.has_delete_permission(changelist) is False
    assert model_admin.has_delete_permission(delete_page) is False
    assert "delete_selected" not in model_admin.get_actions(changelist)


def test_deleting_a_workspace_still_cascades_to_its_topics(
    observe_project, workspace, user
):
    _one_of_each(observe_project, user)
    user.is_superuser = True
    request = _admin_request(user, "accounts_workspace_delete", workspace.pk)

    _, _, perms_needed, _ = get_deleted_objects([workspace], request, admin.site)

    topics = {str(model._meta.verbose_name) for model in TOPICS_MODELS}
    assert not {str(name) for name in perms_needed} & topics


def test_a_config_is_turned_off_and_on_again_on_the_same_row(observe_project):
    config = TopicConfig.objects.create(
        project=observe_project, enabled=True, status="live"
    )

    config.enabled, config.status = False, "off"
    config.save()
    config.enabled, config.status = True, "live"
    config.save()

    stored = TopicConfig._base_manager.get(project=observe_project)
    assert (stored.id, stored.enabled, stored.status) == (config.id, True, "live")
    assert stored.deleted is False


@pytest.mark.parametrize(
    ("model", "setting"), [(TopicConfig, "enabled"), (TopicTaxonomyVersion, "lens")]
)
def test_the_admin_never_retires_or_moves_a_topics_row(
    observe_project, user, model, setting
):
    row = _one_of_each(observe_project, user)[model]
    user.is_superuser = True
    model_admin = admin.site._registry[model]
    name = model._meta.model_name
    change = _admin_request(user, f"tracer_{name}_change", row.pk)
    add = _admin_request(user, f"tracer_{name}_add")

    changing = set(model_admin.get_form(change, row, change=True).base_fields)
    adding = set(model_admin.get_form(add).base_fields)

    # A soft-deleted row would drop out of the admin with no way back.
    assert setting in changing
    assert not {"project", "deleted", "deleted_at"} & changing
    assert "project" in adding
    assert not {"deleted", "deleted_at"} & adding


def test_a_review_item_starts_open_with_no_decision(observe_project):
    item = TopicReviewItem.objects.create(
        project=observe_project, lens="want", proposed_name="Double charges"
    )
    item.refresh_from_db()

    assert item.state == "open"
    assert item.quotes == []
    assert item.daily == []
    assert item.sessions == 0
    assert item.decided_by is None
    assert item.decided_at is None
