"""A filtered bulk selection of knowledge-base files must never expand at deletion.

The files list returns ``matching_file_ids`` for the active search, the client
deletes exactly those ids, and the delete endpoint refuses ``delete_all`` and
any file id that is not attached to the caller's own knowledge base. Both
endpoints refuse a request that does not name a workspace.
"""

import json
import uuid

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.authentication import generate_encrypted_message
from accounts.models.auth_token import AuthToken
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import Files, KnowledgeBaseFile
from model_hub.tasks import develop_dataset as tasks
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

FILES_URL = "/model-hub/knowledge-base/files/"
REMOVE_KB_FILES = "model_hub.views.develop_dataset.remove_kb_files.delay"
# The ambient workspace the model managers filter by.
MANAGER_WORKSPACE = "tfc.utils.base_model.get_current_workspace"
# Where real authentication creates a missing default workspace.
DEFAULT_WORKSPACE_FALLBACK = "accounts.authentication.get_or_create_default_workspace"
WORKSPACE_REQUIRED = "Select a workspace to manage knowledge base files."


def _file(name, status_value=None):
    return Files.objects.create(
        name=name,
        status=status_value or StatusType.COMPLETED.value,
        metadata=json.dumps({"size": 12}),
        updated_by="Test User",
        uploaded_url="https://example.com/test.txt",
    )


def _kb(organization, workspace, name, files):
    kb = KnowledgeBaseFile.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        status=StatusType.COMPLETED.value,
        created_by="Test User",
        size=12,
    )
    kb.files.set(files)
    return kb


def _assert_statuses_unchanged(files):
    for file_obj in files:
        file_obj.refresh_from_db()
        assert file_obj.status == StatusType.COMPLETED.value
        assert file_obj.deleted is False


@pytest.fixture
def sibling_workspace(organization, user):
    """A non-default workspace in the caller's organization."""
    return Workspace.objects.create(
        name="Sibling Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


@pytest.fixture
def foreign_workspace(db, user):
    """The default workspace of an unrelated organization."""
    foreign_org = Organization.objects.create(name="Foreign Organization")
    return Workspace.objects.create(
        name="Foreign Workspace",
        organization=foreign_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("exclude_first", [False, True])
def test_filtered_selection_deletes_only_matching_files_and_chunks(
    mocker, auth_client, organization, workspace, exclude_first
):
    matches = [_file(f"policy-{n:02d}.txt") for n in range(1, 22)]
    unrelated = _file("unrelated.txt")
    already_deleting = _file(
        "policy-deleting.txt", status_value=StatusType.DELETING.value
    )
    kb = _kb(
        organization,
        workspace,
        "filtered-bulk-delete",
        [*matches, unrelated, already_deleting],
    )

    response = auth_client.post(
        FILES_URL,
        {"kb_id": str(kb.id), "search": "POLICY", "page_number": 0, "page_size": 10},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK
    result = response.json()["result"]
    assert result["total_rows"] == 21
    assert len(result["table_data"]) == 10
    # The snapshot covers all matching pages, not just the ten rendered rows.
    snapshot = result["matching_file_ids"]
    assert len(snapshot) == 21
    assert set(snapshot) == {str(file.id) for file in matches}

    # A later matching upload must not silently join an already confirmed selection.
    later_match = _file("policy-later.txt")
    kb.files.add(later_match)
    excluded = {str(matches[0].id)} if exclude_first else set()
    selected_ids = [file_id for file_id in snapshot if file_id not in excluded]
    dispatch = mocker.patch(REMOVE_KB_FILES)
    response = auth_client.delete(
        FILES_URL,
        {"kb_id": str(kb.id), "file_ids": selected_ids},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK
    dispatch.assert_called_once()
    queued_ids, org_id, kb_id = dispatch.call_args.args
    assert {str(file_id) for file_id in queued_ids} == set(selected_ids)
    assert org_id == str(organization.id)
    assert kb_id == str(kb.id)

    # Execute the real worker and chunk-removal loop, replacing only external storage.
    original_chunks = {
        str(file.id) for file in [*matches, unrelated, already_deleting, later_match]
    }
    remaining_chunks = set(original_chunks)

    def remove_chunks(file_id, target_kb_id, target_org_id):
        assert str(target_kb_id) == str(kb.id)
        assert str(target_org_id) == str(organization.id)
        remaining_chunks.remove(str(file_id))
        return {"file_id": file_id}

    indexer = mocker.patch.object(tasks, "KBIndexer").return_value
    indexer.remove_chunks_from_kb.side_effect = remove_chunks
    mocker.patch.object(tasks, "wrap_for_thread", side_effect=lambda fn: fn)
    tasks.remove_kb_files.__wrapped__(queued_ids, org_id, kb_id)

    assert remaining_chunks == original_chunks - set(selected_ids)
    for file in [*matches, unrelated, already_deleting, later_match]:
        file.refresh_from_db()
        assert file.deleted is (str(file.id) in selected_ids)
    assert unrelated.status == StatusType.COMPLETED.value
    assert str(unrelated.id) in remaining_chunks


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
def test_matching_file_ids_are_identical_on_every_page_and_cover_all_matches(
    auth_client, organization, workspace
):
    matches = [_file(f"report-{n:02d}.txt") for n in range(1, 26)]
    others = [_file("menu.txt"), _file("notes.txt")]
    kb = _kb(organization, workspace, "paged-matches", [*matches, *others])
    expected = {str(file.id) for file in matches}

    for page_number in range(3):
        response = auth_client.post(
            FILES_URL,
            {
                "kb_id": str(kb.id),
                "search": "report",
                "page_number": page_number,
                "page_size": 10,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["total_rows"] == 25
        assert len(result["table_data"]) == (5 if page_number == 2 else 10)
        assert len(result["matching_file_ids"]) == 25
        assert set(result["matching_file_ids"]) == expected


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("with_file_ids", [False, True])
def test_delete_all_is_refused_and_nothing_is_marked_deleting(
    mocker, auth_client, organization, workspace, with_file_ids
):
    files = [_file(f"keep-{n}.txt") for n in range(3)]
    kb = _kb(organization, workspace, "refuse-delete-all", files)
    dispatch = mocker.patch(REMOVE_KB_FILES)
    payload = {
        "kb_id": str(kb.id),
        "delete_all": True,
        "excluded_file_ids": [str(files[0].id)],
    }
    if with_file_ids:
        payload["file_ids"] = [str(files[1].id)]

    response = auth_client.delete(FILES_URL, payload, format="json")

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "Select the files to delete." in response.content.decode()
    dispatch.assert_not_called()
    assert not Files.objects.filter(
        id__in=[file.id for file in files], status=StatusType.DELETING.value
    ).exists()
    _assert_statuses_unchanged(files)


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("owner", ["foreign_org", "sibling_workspace"])
def test_file_id_from_another_scope_is_refused(
    request, mocker, auth_client, organization, workspace, owner
):
    own_file = _file("own.txt")
    own_kb = _kb(organization, workspace, "own-kb", [own_file])
    other_file = _file("other.txt")
    if owner == "foreign_org":
        other_workspace = request.getfixturevalue("foreign_workspace")
        other_org = other_workspace.organization
    else:
        other_workspace = request.getfixturevalue("sibling_workspace")
        other_org = organization
    _kb(other_org, other_workspace, "other-kb", [other_file])
    dispatch = mocker.patch(REMOVE_KB_FILES)

    response = auth_client.delete(
        FILES_URL,
        {
            "kb_id": str(own_kb.id),
            "delete_all": False,
            "file_ids": [str(own_file.id), str(other_file.id)],
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    dispatch.assert_not_called()
    _assert_statuses_unchanged([own_file, other_file])


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("owner", ["foreign_org", "sibling_workspace"])
def test_knowledge_base_from_another_scope_is_refused(
    request, mocker, auth_client, organization, owner
):
    other_file = _file("other-scope.txt")
    if owner == "foreign_org":
        other_workspace = request.getfixturevalue("foreign_workspace")
        other_org = other_workspace.organization
    else:
        other_workspace = request.getfixturevalue("sibling_workspace")
        other_org = organization
    other_kb = _kb(other_org, other_workspace, "other-scope-kb", [other_file])
    dispatch = mocker.patch(REMOVE_KB_FILES)

    response = auth_client.delete(
        FILES_URL,
        {
            "kb_id": str(other_kb.id),
            "delete_all": False,
            "file_ids": [str(other_file.id)],
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    dispatch.assert_not_called()
    _assert_statuses_unchanged([other_file])


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
def test_org_filter_keeps_a_foreign_unassigned_knowledge_base_out_of_reach(
    mocker, auth_client, workspace
):
    # The caller's default workspace also matches knowledge bases without a
    # workspace, and the manager is not narrowing the lookup, so only the
    # organization filter can keep this foreign knowledge base out.
    foreign_org = Organization.objects.create(name="Foreign Organization")
    foreign_file = _file("foreign-unassigned.txt")
    foreign_kb = _kb(foreign_org, None, "foreign-unassigned-kb", [foreign_file])
    KnowledgeBaseFile.no_workspace_objects.filter(id=foreign_kb.id).update(
        workspace=None
    )
    assert (
        KnowledgeBaseFile.no_workspace_objects.get(id=foreign_kb.id).workspace_id
        is None
    )
    assert workspace.is_default
    dispatch = mocker.patch(REMOVE_KB_FILES)
    manager_lookup = mocker.patch(MANAGER_WORKSPACE, return_value=None)

    listing = auth_client.post(
        FILES_URL,
        {"kb_id": str(foreign_kb.id), "page_number": 0, "page_size": 10},
        format="json",
    )
    deletion = auth_client.delete(
        FILES_URL,
        {"kb_id": str(foreign_kb.id), "file_ids": [str(foreign_file.id)]},
        format="json",
    )

    assert manager_lookup.called
    for response in (listing, deletion):
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.content.decode()
        assert "Knowledge base not found." in body
        assert str(foreign_file.id) not in body
        assert "matching_file_ids" not in body
    dispatch.assert_not_called()
    _assert_statuses_unchanged([foreign_file])


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("manager_scope", ["unscoped", "sibling_workspace"])
def test_request_workspace_alone_keeps_a_sibling_knowledge_base_out_of_reach(
    mocker, auth_client, organization, sibling_workspace, manager_scope
):
    sibling_file = _file("sibling-only.txt")
    sibling_kb = _kb(organization, sibling_workspace, "sibling-kb", [sibling_file])
    dispatch = mocker.patch(REMOVE_KB_FILES)
    # The model manager either does not narrow the lookup or narrows it to the
    # sibling, so only the request's own workspace can refuse the deletion.
    manager_workspace = None
    if manager_scope == "sibling_workspace":
        manager_workspace = sibling_workspace
    manager_lookup = mocker.patch(MANAGER_WORKSPACE, return_value=manager_workspace)

    response = auth_client.delete(
        FILES_URL,
        {
            "kb_id": str(sibling_kb.id),
            "delete_all": False,
            "file_ids": [str(sibling_file.id)],
        },
        format="json",
    )

    assert manager_lookup.called
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "Knowledge base not found." in response.content.decode()
    dispatch.assert_not_called()
    _assert_statuses_unchanged([sibling_file])


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("manager_scope", ["unscoped", "sibling_workspace"])
def test_request_workspace_alone_keeps_sibling_file_ids_out_of_the_listing(
    mocker, auth_client, organization, sibling_workspace, manager_scope
):
    sibling_file = _file("sibling-only.txt")
    sibling_kb = _kb(organization, sibling_workspace, "sibling-kb", [sibling_file])
    # As for deletion, only the request's own workspace can keep the sibling
    # knowledge base's file ids out of matching_file_ids.
    manager_workspace = None
    if manager_scope == "sibling_workspace":
        manager_workspace = sibling_workspace
    manager_lookup = mocker.patch(MANAGER_WORKSPACE, return_value=manager_workspace)

    response = auth_client.post(
        FILES_URL,
        {"kb_id": str(sibling_kb.id), "page_number": 0, "page_size": 10},
        format="json",
    )

    assert manager_lookup.called
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    body = response.content.decode()
    assert "Knowledge base not found." in body
    assert str(sibling_file.id) not in body
    assert "matching_file_ids" not in body


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("method", ["post", "delete"])
@pytest.mark.parametrize("level", [Level.OWNER, Level.MEMBER])
def test_real_authentication_without_a_workspace_is_refused(
    mocker, settings, method, level
):
    # Same middleware the real-credential tests add: authentication, not test
    # fixtures, decides the request's organization and workspace.
    settings.MIDDLEWARE = [
        "tfc.middleware.workspace_context.WorkspaceContextMiddleware",
        *settings.MIDDLEWARE,
    ]
    clear_workspace_context()
    org = Organization.objects.create(name="Workspaceless Organization")
    role = OrganizationRoles.OWNER if level == Level.OWNER else OrganizationRoles.MEMBER
    member = User.objects.create_user(
        email=f"kb-no-workspace-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Workspaceless User",
        organization=org,
        organization_role=role,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=org,
        defaults={"role": role, "level": level, "is_active": True},
    )
    kb_file = _file("workspaceless.txt")
    kb = _kb(org, None, "workspaceless-kb", [kb_file])
    KnowledgeBaseFile.no_workspace_objects.filter(id=kb.id).update(workspace=None)
    assert not Workspace.objects.filter(organization=org).exists()
    # Authentication cannot find or create a default workspace, so the
    # request carries no workspace; authentication or the view must refuse.
    mocker.patch(DEFAULT_WORKSPACE_FALLBACK, side_effect=RuntimeError("unavailable"))
    dispatch = mocker.patch(REMOVE_KB_FILES)
    token = AuthToken.objects.create(
        user=member, auth_type="access", last_used_at=timezone.now()
    )
    value = generate_encrypted_message({"user_id": str(member.pk), "id": str(token.pk)})
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {value}")
    if method == "post":
        payload = {"kb_id": str(kb.id), "page_number": 0, "page_size": 10}
    else:
        payload = {"kb_id": str(kb.id), "file_ids": [str(kb_file.id)]}

    response = getattr(client, method)(FILES_URL, payload, format="json")

    assert response.status_code in (
        status.HTTP_400_BAD_REQUEST,
        status.HTTP_403_FORBIDDEN,
    )
    body = response.content.decode()
    if response.status_code == status.HTTP_400_BAD_REQUEST:
        assert WORKSPACE_REQUIRED in body
    assert str(kb_file.id) not in body
    assert "matching_file_ids" not in body
    dispatch.assert_not_called()
    _assert_statuses_unchanged([kb_file])


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("method", ["post", "delete"])
def test_view_fallback_refuses_a_request_without_a_workspace(
    mocker, user, organization, workspace, method
):
    kb_file = _file("unscoped.txt")
    kb = _kb(organization, workspace, "unscoped-kb", [kb_file])
    dispatch = mocker.patch(REMOVE_KB_FILES)
    if method == "post":
        payload = {"kb_id": str(kb.id), "page_number": 0, "page_size": 10}
    else:
        payload = {
            "kb_id": str(kb.id),
            "delete_all": False,
            "file_ids": [str(kb_file.id)],
        }
    # Forced authentication skips the authenticator's workspace resolution, so
    # this reaches the view's own check directly: neither the request nor the
    # ambient context names a workspace, and the workspace filter would
    # otherwise span the organization.
    client = APIClient()
    client.force_authenticate(user=user)
    clear_workspace_context()

    response = getattr(client, method)(FILES_URL, payload, format="json")

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    body = response.content.decode()
    assert WORKSPACE_REQUIRED in body
    assert str(kb_file.id) not in body
    dispatch.assert_not_called()
    _assert_statuses_unchanged([kb_file])
