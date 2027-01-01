"""Check the workspace predicate on its own and together with organization scope."""

import uuid
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.contrib.auth.models import AnonymousUser
from django.db import connection, models

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tfc.utils.base_model import BaseModel
from tfc.utils.base_viewset import (
    NO_WORKSPACE_ACCESS,
    BaseModelViewSetMixin,
    BaseModelViewSetMixinWithUserOrg,
    _default_workspace_q,
)


@contextmanager
def _temporary_models():
    """Unregister the ``tfc`` models that are defined inside the block.

    A stub left in the app registry keeps its foreign keys to Organization and
    Workspace. A later test that deletes either one would then query the stub's
    table, which was rolled back with the test that created it.
    """
    registered = apps.all_models["tfc"]
    before = set(registered)
    try:
        yield
    finally:
        for name in set(registered) - before:
            del registered[name]
        # Every installed model caches its reverse relations; drop those too.
        apps.clear_cache()


@pytest.fixture(autouse=True)
def _unregister_stub_models():
    with _temporary_models():
        yield


def _table(name):
    return f"csr3667_{name}_{uuid.uuid4().hex[:8]}"


def _model(label, **fields):
    meta = type(
        "Meta",
        (),
        {"app_label": "tfc", "managed": False, "db_table": _table(label)},
    )
    attrs = {"__module__": __name__, "Meta": meta, **fields}
    return type(label, (BaseModel,), attrs)


def _org_workspace_row():
    return _model(
        "OrgWorkspaceRow",
        name=models.CharField(max_length=64),
        organization=models.ForeignKey(Organization, on_delete=models.CASCADE),
        workspace=models.ForeignKey(
            Workspace, on_delete=models.CASCADE, null=True, blank=True
        ),
    )


def _workspace_only_row():
    return _model(
        "WorkspaceOnlyRow",
        name=models.CharField(max_length=64),
        workspace=models.ForeignKey(
            Workspace, on_delete=models.CASCADE, null=True, blank=True
        ),
    )


def _project_pair():
    project = _model(
        "ProjectStub",
        name=models.CharField(max_length=64),
        organization=models.ForeignKey(Organization, on_delete=models.CASCADE),
        workspace=models.ForeignKey(
            Workspace, on_delete=models.CASCADE, null=True, blank=True
        ),
    )
    child = _model(
        "ProjectChildRow",
        name=models.CharField(max_length=64),
        project=models.ForeignKey(project, on_delete=models.CASCADE),
    )
    return project, child


def _create_tables(*models_):
    with connection.schema_editor() as editor:
        for model in models_:
            editor.create_model(model)


def _org(name):
    return Organization.objects.create(name=name)


def _user():
    return User.objects.create(email=f"csr3667-{uuid.uuid4().hex[:8]}@example.test")


def _workspace(org, user, *, default):
    return Workspace.objects.create(
        name=f"ws-{uuid.uuid4().hex[:6]}",
        organization=org,
        is_default=default,
        created_by=user,
    )


def _view(mixin, model, workspace, organization=None, user=None):
    class View(mixin):
        pass

    view = View()
    view.queryset = model._base_manager.all()
    view.request = SimpleNamespace(
        workspace=workspace, organization=organization, user=user
    )
    return view


def _ids(qs):
    return set(qs.values_list("name", flat=True))


def _related_models(model):
    return {relation.related_model for relation in model._meta.related_objects}


def _stub_tables(models_):
    tables = {model._meta.db_table for model in models_}
    return {table for table in tables if table.startswith("csr3667_")}


def test_stub_models_leave_no_registry_or_relation_entries():
    before = dict(apps.all_models["tfc"])
    with _temporary_models():
        row = _org_workspace_row()
        project, child = _project_pair()
        assert {row, project, child} <= set(apps.all_models["tfc"].values())
        # Reading the relations also fills the caches that cleanup must clear.
        for target in (Organization, Workspace):
            assert {row, project} <= _related_models(target)

    assert apps.all_models["tfc"] == before
    assert _stub_tables(apps.all_models["tfc"].values()) == set()
    for target in (Organization, Workspace):
        assert _stub_tables(_related_models(target)) == set()


@pytest.mark.django_db
def test_default_workspace_null_rows_stay_in_their_org():
    user = _user()
    org_a = _org("csr3667-a")
    org_b = _org("csr3667-b")
    default_a = _workspace(org_a, user, default=True)
    _workspace(org_b, user, default=True)
    row = _org_workspace_row()
    _create_tables(row)
    row._base_manager.create(name="null-a", organization=org_a, workspace=None)
    row._base_manager.create(name="null-b", organization=org_b, workspace=None)
    row._base_manager.create(name="owned-a", organization=org_a, workspace=default_a)
    clause = _default_workspace_q(default_a, "workspace", row)
    assert _ids(row._base_manager.filter(clause)) == {"null-a", "owned-a"}
    for mixin in (BaseModelViewSetMixin, BaseModelViewSetMixinWithUserOrg):
        scoped = _view(mixin, row, default_a, org_a)
        assert _ids(scoped.get_queryset()) == {"null-a", "owned-a"}
        assert _ids(_view(mixin, row, default_a).get_queryset()) == set()


@pytest.mark.django_db
def test_workspace_only_model_does_not_include_null_workspace_rows():
    user = _user()
    org = _org("csr3667-only")
    default = _workspace(org, user, default=True)
    row = _workspace_only_row()
    _create_tables(row)
    row._base_manager.create(name="null-row", workspace=None)
    row._base_manager.create(name="owned", workspace=default)
    view = _view(BaseModelViewSetMixin, row, default)
    assert _ids(view.get_queryset()) == {"owned"}
    other = _view(BaseModelViewSetMixinWithUserOrg, row, default)
    assert _ids(other.get_queryset()) == {"owned"}


@pytest.mark.django_db
def test_non_default_workspace_stays_exact():
    user = _user()
    org = _org("csr3667-nondefault")
    other_ws = _workspace(org, user, default=False)
    row = _org_workspace_row()
    _create_tables(row)
    row._base_manager.create(name="null-row", organization=org, workspace=None)
    row._base_manager.create(name="owned", organization=org, workspace=other_ws)
    view = _view(BaseModelViewSetMixin, row, other_ws, org)
    assert _ids(view.get_queryset()) == {"owned"}


@pytest.mark.django_db
def test_project_workspace_null_rows_stay_in_their_org():
    user = _user()
    org_a = _org("csr3667-proj-a")
    org_b = _org("csr3667-proj-b")
    default_a = _workspace(org_a, user, default=True)
    _workspace(org_b, user, default=True)
    project, child = _project_pair()
    _create_tables(project, child)
    proj_a = project._base_manager.create(
        name="proj-a", organization=org_a, workspace=None
    )
    proj_b = project._base_manager.create(
        name="proj-b", organization=org_b, workspace=None
    )
    child._base_manager.create(name="child-a", project=proj_a)
    child._base_manager.create(name="child-b", project=proj_b)
    view = _view(BaseModelViewSetMixin, child, default_a)
    assert _ids(view.get_queryset()) == {"child-a"}


def _org_project_row(project):
    return _model(
        "OrgProjectRow",
        name=models.CharField(max_length=64),
        organization=models.ForeignKey(Organization, on_delete=models.CASCADE),
        project=models.ForeignKey(
            project, on_delete=models.CASCADE, null=True, blank=True
        ),
    )


@pytest.mark.django_db
def test_rows_without_a_project_stay_visible_in_their_own_org():
    """A row with its own organization and no project (an org-level setting)
    is still listed in that organization's default workspace, and only there."""
    user = _user()
    org_a = _org("csr3667-orgproj-a")
    org_b = _org("csr3667-orgproj-b")
    default_a = _workspace(org_a, user, default=True)
    _workspace(org_b, user, default=True)
    project, _ = _project_pair()
    row = _org_project_row(project)
    _create_tables(project, row)
    row._base_manager.create(name="org-a-setting", organization=org_a, project=None)
    row._base_manager.create(name="org-b-setting", organization=org_b, project=None)
    clause = _default_workspace_q(default_a, "project__workspace", row)
    assert _ids(row._base_manager.filter(clause)) == {"org-a-setting"}
    for mixin in (BaseModelViewSetMixin, BaseModelViewSetMixinWithUserOrg):
        scoped = _view(mixin, row, default_a, org_a)
        assert _ids(scoped.get_queryset()) == {"org-a-setting"}
        assert _ids(_view(mixin, row, default_a).get_queryset()) == set()


@pytest.mark.django_db
def test_without_workspace_org_wide_reads_still_require_an_organization():
    owner = _user()
    org = _org("Alder")
    OrganizationMembership.no_workspace_objects.create(
        user=owner, organization=org, role=OrganizationRoles.OWNER, level=Level.OWNER
    )
    row = _org_workspace_row()
    _create_tables(row)
    row._base_manager.create(name="owned", organization=org)
    row._base_manager.create(name="other", organization=_org("Birch"))

    for mixin in (BaseModelViewSetMixin, BaseModelViewSetMixinWithUserOrg):
        scoped = _view(mixin, row, None, user=owner)
        assert _ids(scoped.get_queryset()) == {"owned"}
        unscoped = _view(mixin, row, None)
        assert _ids(unscoped.get_queryset()) == set()

    org_wide = _view(BaseModelViewSetMixinWithUserOrg, row, None)
    org_wide.allow_org_wide_without_workspace = True
    assert _ids(org_wide.get_queryset()) == set()


def test_opt_in_no_workspace_read_requires_request_and_organization():
    class OptInView(BaseModelViewSetMixinWithUserOrg):
        allow_org_wide_without_workspace = True

    view = OptInView()
    default_view = BaseModelViewSetMixinWithUserOrg()
    org = SimpleNamespace(id="org-1")
    authed = SimpleNamespace(is_authenticated=True)
    admin = SimpleNamespace(
        is_authenticated=True,
        has_global_workspace_access=lambda _org: True,
    )
    anon = AnonymousUser()
    marked = SimpleNamespace(workspace=None, organization=org, user=authed)
    setattr(marked, NO_WORKSPACE_ACCESS, True)
    marked_admin = SimpleNamespace(workspace=None, organization=org, user=admin)
    setattr(marked_admin, NO_WORKSPACE_ACCESS, True)
    unmarked_admin = SimpleNamespace(workspace=None, organization=org, user=admin)
    allowed = SimpleNamespace(workspace=None, organization=org, user=authed)
    denied_requests = [
        None,
        SimpleNamespace(workspace=None, organization=None, user=None),
        SimpleNamespace(workspace=None, organization=None, user=anon),
        SimpleNamespace(workspace=None, organization=None, user=authed),
        SimpleNamespace(workspace=None, user=authed),
        SimpleNamespace(workspace=None, organization=org, user=None),
        SimpleNamespace(workspace=None, organization=org, user=anon),
        marked,
    ]

    clear_workspace_context()
    try:
        for req in denied_requests:
            assert view._no_workspace_read_allowed(req) is False

        assert view._no_workspace_read_allowed(allowed) is True
        assert default_view._no_workspace_read_allowed(None) is False
        assert default_view._no_workspace_read_allowed(marked_admin) is False
        assert default_view._no_workspace_read_allowed(unmarked_admin) is True

        set_workspace_context(
            workspace=None,
            organization=org,
            no_workspace_access=True,
        )
        assert view._no_workspace_read_allowed(allowed) is False
        assert default_view._no_workspace_read_allowed(unmarked_admin) is False
    finally:
        clear_workspace_context()


@pytest.mark.django_db
def test_opt_in_viewset_queryset_empty_without_request_or_organization():
    member = _user()
    owner = _user()
    org_a = _org("optin-a")
    org_b = _org("optin-b")
    OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=org_a,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=owner,
        organization=org_a,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
    )
    ws_a = _workspace(org_a, owner, default=False)
    ws_b = _workspace(org_b, owner, default=False)

    ws_row = _workspace_only_row()
    org_row = _org_workspace_row()
    project, child = _project_pair()
    _create_tables(ws_row, org_row, project, child)
    ws_row._base_manager.create(name="ws-a", workspace=ws_a)
    ws_row._base_manager.create(name="ws-b", workspace=ws_b)
    org_row._base_manager.create(name="org-a", organization=org_a, workspace=ws_a)
    org_row._base_manager.create(name="org-b", organization=org_b, workspace=ws_b)
    proj_a = project._base_manager.create(
        name="proj-a", organization=org_a, workspace=ws_a
    )
    child._base_manager.create(name="child-a", project=proj_a)

    missing = object()

    def _opt_in_view(model, request):
        class OptInView(BaseModelViewSetMixinWithUserOrg):
            allow_org_wide_without_workspace = True

        view = OptInView()
        view.queryset = model._base_manager.all()
        if request is not missing:
            view.request = request
        return view

    anon = AnonymousUser()
    clear_workspace_context()
    try:
        for model in (ws_row, child, org_row):
            assert _ids(_opt_in_view(model, None).get_queryset()) == set()
            assert _ids(_opt_in_view(model, missing).get_queryset()) == set()
            for req in (
                SimpleNamespace(workspace=None, organization=None, user=None),
                SimpleNamespace(workspace=None, organization=None, user=anon),
                SimpleNamespace(workspace=None, organization=None, user=member),
                SimpleNamespace(workspace=None, organization=None, user=owner),
                SimpleNamespace(workspace=None, organization=org_a, user=None),
                SimpleNamespace(workspace=None, organization=org_a, user=anon),
            ):
                assert _ids(_opt_in_view(model, req).get_queryset()) == set()

        marked = SimpleNamespace(workspace=None, organization=org_a, user=member)
        setattr(marked, NO_WORKSPACE_ACCESS, True)
        for model in (ws_row, child, org_row):
            assert _ids(_opt_in_view(model, marked).get_queryset()) == set()

        allowed = SimpleNamespace(workspace=None, organization=org_a, user=member)
        assert _ids(_opt_in_view(org_row, allowed).get_queryset()) == {"org-a"}
    finally:
        clear_workspace_context()
