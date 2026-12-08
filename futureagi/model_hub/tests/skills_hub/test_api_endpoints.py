"""Exercise every Skills route through real credentials and tenant boundaries."""

import io
import json
import uuid
import zipfile
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from accounts.authentication import generate_encrypted_message
from accounts.models import OrgApiKey
from accounts.models.auth_token import AuthToken
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from model_hub.models.skills_hub import HubSkillUsageDaily
from model_hub.selectors.skills_hub import LibraryEvidence, list_skills
from model_hub.serializers.skills_hub import (
    LIBRARY_GET_ACCEPTS_SEARCH,
    LibraryQuery,
    SkillLibraryQuery,
    SkillLibrarySearchRequest,
)
from model_hub.services.skills_hub.v11.types import SkillPrincipal, SkillScope
from model_hub.services.skills_hub.versions import create_skill
from model_hub.views import skills_hub as views
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db
BASE = "/model-hub/skills/"
SEARCH = BASE + "search/"
# Stands for private text typed into the library search box.
MARKER = "synthetic-private-phrase-7c1e"


@pytest.fixture(params=["key", "jwt"])
def credentials(request, user, workspace, organization):
    if request.param == "key":
        key = OrgApiKey.objects.create(
            name="Skills test consumer",
            api_key=f"test-{uuid.uuid4()}",
            secret_key=f"test-{uuid.uuid4()}",
            type="user",
            user=user,
            organization=organization,
            workspace=workspace,
        )
        return {"HTTP_X_API_KEY": key.api_key, "HTTP_X_SECRET_KEY": key.secret_key}, key
    token = AuthToken.objects.create(
        user=user, auth_type="access", last_used_at=timezone.now()
    )
    value = generate_encrypted_message({"user_id": str(user.pk), "id": str(token.pk)})
    return {
        "HTTP_AUTHORIZATION": f"Bearer {value}",
        "HTTP_X_WORKSPACE_ID": str(workspace.pk),
    }, None


@pytest.fixture
def client(credentials, settings):
    # Test settings omit this production middleware. Real-auth requests must still
    # clear fixture scope before URL imports and after authentication, otherwise
    # class-level querysets in unrelated views become pinned to the first tenant.
    settings.MIDDLEWARE = [
        "tfc.middleware.workspace_context.WorkspaceContextMiddleware",
        *settings.MIDDLEWARE,
    ]
    value = APIClient()
    value.credentials(**credentials[0])
    return value


def result(response, status=200):
    assert response.status_code == status, getattr(response, "data", response.content)
    assert response.data["status"] is True
    return response.data["result"]


def library_search(client, body):
    """A library page from POST /model-hub/skills/search/, the only route for typed text."""
    return result(client.post(SEARCH, body, format="json"))


def archive(files):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as output:
        for file in files:
            output.writestr(file["path"], file["content"])
    return SimpleUploadedFile(
        "skills.zip", stream.getvalue(), content_type="application/zip"
    )


def test_real_requests_clear_ambient_workspace(client, workspace):
    from tfc.middleware.workspace_context import get_current_workspace

    assert get_current_workspace() == workspace
    result(client.get(BASE))
    assert get_current_workspace() is None


def test_full_authoring_lifecycle(client, make_skill_files):
    templates = result(client.get(BASE + "templates/"))
    assert len(templates) == 7
    created = result(
        client.post(
            BASE,
            {
                "name": "help-desk",
                "description": "Use when a support request needs a clear and verifiable next step.",
                "tags": ["support"],
            },
            format="json",
        ),
        201,
    )
    assert created["latest"] is None and created["has_draft"]
    path = BASE + created["id"] + "/"
    assert result(client.get(path))["id"] == created["id"]
    assert result(client.patch(path, {"tags": ["approved"]}, format="json"))[
        "tags"
    ] == ["approved"]
    files = make_skill_files()
    assert (
        result(client.post(BASE + "checks/", {"files": files}, format="json"))[
            "summary"
        ]["errors"]
        == 0
    )
    draft = result(client.get(path + "draft/"))
    saved = result(
        client.put(
            path + "draft/",
            {"files": files, "base_version": None, "revision": draft["revision"]},
            format="json",
        )
    )
    assert saved["revision"] == draft["revision"] + 1
    published = result(
        client.post(
            path + "draft/publish/",
            {
                "labels": ["production"],
                "acknowledge_warnings": True,
                "expected_release_revision": 0,
            },
            format="json",
        ),
        201,
    )
    assert published["version"]["number"] == 1
    assert client.get(path + "draft/").data["code"] == "draft_not_found"
    versions = result(client.get(path + "versions/"))
    assert versions["count"] == 1
    assert result(client.get(path + "versions/1/"))["files"][0]["path"] == "SKILL.md"
    second = result(
        client.post(
            path + "versions/",
            {
                "files": make_skill_files(body="A changed instruction."),
                "base_version": 1,
            },
            format="json",
        ),
        201,
    )
    assert second["version"]["number"] == 2
    moved = result(
        client.put(
            path + "labels/production/",
            {
                "version": 2,
                "expected_version": 1,
                "expected_release_revision": 1,
                "note": "Reviewed",
            },
            format="json",
        )
    )
    assert moved["version"] == 2
    assert result(client.get(path + "labels/"))[0]["version"] == 2
    history = result(client.get(path + "labels/history/"))["results"]
    assert history[0]["note"] == "Reviewed"
    compared = result(client.get(path + "compare/", {"from": 1, "to": 2}))
    assert compared["summary"]["modified"] == 1
    restored = result(client.post(path + "versions/1/restore/", {}, format="json"), 201)
    assert restored["version"]["number"] == 3
    assert result(client.get(path + "usage/"))["total"] == 0
    library = result(client.get(BASE))
    assert library["results"][0]["latest_version"] == 3
    assert library["stats"]["in_production"] == 1
    assert library_search(client, {"search": "not-present"})["stats"]["total"] == 1
    assert (
        client.delete(
            path + "labels/production/",
            {"expected_version": 2, "expected_release_revision": 2},
            format="json",
        ).status_code
        == 204
    )
    assert (
        client.delete(path + "draft/?revision=0", {}, format="json").status_code == 204
    )
    assert client.delete(path, {}, format="json").status_code == 204
    assert client.get(path).data["code"] == "skill_not_found"


def test_real_auth_consumption_etag_zip_and_usage(
    client, credentials, hub_skill, publish_skill, make_skill_files
):
    published = publish_skill(hub_skill, labels=["production"])
    path = BASE + str(hub_skill.pk) + "/versions/1/"
    manifest_response = client.get(BASE + "resolve/", {"name": hub_skill.name})
    manifest = result(manifest_response)
    assert manifest["version_id"] == str(published.version.pk)
    assert "content" not in manifest["files"][0]
    full = result(
        client.get(
            BASE + "resolve/", {"name": hub_skill.name, "include_content": "true"}
        )
    )
    assert full["files"][0]["content"] == make_skill_files()[0]["content"]
    cached = client.get(
        BASE + "resolve/",
        {"name": hub_skill.name},
        HTTP_IF_NONE_MATCH=manifest_response["ETag"],
    )
    assert cached.status_code == 304 and cached.content == b""
    assert cached["ETag"] == manifest_response["ETag"]
    chunk = result(client.get(path + "files/", {"path": "SKILL.md", "max_bytes": 30}))
    assert not chunk["eof"]
    result(
        client.get(
            path + "files/", {"path": "SKILL.md", "offset": chunk["next_offset"]}
        )
    )
    for url, query in (
        (BASE + "download/", {"names": "help-desk,missing"}),
        (path + "download/", {}),
    ):
        response = client.get(url, query, HTTP_ACCEPT="application/zip")
        assert response.status_code == 200
        assert response["Content-Type"] == "application/zip"
        with zipfile.ZipFile(io.BytesIO(response.content)) as downloaded:
            assert (
                downloaded.read("help-desk/SKILL.md").decode()
                == make_skill_files()[0]["content"]
            )
            lock = json.loads(downloaded.read(".futureagi-skills.lock.json"))
            assert lock["skills"][0]["digest"] == published.version.digest
            assert lock["skills"][0]["label"] == ("production" if query else None)
            if query:
                assert lock["skipped"] == [
                    {"name": "missing", "reason": "skill_not_found"}
                ]
    missing = client.get(
        BASE + "download/", {"names": "absent"}, HTTP_ACCEPT="application/zip"
    )
    assert missing.status_code == 404
    assert missing["Content-Type"] == "application/json"
    assert missing.json()["code"] == "nothing_to_download"
    summary = result(client.get(BASE + str(hub_skill.pk) + "/usage/"))
    assert summary["by_channel"] == {"api": 4, "download": 2, "mcp": 0}
    key = credentials[1]
    assert set(HubSkillUsageDaily.objects.values_list("consumer_key", flat=True)) == {
        f"key:{key.pk}" if key else f"user:{hub_skill.created_by_id}"
    }


def test_activity_preserves_sdk_diagnosis(client, hub_skill, publish_skill):
    version = publish_skill(hub_skill).version
    hub_skill.usage_days.create(
        version=version,
        day=timezone.localdate(),
        channel="sdk",
        consumer_key="fixture",
        sdk_language="python",
        sdk_version="0.8.0",
        tracing_mode="off",
        count=1,
        last_at=timezone.now(),
    )
    summary = result(client.get(BASE + str(hub_skill.pk) + "/usage/"))
    assert summary["by_channel"]["sdk"] == 1
    (consumer,) = summary["consumers"]
    assert (
        consumer["channel"],
        consumer["sdk_version"],
        consumer["tracing_mode"],
        consumer["can_record"],
    ) == ("sdk", "0.8.0", "off", False)


def test_push_idempotency_and_api_key_attribution(
    client, credentials, make_skill_files
):
    payload = {
        "files": make_skill_files(),
        "labels": ["production"],
        "expected_release_revision": 0,
    }
    first = result(client.post(BASE + "publish/", payload, format="json"), 201)
    payload["expected_release_revision"] = first["release_revision"]
    second = result(client.post(BASE + "publish/", payload, format="json"))
    assert second["unchanged"] and first["version"]["id"] == second["version"]["id"]
    key = credentials[1]
    if key:
        assert key.hub_skill_versions.get().pk == uuid.UUID(first["version"]["id"])


def test_push_without_tags_keeps_existing_tags(client, make_skill_files):
    files = make_skill_files()
    first = result(
        client.post(
            BASE + "publish/", {"files": files, "tags": ["help"]}, format="json"
        ),
        201,
    )
    path = BASE + first["skill"]["id"] + "/"
    assert result(client.get(path))["tags"] == ["help"]
    repeated = result(client.post(BASE + "publish/", {"files": files}, format="json"))
    assert repeated["unchanged"]
    assert result(client.get(path))["tags"] == ["help"]
    changed = result(
        client.post(
            BASE + "publish/",
            {"files": make_skill_files(body="A changed instruction.")},
            format="json",
        ),
        201,
    )
    assert changed["version"]["number"] == 2
    assert result(client.get(path))["tags"] == ["help"]


def test_push_with_explicit_tags_replaces_or_clears_them(client, make_skill_files):
    files = make_skill_files()
    first = result(
        client.post(
            BASE + "publish/", {"files": files, "tags": ["help"]}, format="json"
        ),
        201,
    )
    path = BASE + first["skill"]["id"] + "/"
    result(
        client.post(
            BASE + "publish/", {"files": files, "tags": ["billing"]}, format="json"
        )
    )
    assert result(client.get(path))["tags"] == ["billing"]
    result(client.post(BASE + "publish/", {"files": files, "tags": []}, format="json"))
    assert result(client.get(path))["tags"] == []


def test_import_preview_commit_and_unchanged(client, make_skill_files):
    files = make_skill_files(
        extra=[{"path": "references/policy.md", "content": "Policy text."}]
    )
    preview = result(
        client.post(
            BASE + "import/preview/", {"files": archive(files)}, format="multipart"
        )
    )
    item = preview["bundles"][0]
    assert item["status"] == "new" and item["file_count"] == 2
    form = {
        "files": archive(files),
        "selected": json.dumps([item["key"]]),
        "labels": '["production"]',
        "expected_release_revisions": json.dumps({item["key"]: 0}),
        "acknowledge_warnings": "true",
    }
    imported = result(client.post(BASE + "import/", form, format="multipart"))
    assert imported["created"][0]["name"] == "help-desk"
    preview = result(
        client.post(
            BASE + "import/preview/", {"files": archive(files)}, format="multipart"
        )
    )
    assert preview["bundles"][0]["status"] == "unchanged"
    form["files"] = archive(files)
    form["expected_release_revisions"] = json.dumps({item["key"]: 1})
    imported = result(client.post(BASE + "import/", form, format="multipart"))
    assert len(imported["unchanged"]) == 1


def test_relative_multipart_paths_survive_and_traversal_is_rejected(
    client, make_skill_files
):
    # A browser's directory upload supplies Content-Disposition filename paths.
    boundary = "skills-test-boundary"
    parts = []
    for path, text in [
        ("desk/SKILL.md", make_skill_files()[0]["content"]),
        ("desk/references/policy.md", "Policy."),
        ("../unsafe.md", "Denied."),
    ]:
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="{path}"\r\nContent-Type: text/plain\r\n\r\n{text}\r\n'
        )
    response = client.post(
        BASE + "import/preview/",
        data=("".join(parts) + f"--{boundary}--\r\n").encode(),
        content_type=f"multipart/form-data; boundary={boundary}",
    )
    preview = result(response)
    assert preview["bundles"][0]["file_count"] == 2
    assert preview["bundles"][0]["root"] == "desk"
    assert {item["path"] for item in preview["rejected"]} == {"../unsafe.md"}


# Each scoped endpoint (and each method) must hide both foreign workspaces and orgs.
SCOPED = [
    ("get", "", {}),
    ("patch", "", {"tags": []}),
    ("delete", "", {}),
    ("get", "versions/", {}),
    ("post", "versions/", {"files": []}),
    ("get", "versions/1/", {}),
    ("get", "versions/1/files/", {"path": "SKILL.md"}),
    ("get", "versions/1/download/", {}),
    ("post", "versions/1/restore/", {}),
    ("get", "compare/", {"from": 1, "to": 1}),
    ("get", "labels/", {}),
    ("put", "labels/production/", {"version": 1}),
    ("delete", "labels/production/", {}),
    ("get", "labels/history/", {}),
    ("put", "labels/history/", {"version": 1}),
    ("delete", "labels/history/", {}),
    ("get", "draft/", {}),
    ("put", "draft/", {"files": [], "revision": 0, "base_version": None}),
    ("delete", "draft/?revision=0", {}),
    ("post", "draft/publish/", {}),
    ("get", "usage/", {}),
]


@pytest.mark.parametrize("method,suffix,payload", SCOPED)
@pytest.mark.parametrize("tenant", ["workspace", "organization"])
def test_every_scoped_endpoint_hides_foreign_tenants(
    client, request, actor_for_workspace, tenant, method, suffix, payload
):
    workspace = request.getfixturevalue(
        "hub_other_workspace" if tenant == "workspace" else "hub_other_org_workspace"
    )
    foreign = create_skill(
        organization=workspace.organization,
        workspace=workspace,
        actor=actor_for_workspace(workspace),
        name="foreign-skill",
        description="Use when a foreign tenant needs isolated instructions.",
        tags=[],
    )
    url = BASE + str(foreign.pk) + "/" + suffix
    response = getattr(client, method)(
        url, payload, **({} if method == "get" else {"format": "json"})
    )
    assert response.status_code == 404, response.data
    assert response.data["code"] == "skill_not_found"


@pytest.mark.parametrize("tenant", ["workspace", "organization"])
def test_collections_do_not_leak_foreign_names(
    client, request, tenant, actor_for_workspace, publish_skill, make_skill_files
):
    foreign_workspace = request.getfixturevalue(
        "hub_other_workspace" if tenant == "workspace" else "hub_other_org_workspace"
    )
    foreign_actor = actor_for_workspace(foreign_workspace)
    foreign = create_skill(
        organization=foreign_workspace.organization,
        workspace=foreign_workspace,
        actor=foreign_actor,
        name="foreign-skill",
        description="Use when a foreign tenant needs isolated instructions.",
        tags=["foreign"],
    )
    publish_skill(
        foreign, actor=foreign_actor, labels=["production"], expected_release_revision=0
    )
    assert result(client.get(BASE))["count"] == 0
    assert client.get(BASE + "resolve/", {"name": foreign.name}).status_code == 404
    assert client.get(BASE + "download/", {"names": foreign.name}).status_code == 404
    preview = result(
        client.post(
            BASE + "import/preview/",
            {"files": archive(make_skill_files(foreign.name))},
            format="multipart",
        )
    )
    assert preview["bundles"][0]["status"] == "new"
    assert "skill_id" not in preview["bundles"][0]
    pushed = result(
        client.post(
            BASE + "publish/", {"files": make_skill_files(foreign.name)}, format="json"
        ),
        201,
    )
    assert pushed["skill"]["id"] != str(foreign.pk)


@pytest.mark.parametrize("tenant", ["workspace", "organization"])
def test_post_search_does_not_leak_foreign_skills(
    client,
    request,
    tenant,
    actor_for_workspace,
    hub_skill,
    publish_skill,
    make_skill_files,
):
    foreign_workspace = request.getfixturevalue(
        "hub_other_workspace" if tenant == "workspace" else "hub_other_org_workspace"
    )
    foreign_actor = actor_for_workspace(foreign_workspace)
    foreign = create_skill(
        organization=foreign_workspace.organization,
        workspace=foreign_workspace,
        actor=foreign_actor,
        name="foreign-skill",
        description="Use when a foreign tenant needs isolated instructions.",
        tags=["foreign"],
    )
    # Both skills carry the same file text; only the reader's own may match it.
    card = {"path": "references/card.md", "content": "Handoff"}
    publish_skill(
        foreign,
        actor=foreign_actor,
        files=make_skill_files(foreign.name, extra=[card]),
        labels=["production"],
        expected_release_revision=0,
    )
    publish_skill(hub_skill, files=make_skill_files(extra=[card]))
    for body in (
        {"search": foreign.name},
        {"tag": "foreign"},
        {"label": "production"},
        {"search": "foreign", "content_search": "handoff"},
    ):
        response = client.post(SEARCH, body, format="json")
        assert result(response)["count"] == 0, body
        assert foreign.name not in response.content.decode(), body
    found = library_search(client, {"content_search": "handoff"})
    assert [row["id"] for row in found["results"]] == [str(hub_skill.pk)]
    assert found["content_search_withheld"] == 0
    assert found["content_search_incomplete"] is False


ALL_VIEWS = [
    (views.SkillListView, "get"),
    (views.SkillListView, "post"),
    (views.SkillSearchView, "post"),
    (views.SkillTemplatesView, "get"),
    (views.SkillChecksView, "post"),
    (views.SkillPushView, "post"),
    (views.SkillResolveView, "get"),
    (views.SkillDownloadView, "get"),
    (views.SkillImportPreviewView, "post"),
    (views.SkillImportView, "post"),
    (views.SkillDetailView, "get"),
    (views.SkillDetailView, "patch"),
    (views.SkillDetailView, "delete"),
    (views.SkillVersionsView, "get"),
    (views.SkillVersionsView, "post"),
    (views.SkillVersionView, "get"),
    (views.SkillFileView, "get"),
    (views.SkillVersionDownloadView, "get"),
    (views.SkillRestoreView, "post"),
    (views.SkillCompareView, "get"),
    (views.SkillLabelsView, "get"),
    (views.SkillLabelView, "put"),
    (views.SkillLabelView, "delete"),
    (views.SkillLabelHistoryView, "get"),
    (views.SkillLabelHistoryView, "put"),
    (views.SkillLabelHistoryView, "delete"),
    (views.SkillDraftView, "get"),
    (views.SkillDraftView, "put"),
    (views.SkillDraftView, "delete"),
    (views.SkillDraftPublishView, "post"),
    (views.SkillUsageView, "get"),
]


@pytest.mark.parametrize("view,method", ALL_VIEWS)
def test_every_endpoint_requires_resolved_workspace(user, organization, view, method):
    request = getattr(APIRequestFactory(), method)(BASE, {}, format="json")
    force_authenticate(request, user=user)
    request.organization = organization
    request.workspace = None
    response = view.as_view()(request)
    assert response.status_code == 403 and response.data["code"] == "workspace_required"


@pytest.mark.parametrize(
    "method,suffix,payload",
    [row for row in SCOPED if row[0] != "get"]
    + [
        ("post", "checks/", {}),
        ("post", "publish/", {}),
        ("post", "import/", {}),
        ("post", "import/preview/", {}),
        ("post", "create", {}),
    ],
)
def test_read_only_role_cannot_write(
    client, user, workspace, organization, hub_skill, method, suffix, payload
):
    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    ).update(role=OrganizationRoles.MEMBER, level=Level.MEMBER)
    WorkspaceMembership.no_workspace_objects.filter(
        user=user, workspace=workspace
    ).update(role=OrganizationRoles.WORKSPACE_VIEWER, level=Level.VIEWER)
    collection = suffix in {
        "checks/",
        "publish/",
        "import/",
        "import/preview/",
        "create",
    }
    url = (
        BASE + ("" if suffix == "create" else suffix)
        if collection
        else BASE + str(hub_skill.pk) + "/" + suffix
    )
    response = getattr(client, method)(url, payload, format="json")
    assert response.status_code == 403, response.data


def test_read_only_role_can_search_the_library(
    client, user, workspace, organization, hub_skill, publish_skill, make_skill_files
):
    # Real routing: the workspace write check resolves the view to exempt it.
    card = {"path": "references/card.md", "content": "Handoff"}
    publish_skill(hub_skill, files=make_skill_files(extra=[card]))
    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    ).update(role=OrganizationRoles.MEMBER, level=Level.MEMBER)
    WorkspaceMembership.no_workspace_objects.filter(
        user=user, workspace=workspace
    ).update(role=OrganizationRoles.WORKSPACE_VIEWER, level=Level.VIEWER)
    listed = result(client.get(BASE))
    found = library_search(client, {"content_search": "handoff"})
    assert listed["count"] == found["count"] == 1
    assert found["content_search_withheld"] == 0
    # The same role still cannot create a skill on the collection.
    created = client.post(
        BASE,
        {"name": "viewer-skill", "description": "Use when a viewer tries to write."},
        format="json",
    )
    assert created.status_code == 403, created.data


def test_search_route_is_mounted_before_skill_ids():
    match = resolve(SEARCH)
    assert match.url_name == "skills-search"
    assert match.func.view_class is views.SkillSearchView
    assert views.SkillSearchView.workspace_write_exempt is True
    assert views.SkillSearchView.read_only_post is True
    # A search has no GET form whose URL could carry the text.
    assert not hasattr(views.SkillSearchView, "get")


def test_errors_and_limits(client, hub_skill, publish_skill, make_skill_files):
    path = BASE + str(hub_skill.pk) + "/"
    assert client.get(BASE, {"page_size": 101}).data["code"] == "invalid_selector"
    assert (
        client.get(
            BASE + "resolve/", {"name": hub_skill.name, "version": 1, "label": "latest"}
        ).data["code"]
        == "invalid_selector"
    )
    assert (
        client.get(BASE + "resolve/", {"name": hub_skill.name}).data["code"]
        == "version_not_found"
    )
    publish_skill(hub_skill)
    assert (
        client.get(BASE + "resolve/", {"name": hub_skill.name}).data["code"]
        == "label_not_found"
    )
    assert (
        client.get(BASE + "resolve/", {"name": hub_skill.name, "version": 99}).data[
            "code"
        ]
        == "version_not_found"
    )
    assert (
        client.post(
            BASE, {"name": "BAD", "description": "Description"}, format="json"
        ).data["code"]
        == "invalid_name"
    )
    assert (
        client.post(
            BASE, {"name": hub_skill.name, "description": "Description"}, format="json"
        ).data["code"]
        == "name_taken"
    )
    assert (
        client.patch(path, {"tags": ["BAD TAG"]}, format="json").data["code"]
        == "invalid_tags"
    )
    assert (
        client.put(path + "labels/latest/", {"version": 1}, format="json").data["code"]
        == "invalid_label"
    )
    assert (
        client.put(
            path + "labels/production/",
            {"version": 1, "expected_version": 1},
            format="json",
        ).data["code"]
        == "label_conflict"
    )
    stale = client.post(
        path + "versions/",
        {"files": make_skill_files(), "base_version": None},
        format="json",
    )
    assert stale.status_code == 409 and stale.data["detail"]["latest_version"] == 1
    conflict = client.put(
        path + "draft/",
        {"files": [], "base_version": None, "revision": 0},
        format="json",
    )
    assert conflict.status_code == 409 and conflict.data["code"] == "draft_conflict"
    assert (
        client.post(BASE + "publish/", {"files": []}, format="json").data["code"]
        == "checks_failed"
    )
    warning_files = make_skill_files(extra=[{"path": "empty.md", "content": ""}])
    assert (
        client.post(BASE + "publish/", {"files": warning_files}, format="json").data[
            "code"
        ]
        == "warnings_unacknowledged"
    )
    assert (
        client.post(
            BASE + "import/",
            {"files": archive(make_skill_files()), "selected": "no-json"},
            format="multipart",
        ).data["code"]
        == "import_invalid"
    )
    assert (
        client.get(
            BASE + "download/",
            {"names": hub_skill.name, "tag": "support", "version": 1},
        ).data["code"]
        == "invalid_selector"
    )


def test_library_frontmatter_filter_params(
    client, hub_skill, publish_skill, make_skill_files
):
    files = make_skill_files()
    files[0]["content"] = files[0]["content"].replace(
        "---\n\n#", "metadata:\n  owner: alice\n---\n\n#"
    )
    publish_skill(hub_skill, files=files)
    query = {"frontmatter_key": "metadata.owner", "frontmatter_value": "alice"}
    listed = result(client.get(BASE, query))
    assert listed["count"] == 1 and listed["results"][0]["id"] == str(hub_skill.pk)
    for params, count in (
        ({**query, "frontmatter_op": "contains", "frontmatter_value": "ALI"}, 1),
        ({**query, "frontmatter_op": "not_equals"}, 0),
        ({**query, "frontmatter_op": "starts_with", "frontmatter_value": "AL"}, 1),
        ({**query, "frontmatter_op": "ends_with", "frontmatter_value": "CE"}, 1),
        ({"frontmatter_key": "metadata.owner", "frontmatter_op": "is_set"}, 1),
        ({"frontmatter_key": "metadata.team", "frontmatter_op": "is_not_set"}, 1),
        # Blank values count as absent.
        ({"frontmatter_key": "", "frontmatter_value": ""}, 1),
    ):
        assert result(client.get(BASE, params))["count"] == count, params
        assert library_search(client, params)["count"] == count, params
    # A frontmatter term typed into the search box travels in the search body.
    for params, count in (
        ({"search": "frontmatter.metadata.owner:ALI"}, 1),
        ({"search": "frontmatter.metadata.owner:bob"}, 0),
    ):
        assert library_search(client, params)["count"] == count, params
    for invalid in (
        {"frontmatter_key": "bad key", "frontmatter_value": "x"},
        {"frontmatter_key": "metadata.1", "frontmatter_value": "x"},
        {"frontmatter_key": "-1", "frontmatter_value": "x"},
        {"frontmatter_key": "1_0", "frontmatter_value": "x"},
        {"frontmatter_key": "a.b.c.d.e", "frontmatter_value": "x"},
        {"frontmatter_key": "a" * 64 + "." + "b" * 64, "frontmatter_value": "x"},
        {"frontmatter_key": "metadata.owner", "frontmatter_value": "x" * 201},
        {"frontmatter_op": "equals", "frontmatter_value": "alice"},
        {"frontmatter_key": "metadata.owner", "frontmatter_op": "equals"},
        {
            "frontmatter_key": "metadata.owner",
            "frontmatter_op": "is_set",
            "frontmatter_value": "x",
        },
        {"frontmatter_key": "metadata.owner", "frontmatter_op": "starts_with"},
        {**query, "frontmatter_op": "not_starts_with"},
        {**query, "frontmatter_op": "not_ends_with"},
        {"name": "unknown-selector"},
        {"used_by_agent_id": "unknown"},
        {"no_runtime_load_days": 0},
        {"no_runtime_load_days": 31},
        {"latest_test_failed": "sometimes"},
    ):
        for response in (
            client.get(BASE, invalid),
            client.post(SEARCH, invalid, format="json"),
        ):
            assert (
                response.status_code == 400
                and response.data["code"] == "invalid_selector"
            ), invalid
    for invalid in (
        {"content_search": ""},
        {"content_search": " ab "},
        {"content_search": "x" * 129},
        {"content_search": "two" + chr(10) + "lines"},
        {"search": " ".join(["frontmatter.metadata.owner:a"] * 6)},
    ):
        response = client.post(SEARCH, invalid, format="json")
        assert (
            response.status_code == 400 and response.data["code"] == "invalid_selector"
        ), invalid
    # File-text search was never part of a released GET: refused there outright.
    moved = client.get(BASE, {"content_search": "handoff"})
    assert moved.status_code == 400 and moved.data["code"] == "library_search_moved"
    # Agent contexts share LibraryQuery and have no frontmatter to filter.
    assert set(SkillLibraryQuery().fields) - set(LibraryQuery().fields) == {
        "frontmatter_key",
        "frontmatter_op",
        "frontmatter_value",
        "latest_test_failed",
        "no_runtime_load_days",
        "regressed_after_last_label_move",
        "used_by_agent_id",
    }
    # The search body takes every GET field, plus the typed text.
    assert set(SkillLibrarySearchRequest().fields) == set(
        SkillLibraryQuery().fields
    ) | {
        "search",
        "content_search",
    }


def test_library_content_is_list_only(
    client, hub_skill, make_skill_files, publish_skill
):
    files = make_skill_files(
        extra=[{"path": "references/card.md", "content": "Handoff"}]
    )
    publish_skill(hub_skill, files=files)
    plain = result(client.get(BASE))
    assert "content_matches" not in plain["results"][0]
    assert "content_matches" not in result(client.get(BASE + str(hub_skill.pk) + "/"))
    found = library_search(client, {"content_search": "  handoff  "})
    assert found["count"] == 1 and found["stats"] == plain["stats"]
    assert found["content_search_incomplete"] is False
    assert found["content_search_withheld"] == 0
    assert "content_search_incomplete" not in plain
    assert "content_search_withheld" not in plain
    assert found["results"][0]["content_matches"] == [
        {"path": "references/card.md", "version": 1, "snippet": "Match in file"}
    ]
    assert (
        result(client.get(BASE, {"used_by_agent_id": str(uuid.uuid4())}))["count"] == 0
    )


def test_content_row_stays_on_matched_version_after_page_selection(
    client, hub_skill, publish_skill, make_skill_files, monkeypatch
):
    card = {"path": "references/card.md", "content": "Handoff"}
    publish_skill(hub_skill, files=make_skill_files(extra=[card]))
    materialize = views.page

    def publish_after_page(queryset, query):
        selected = materialize(queryset, query)
        publish_skill(hub_skill, files=make_skill_files(body="Replacement"))
        return selected

    monkeypatch.setattr(views, "page", publish_after_page)
    (row,) = library_search(client, {"content_search": "handoff"})["results"]
    assert row["latest_version"] == 1 and row["file_count"] == 2
    assert row["content_matches"] == [
        {"path": card["path"], "version": 1, "snippet": "Match in file"}
    ]


def test_library_facets_intersect_before_paging_and_leave_stats_alone(
    client,
    organization,
    workspace,
    hub_actor,
    hub_skill,
    publish_skill,
    make_skill_files,
):
    other = create_skill(
        organization=organization,
        workspace=workspace,
        actor=hub_actor,
        name="a-guide",
        description=hub_skill.description,
        tags=["support"],
    )
    publish_skill(other)
    publish_skill(hub_skill, files=make_skill_files(body="Unique handoff"))
    query = {"page": 1, "page_size": 1, "sort": "name", "order": "asc"}
    plain = result(client.get(BASE, query))
    assert plain["results"][0]["id"] == str(other.pk) and plain["count"] == 2
    with patch(
        "model_hub.services.skills_hub.runtime_api.library_evidence_ids"
    ) as runtime:

        def eligible(**kwargs):
            ids = list(kwargs["candidate_ids"])
            assert ids == [hub_skill.pk]
            assert kwargs["no_runtime_load_days"] == 7 and kwargs["regressed"]
            return ids

        runtime.side_effect = eligible
        filtered = library_search(
            client,
            {
                **query,
                "tag": "support",
                "content_search": "handoff",
                "no_runtime_load_days": 7,
                "regressed_after_last_label_move": True,
                "frontmatter_key": "name",
                "frontmatter_op": "starts_with",
                "frontmatter_value": "help",
            },
        )
    runtime.assert_called_once()
    assert filtered["count"] == filtered["total_pages"] == 1
    assert filtered["results"][0]["id"] == str(hub_skill.pk)
    assert filtered["stats"] == plain["stats"]


def test_library_search_does_not_match_sensitive_values(
    client, hub_skill, make_skill_files, publish_skill
):
    # A provider key that only YAML decoding reveals, repeated in another file.
    value = "ghp_" + "syntheticexample0123456789"
    reference = {
        "path": f"references/{value}.md",
        "content": "handoff " + "é" * 68 + value + "b" * 180,
    }
    files = make_skill_files(extra=[reference])
    files[0]["content"] = files[0]["content"].replace(
        "---\n\n#", f'metadata: {{reference: "\\x67{value[1:]}"}}\n---\n\n#'
    )
    publish_skill(hub_skill, files=files)
    assert library_search(client, {"content_search": value[6:14]})["count"] == 0
    found = library_search(client, {"content_search": "handoff"})
    assert found["content_search_withheld"] == 0
    matched = found["results"][0]["content_matches"]
    assert matched[0]["path"] == "[redacted path]"
    assert value[1:8] not in json.dumps(matched)


def test_library_search_redacts_a_header_credential_without_withholding(
    client, hub_skill, make_skill_files, publish_skill
):
    value = "AbCd" + "0123EfGh4567IjKl89Mn"
    files = make_skill_files(
        extra=[{"path": "references/notes.md", "content": f"handoff {value}"}]
    )
    files[0]["content"] = files[0]["content"].replace(
        "---\n\n#", f'metadata: {{api_key: "\\x41{value[1:]}"}}\n---\n\n#'
    )
    publish_skill(hub_skill, files=files)
    found = library_search(client, {"content_search": "handoff"})
    assert found["count"] == 1
    assert found["content_search_withheld"] == 0
    assert found["content_search_incomplete"] is False
    matched = found["results"][0]["content_matches"]
    assert value[1:8] not in json.dumps(matched)


def test_library_search_counts_a_release_with_unreadable_files_as_withheld(
    client, hub_skill, make_skill_files, publish_skill
):
    broken = {"path": "references/broken.json", "content": '{"note": "handoff"'}
    publish_skill(hub_skill, files=make_skill_files(extra=[broken]))
    found = library_search(client, {"content_search": "handoff"})
    assert found["count"] == 0
    assert found["content_search_incomplete"] is True
    assert found["content_search_withheld"] == 1


def test_library_search_counts_a_release_with_credential_like_text_as_withheld(
    client,
    organization,
    workspace,
    hub_actor,
    hub_skill,
    publish_skill,
    make_skill_files,
):
    config = {
        "path": "references/settings.yaml",
        "content": '"password": true horse battery staple\n',
    }
    publish_skill(hub_skill, files=make_skill_files(extra=[config]))
    other = create_skill(
        organization=organization,
        workspace=workspace,
        actor=hub_actor,
        name="a-guide",
        description=hub_skill.description,
        tags=[],
    )
    publish_skill(other, files=make_skill_files(other.name, body="Unique handoff"))
    found = library_search(client, {"content_search": "unique handoff"})
    assert [row["id"] for row in found["results"]] == [str(other.pk)]
    assert found["content_search_withheld"] == 1
    assert found["content_search_incomplete"] is True


@pytest.mark.parametrize(
    ("field", "extension"),
    [
        ("password", "json"),
        ("api_key", "json"),
        ("accessToken", "txt"),
        ("clientSecret", "md"),
    ],
)
def test_reference_json_masks_complete_value_before_matching(
    client, hub_skill, make_skill_files, publish_skill, field, extension
):
    value = "café-only.long-tail!42"
    content = json.dumps(
        {"padding": "x" * 180, "entry": {field: value, "note": "handoff " + value}},
        ensure_ascii=False,
    )
    # An escaped JSON string in the credential field and literal Unicode in the copy.
    content = content.replace(value, json.dumps(value)[1:-1], 1)
    if extension != "json":
        # No filename hint and no raw token/secret suffix to match.
        content = content.replace(
            field, field[:-1] + r"\u00" + format(ord(field[-1]), "02x")
        )
    publish_skill(
        hub_skill,
        files=make_skill_files(
            extra=[{"path": f"references/{value}.{extension}", "content": content}]
        ),
    )
    for phrase in ("long-tail", json.dumps("café")[1:-1]):
        assert library_search(client, {"content_search": phrase})["count"] == 0
    (row,) = library_search(client, {"content_search": "handoff"})["results"]
    (hit,) = row["content_matches"]
    assert hit["path"] == "[redacted path]" and "handoff" in hit["snippet"]
    assert "caf" not in hit["snippet"] and "long-tail" not in hit["snippet"]


@pytest.mark.parametrize("quote", ["", "'", '"'])
def test_reference_assignment_masks_punctuated_scalar_and_copies(
    client, hub_skill, make_skill_files, publish_skill, quote
):
    prefix = "AbCd" + "0123EfGh4567IjKl89Mn"
    value = prefix + ".private-tail!42"
    files = make_skill_files(
        extra=[
            {
                "path": "references/settings.yaml",
                "content": f"password: {quote}{value}{quote}\n",
            },
            {"path": f"references/{value}.txt", "content": f"handoff {value}"},
        ]
    )
    publish_skill(hub_skill, files=files)
    assert library_search(client, {"content_search": "private-tail"})["count"] == 0
    found = library_search(client, {"content_search": "handoff"})
    assert found["content_search_withheld"] == 0
    (row,) = found["results"]
    (hit,) = row["content_matches"]
    assert hit["path"] == "[redacted path]" and "handoff" in hit["snippet"]
    assert prefix not in hit["snippet"] and "private-tail" not in hit["snippet"]


def test_library_query_text_is_not_logged():
    from tfc.logging.middleware import CallbackRequestMiddleware

    factory = APIRequestFactory()
    for name in ("search", "content_search"):
        request = factory.get(BASE, {name: MARKER, "page": 1})
        assert CallbackRequestMiddleware.format_request(request) == "GET " + BASE
    posted = factory.post(f"{SEARCH}?page=1", {"search": MARKER}, format="json")
    assert CallbackRequestMiddleware.format_request(posted) == "POST " + SEARCH
    # Path-scoped: another collection's search parameter is still logged.
    other = factory.get(BASE + "contexts/", {"search": MARKER})
    assert MARKER in CallbackRequestMiddleware.format_request(other)


def test_get_list_and_post_search_return_the_same_page(
    client, organization, workspace, hub_actor, hub_skill, publish_skill
):
    other = create_skill(
        organization=organization,
        workspace=workspace,
        actor=hub_actor,
        name="a-guide",
        description=hub_skill.description,
        tags=["support"],
    )
    publish_skill(other)
    publish_skill(hub_skill, labels=["production"])
    for query in (
        {},
        {"page": 2, "page_size": 1, "sort": "name", "order": "asc"},
        {"tag": "support", "label": "production"},
        {
            "frontmatter_key": "name",
            "frontmatter_op": "starts_with",
            "frontmatter_value": "help",
        },
        {"used_by_agent_id": str(uuid.uuid4())},
    ):
        listed = client.get(BASE, query)
        searched = client.post(SEARCH, query, format="json")
        assert listed.status_code == searched.status_code == 200, query
        assert listed.json() == searched.json(), query
    assert (
        result(client.get(BASE, {"tag": "support", "label": "production"}))["count"]
        == 1
    )


def test_post_search_returns_the_selector_result_and_its_withheld_count(
    client,
    user,
    organization,
    workspace,
    hub_actor,
    hub_skill,
    publish_skill,
    make_skill_files,
):
    broken = {"path": "references/broken.json", "content": '{"note": "handoff"'}
    publish_skill(hub_skill, files=make_skill_files(extra=[broken]))
    other = create_skill(
        organization=organization,
        workspace=workspace,
        actor=hub_actor,
        name="a-guide",
        description=hub_skill.description,
        tags=[],
    )
    publish_skill(other, files=make_skill_files(other.name, body="Unique handoff"))
    body = {"search": "support request", "content_search": "handoff"}
    found = library_search(client, body)
    evidence = LibraryEvidence(
        SkillPrincipal(
            SkillScope(organization.pk, workspace.pk), user.pk, None, "human"
        )
    )
    expected = list(list_skills(organization, workspace, evidence=evidence, **body))
    assert [row["id"] for row in found["results"]] == [
        str(skill.pk) for skill in expected
    ]
    assert [row["id"] for row in found["results"]] == [str(other.pk)]
    assert found["content_search_withheld"] == evidence.content_skipped == 1
    assert found["content_search_incomplete"] is True


def test_get_library_name_search_follows_the_compatibility_switch(
    client, hub_skill, make_skill_files, publish_skill
):
    """The one place GET name search is pinned: flip the switch, then this test."""
    # "Handoff" is only in this file: not in the name, description or tags.
    card = {"path": "references/card.md", "content": "Handoff"}
    publish_skill(hub_skill, files=make_skill_files(extra=[card]))
    response = client.get(BASE, {"search": MARKER})
    assert MARKER not in response.content.decode()
    if LIBRARY_GET_ACCEPTS_SEARCH:
        assert result(response)["count"] == 0
        listed = client.get(BASE, {"search": "help"})
        assert result(listed)["count"] == 1
        assert "content_matches" not in result(listed)["results"][0]
        assert (
            listed.json()
            == client.post(SEARCH, {"search": "help"}, format="json").json()
        )
        # As released, GET search never reads file text.
        by_name = result(client.get(BASE, {"search": "handoff"}))
        assert by_name["count"] == 0
        assert "content_search_withheld" not in by_name
        assert "content_search_incomplete" not in by_name
        assert all("content_matches" not in row for row in by_name["results"])
        # The same text in the POST body's content_search does find the file.
        found = library_search(client, {"content_search": "handoff"})
        assert [row["id"] for row in found["results"]] == [str(hub_skill.pk)]
        assert found["results"][0]["content_matches"] == [
            {"path": "references/card.md", "version": 1, "snippet": "Match in file"}
        ]
    else:
        assert response.status_code == 400
        assert response.data["code"] == "library_search_moved"


def test_get_list_refuses_file_text_search_without_echoing_it(client, hub_skill):
    for query in (
        {"content_search": MARKER},
        {"content_search": ""},
        {"content_search": MARKER, "sort": MARKER, "page": 1},
    ):
        response = client.get(BASE, query)
        assert response.status_code == 400, query
        assert response.data["code"] == "library_search_moved", query
        assert "/model-hub/skills/search/" in response.data["message"]
        assert MARKER not in response.content.decode(), query


@pytest.mark.parametrize(
    "body",
    [
        {"sort": MARKER},
        {"order": MARKER},
        {
            "frontmatter_key": "metadata.owner",
            "frontmatter_op": MARKER,
            "frontmatter_value": "x",
        },
        {"used_by_agent_id": MARKER},
        {"content_search": ""},
        {"content_search": MARKER + "x" * 129},
        {"content_search": MARKER + chr(10) + "tail"},
        {"frontmatter_key": MARKER + " key", "frontmatter_value": "x"},
        {"frontmatter_key": "metadata.owner", "frontmatter_value": MARKER * 10},
        {"page": MARKER},
        {"latest_test_failed": MARKER},
        {"no_runtime_load_days": MARKER},
        {MARKER: "x"},
        {"name": MARKER},
        {"search": " ".join(["frontmatter.metadata.owner:" + MARKER] * 6)},
        [MARKER],
    ],
)
def test_post_search_refusals_never_echo_a_value(client, hub_skill, body):
    response = client.post(SEARCH, body, format="json")
    assert response.status_code == 400, response.data
    assert response.data["code"] == "invalid_selector"
    assert MARKER not in response.content.decode()


@pytest.mark.parametrize(
    "query",
    [
        {"sort": MARKER},
        {"used_by_agent_id": MARKER},
        {
            "frontmatter_key": "metadata.owner",
            "frontmatter_op": MARKER,
            "frontmatter_value": "x",
        },
        {MARKER: "x"},
    ],
)
def test_get_list_refusals_never_echo_a_value(client, hub_skill, query):
    response = client.get(BASE, query)
    assert response.status_code == 400, response.data
    assert response.data["code"] == "invalid_selector"
    assert MARKER not in response.content.decode()


def test_post_search_takes_no_query_string(client, hub_skill):
    response = client.post(
        f"{SEARCH}?search={MARKER}", {"search": "help"}, format="json"
    )
    assert response.status_code == 400
    assert response.data["code"] == "invalid_selector"
    assert MARKER not in response.content.decode()
    assert library_search(client, {"search": "help"})["count"] == 1


def test_stale_discard_keeps_newer_draft(client, hub_skill, make_skill_files):
    path = BASE + str(hub_skill.pk) + "/draft/"
    seen = result(client.get(path))["revision"]
    newer = result(
        client.put(
            path,
            {"files": make_skill_files(), "base_version": None, "revision": seen},
            format="json",
        )
    )
    # The revision is a required query parameter; the body stays empty.
    for bad in ("", "?revision=", "?revision=abc", "?revision=-1"):
        refused = client.delete(path + bad, {}, format="json")
        assert refused.status_code == 400, (bad, refused.data)
        assert refused.data["code"] == "invalid_selector"
    # A revision in the body is refused even next to a valid query revision.
    in_body = client.delete(
        f"{path}?revision={newer['revision']}",
        {"revision": newer["revision"]},
        format="json",
    )
    assert in_body.status_code == 400 and in_body.data["code"] == "invalid_selector"
    still = result(client.get(path))
    assert still["revision"] == newer["revision"]
    assert still["files"] == make_skill_files()
    stale = client.delete(f"{path}?revision={seen}", {}, format="json")
    assert stale.status_code == 409 and stale.data["code"] == "draft_conflict"
    assert stale.data["detail"]["revision"] == newer["revision"]
    kept = result(client.get(path))
    assert kept["revision"] == newer["revision"]
    assert kept["files"] == make_skill_files()
    current = client.delete(f"{path}?revision={newer['revision']}", {}, format="json")
    assert current.status_code == 204
    assert client.get(path).data["code"] == "draft_not_found"
    # Retrying after a lost 204 finds no live draft to erase, so it stays harmless.
    retry = client.delete(f"{path}?revision={newer['revision']}", {}, format="json")
    assert retry.status_code == 204


@pytest.mark.parametrize("view,method", ALL_VIEWS)
def test_every_endpoint_requires_authentication(view, method):
    request = getattr(APIRequestFactory(), method)(BASE, {}, format="json")
    response = view.as_view()(request)
    assert response.status_code == 401


def test_import_partial_failure_and_invalid_selection(client, make_skill_files):
    files = [
        {"path": "good/" + file["path"], "content": file["content"]}
        for file in make_skill_files("good-skill")
    ] + [{"path": "bad/SKILL.md", "content": "Missing frontmatter."}]
    preview = result(
        client.post(
            BASE + "import/preview/", {"files": archive(files)}, format="multipart"
        )
    )
    keys = [item["key"] for item in preview["bundles"]]
    response = result(
        client.post(
            BASE + "import/",
            {"files": archive(files), "selected": json.dumps(keys)},
            format="multipart",
        )
    )
    assert len(response["created"]) == 1 and len(response["failed"]) == 1
    assert response["failed"][0]["code"] == "checks_failed"
    invalid = client.post(
        BASE + "import/",
        {"files": archive(files), "selected": '["absent"]'},
        format="multipart",
    )
    assert invalid.status_code == 400 and invalid.data["code"] == "import_invalid"
    changed = make_skill_files("good-skill", body="Changed instructions.")
    preview = result(
        client.post(
            BASE + "import/preview/", {"files": archive(changed)}, format="multipart"
        )
    )
    assert preview["bundles"][0]["status"] == "changed"
    imported = result(
        client.post(
            BASE + "import/",
            {
                "files": archive(changed),
                "selected": json.dumps([preview["bundles"][0]["key"]]),
            },
            format="multipart",
        )
    )
    assert imported["updated"][0]["version"] == 2


def test_checks_report_invalid_text_without_drf_rewriting(client, make_skill_files):
    files = make_skill_files(extra=[{"path": "bad.txt", "content": "bad\u0000text"}])
    response = result(client.post(BASE + "checks/", {"files": files}, format="json"))
    assert any(item["code"] == "file_not_text" for item in response["items"])
    blocked = client.post(BASE + "publish/", {"files": files}, format="json")
    assert blocked.status_code == 422 and blocked.data["code"] == "checks_failed"


def test_upload_size_checked_before_read():
    upload = SimpleUploadedFile("large.zip", b"synthetic")
    upload.size = views.limits.MAX_ZIP_BYTES + 1
    with patch.object(upload.file, "read", side_effect=AssertionError("must not read")):
        with pytest.raises(views.SkillsHubError) as error:
            views.parse_uploads([upload])
    assert error.value.code == "payload_too_large"
