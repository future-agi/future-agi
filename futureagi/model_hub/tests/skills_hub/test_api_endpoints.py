"""Exercise every Skills route through real credentials and tenant boundaries."""

import io
import json
import uuid
import zipfile
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from accounts.authentication import generate_encrypted_message
from accounts.models import OrgApiKey
from accounts.models.auth_token import AuthToken
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from model_hub.models.skills_hub import (
    HubSkill,
    HubSkillBlob,
    HubSkillLabelEvent,
    HubSkillUsageDaily,
    HubSkillVersion,
)
from model_hub.models.skills_hub_v12 import HubSkillContextQuarantine
from model_hub.serializers.skills_hub import (
    LibraryQuery,
    SkillLibraryQuery,
    SkillsConflictError,
)
from model_hub.services.skills_hub import limits
from model_hub.services.skills_hub.packages import manifest_digest
from model_hub.services.skills_hub.versions import create_skill
from model_hub.views import skills_hub as views
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db
BASE = "/model-hub/skills/"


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
    assert result(client.get(BASE, {"search": "not-present"}))["stats"]["total"] == 1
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
    key = credentials[1]
    # The web page reads files with the person's sign-in token: not a fetch.
    api = 4 if key else 3
    assert summary["by_channel"] == {"api": api, "download": 2, "mcp": 0}
    assert set(HubSkillUsageDaily.objects.values_list("consumer_key", flat=True)) == {
        f"key:{key.pk}" if key else f"user:{hub_skill.created_by_id}"
    }


def test_opening_a_skill_on_the_web_page_is_not_a_fetch(
    client, credentials, hub_skill, publish_skill
):
    publish_skill(hub_skill)
    path = f"{BASE}{hub_skill.pk}/versions/1/files/"
    for _ in range(2):
        result(client.get(path, {"path": "SKILL.md", "offset": 0}))

    # An API key is a tool's or an agent's; a sign-in token is a person's page.
    fetches = 2 if credentials[1] else 0
    listed = result(client.get(BASE))
    assert [row["fetches_7d"] for row in listed["results"]] == [fetches]
    assert result(client.get(f"{BASE}{hub_skill.pk}/usage/"))["total"] == fetches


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


def test_replace_version_labels_route_shape_history_and_actor(
    client, credentials, hub_skill, publish_skill, make_skill_files
):
    publish_skill(hub_skill, labels=["staging"])
    publish_skill(
        hub_skill, files=make_skill_files(body="Next procedure"), labels=["canary"]
    )
    hub_skill.refresh_from_db()
    revision = hub_skill.release_revision
    version = hub_skill.versions.get(number=2)
    path = BASE + str(hub_skill.pk) + "/"
    body = result(
        client.put(
            path + "versions/2/labels/",
            {
                "labels": ["staging", "qa"],
                "expected_release_revision": revision,
                "expected_digest": version.digest,
                "note": "Tidy up",
            },
            format="json",
        )
    )
    assert body == {
        "version": {
            "id": str(version.pk),
            "number": 2,
            "digest": version.digest,
        },
        "labels": ["qa", "staging"],
        "added": ["qa"],
        "moved": [{"label": "staging", "from_version": 1}],
        "removed": ["canary"],
        "unchanged": [],
        "release_revision": revision + 3,
        "changed": True,
    }
    listed = result(client.get(path + "labels/"))
    assert {row["name"]: row["version"] for row in listed} == {"qa": 2, "staging": 2}
    key = credentials[1]
    for label, from_version, to_version in (("staging", 1, 2), ("canary", 2, None)):
        latest = result(client.get(path + "labels/history/", {"label": label}))[
            "results"
        ][0]
        assert (latest["from_version"], latest["to_version"]) == (
            from_version,
            to_version,
        )
        assert latest["note"] == "Tidy up"
        assert latest["actor"]["kind"] == ("api_key" if key else "user")
        assert latest["actor"]["id"] == str(key.pk if key else hub_skill.created_by_id)
    # The same list again is a no-op: nothing is written and the revision holds.
    again = result(
        client.put(
            path + "versions/2/labels/",
            {"labels": ["staging", "qa"], "expected_release_revision": revision + 3},
            format="json",
        )
    )
    assert again["changed"] is False and again["unchanged"] == ["qa", "staging"]
    assert again["release_revision"] == revision + 3


def test_replace_version_labels_refusals_write_nothing(
    client, hub_skill, publish_skill, make_skill_files
):
    publish_skill(hub_skill, labels=["production"])
    publish_skill(
        hub_skill, files=make_skill_files(body="Next procedure"), labels=["canary"]
    )
    hub_skill.protected_label_names = ["production"]
    hub_skill.save(update_fields=["protected_label_names"])
    hub_skill.refresh_from_db()
    revision = hub_skill.release_revision
    valid = {"expected_release_revision": revision}

    def put(payload, number=2):
        return client.put(
            BASE + str(hub_skill.pk) + f"/versions/{number}/labels/",
            payload,
            format="json",
        )

    refused = put({**valid, "labels": ["production"]})
    assert refused.status_code == 403
    assert refused.data["code"] == "protected_labels_not_settable"
    assert refused.data["detail"] == {
        "protected_labels": ["production"],
        "release_revision": revision,
    }
    stale = put({"labels": ["qa"], "expected_release_revision": revision + 1})
    assert stale.status_code == 409 and stale.data["code"] == "release_conflict"
    assert stale.data["detail"] == {"release_revision": revision}
    digest = put({**valid, "labels": ["qa"], "expected_digest": "sha256:" + "0" * 64})
    assert digest.status_code == 409 and digest.data["code"] == "candidate_changed"
    missing_version = put({**valid, "labels": ["qa"]}, number=9)
    assert missing_version.status_code == 404
    assert missing_version.data["code"] == "version_not_found"
    # A missing revision is a validation error over HTTP; 428 is the service's.
    too_many = [f"label-{index:02}" for index in range(21)]
    for payload, status, code in (
        ({"labels": ["qa"]}, 400, "invalid_selector"),
        ({"labels": ["qa"], "expected_release_revision": -1}, 400, "invalid_selector"),
        ({**valid, "labels": ["qa"], "extra": 1}, 400, "invalid_selector"),
        (valid, 400, "invalid_label"),
        ({**valid, "labels": "qa"}, 400, "invalid_label"),
        ({**valid, "labels": ["latest"]}, 400, "invalid_label"),
        ({**valid, "labels": ["Bad"]}, 400, "invalid_label"),
        ({**valid, "labels": ["qa", "qa"]}, 400, "invalid_label"),
        ({**valid, "labels": too_many}, 400, "invalid_label"),
        ({**valid, "labels": ["qa"], "note": "n" * 501}, 413, "payload_too_large"),
    ):
        response = put(payload)
        assert response.status_code == status, (payload, response.data)
        assert response.data["code"] == code, (payload, response.data)
    pointers = {
        row.name: row.version.number
        for row in hub_skill.labels.select_related("version")
    }
    assert pointers == {"production": 1, "canary": 2}
    assert hub_skill.label_events.count() == 2
    hub_skill.refresh_from_db()
    assert hub_skill.release_revision == revision
    # An agent context is not a leaf skill, so its id is unknown to this route.
    HubSkill.no_workspace_objects.filter(pk=hub_skill.pk).update(
        kind=HubSkill.Kind.AGENT_CONTEXT
    )
    hidden = put({**valid, "labels": ["qa"]})
    assert hidden.status_code == 404 and hidden.data["code"] == "skill_not_found"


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


def push(client, files, status=201, **extra):
    return result(
        client.post(BASE + "publish/", {"files": files, **extra}, format="json"), status
    )


def stale(response):
    assert response.status_code == 409, response.data
    assert response.data["code"] == "stale_base"
    # The body must stay valid against the documented 409 conflict contract.
    declared = SkillsConflictError(data=response.data)
    assert declared.is_valid(), declared.errors
    return response.data["detail"]


def row_counts(workspace):
    """Every row a push can write, counted without relying on ambient scope."""
    return {
        "skills": HubSkill.no_workspace_objects.filter(workspace=workspace).count(),
        "versions": HubSkillVersion.objects.filter(skill__workspace=workspace).count(),
        "blobs": HubSkillBlob.objects.filter(
            organization_id=workspace.organization_id
        ).count(),
        "label_events": HubSkillLabelEvent.objects.filter(
            skill__workspace=workspace
        ).count(),
    }


def as_non_admin_writer(user, organization, workspace):
    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    ).update(role=OrganizationRoles.MEMBER, level=Level.MEMBER)
    WorkspaceMembership.no_workspace_objects.filter(
        user=user, workspace=workspace
    ).update(role=OrganizationRoles.WORKSPACE_MEMBER, level=Level.WORKSPACE_MEMBER)


def test_push_with_matching_head_publishes_or_is_unchanged(client, make_skill_files):
    first = push(client, make_skill_files())["version"]
    files = make_skill_files(body="A changed instruction.")
    second = push(
        client,
        files,
        expected_head_version=first["number"],
        expected_head_digest=first["digest"],
    )
    assert second["version"]["number"] == 2 and not second["unchanged"]
    same = push(
        client,
        files,
        status=200,
        expected_head_version=2,
        expected_head_digest=second["version"]["digest"],
    )
    assert same["unchanged"] and same["version"]["id"] == second["version"]["id"]
    # Each field may be sent alone.
    third = push(
        client,
        make_skill_files(body="A third instruction."),
        expected_head_digest=second["version"]["digest"],
    )
    assert third["version"]["number"] == 3


def test_push_with_stale_head_conflicts_and_writes_nothing(
    client, workspace, make_skill_files
):
    first = push(client, make_skill_files(), tags=["help"])
    second = push(client, make_skill_files(body="A second instruction."))
    path = BASE + first["skill"]["id"] + "/"
    before = row_counts(workspace)
    files = make_skill_files(body="A third instruction.")
    detail = stale(
        client.post(
            BASE + "publish/",
            {
                "files": files,
                "tags": ["billing"],
                "labels": ["staging"],
                "expected_head_version": 1,
            },
            format="json",
        )
    )
    assert detail == {
        "base_version": 1,
        "expected_head_digest": None,
        "latest_version": 2,
        "latest_digest": second["version"]["digest"],
        "candidate_digest": manifest_digest(files),
        "release_revision": second["release_revision"],
    }
    for expectation in (
        # Digest alone.
        {"expected_head_digest": first["version"]["digest"]},
        # Version matches but the digest does not.
        {
            "expected_head_version": 2,
            "expected_head_digest": first["version"]["digest"],
        },
        # Digest matches but the version does not.
        {
            "expected_head_version": 1,
            "expected_head_digest": second["version"]["digest"],
        },
        # Null requires that nothing is published yet.
        {"expected_head_version": None},
        {"expected_head_digest": None},
    ):
        conflict = stale(
            client.post(
                BASE + "publish/",
                {"files": files, "tags": ["billing"], **expectation},
                format="json",
            )
        )
        assert conflict["latest_version"] == 2, expectation
    assert row_counts(workspace) == before
    skill = result(client.get(path))
    assert skill["tags"] == ["help"] and skill["latest_version"] == 2
    assert result(client.get(path + "labels/")) == []


def test_push_head_check_on_new_name_creates_no_identity(
    client, workspace, make_skill_files
):
    files = make_skill_files("fresh-desk")
    before = row_counts(workspace)
    detail = stale(
        client.post(
            BASE + "publish/",
            {"files": files, "tags": ["help"], "expected_head_version": 3},
            format="json",
        )
    )
    assert detail["latest_version"] is None and detail["latest_digest"] is None
    assert detail["base_version"] == 3
    assert row_counts(workspace) == before
    assert not HubSkill.no_workspace_objects.filter(
        workspace=workspace, name="fresh-desk"
    ).exists()
    created = push(client, files, expected_head_version=None, expected_head_digest=None)
    assert created["version"]["number"] == 1
    assert created["version"]["digest"] == manifest_digest(files)


def test_push_retry_after_lost_response_finds_the_files_at_head(
    client, make_skill_files
):
    first = push(client, make_skill_files())["version"]
    body = {
        "files": make_skill_files(body="A retried instruction."),
        "expected_head_version": 1,
        "expected_head_digest": first["digest"],
    }
    published = result(client.post(BASE + "publish/", body, format="json"), 201)
    detail = stale(client.post(BASE + "publish/", body, format="json"))
    # Equal digests say the requested files are already at head and the retry
    # wrote nothing. They are not a receipt: see the two-writer test below.
    assert (
        detail["latest_digest"]
        == detail["candidate_digest"]
        == published["version"]["digest"]
    )
    assert detail["latest_version"] == 2
    path = BASE + published["skill"]["id"] + "/versions/"
    assert result(client.get(path))["count"] == 2


def test_equal_head_digest_is_not_a_receipt_for_the_request(client, make_skill_files):
    first = push(client, make_skill_files())
    files = make_skill_files(body="The same reviewed instruction.")
    guard = {
        "expected_head_version": 1,
        "expected_head_digest": first["version"]["digest"],
    }
    winner = push(client, files, labels=["staging"], **guard)
    # A second writer sends identical files but asks for a different label.
    detail = stale(
        client.post(
            BASE + "publish/",
            {"files": files, "labels": ["canary"], "tags": ["other"], **guard},
            format="json",
        )
    )
    assert detail["latest_digest"] == detail["candidate_digest"]
    assert detail["latest_digest"] == winner["version"]["digest"]
    # The loser's requested effects never committed despite the equal digests.
    path = BASE + first["skill"]["id"] + "/"
    labels = result(client.get(path + "labels/"))
    assert [label["name"] for label in labels] == ["staging"]
    assert result(client.get(path))["tags"] == []


def test_head_digest_detects_an_archived_and_reused_name(
    client, workspace, make_skill_files
):
    original = push(client, make_skill_files())
    pulled = original["version"]
    path = BASE + original["skill"]["id"] + "/"
    assert client.delete(path, {}, format="json").status_code == 204
    # A different skill now owns the name; its numbering starts again at 1.
    replacement = push(client, make_skill_files(body="Unrelated replacement."))
    assert replacement["skill"]["id"] != original["skill"]["id"]
    assert replacement["version"]["number"] == pulled["number"] == 1
    before = row_counts(workspace)
    detail = stale(
        client.post(
            BASE + "publish/",
            {
                "files": make_skill_files(body="Edited from the archived skill."),
                "expected_head_version": pulled["number"],
                "expected_head_digest": pulled["digest"],
            },
            format="json",
        )
    )
    assert detail["latest_version"] == 1
    assert detail["latest_digest"] == replacement["version"]["digest"]
    assert row_counts(workspace) == before


def test_release_conflict_also_reports_a_supplied_head(
    client, workspace, make_skill_files
):
    first = push(client, make_skill_files())
    pulled = first["version"]
    # Another publisher advances the head and moves the protected label.
    second = push(
        client,
        make_skill_files(body="A second instruction."),
        labels=["production"],
        expected_release_revision=first["release_revision"],
    )
    assert second["release_revision"] != first["release_revision"]
    before = row_counts(workspace)
    files = make_skill_files(body="A stale edit.")
    body = {
        "files": files,
        "labels": ["production"],
        "expected_release_revision": first["release_revision"],
    }
    plain = client.post(BASE + "publish/", body, format="json")
    assert plain.status_code == 409 and plain.data["code"] == "release_conflict"
    # Callers that send no head precondition keep the existing detail.
    assert plain.data["detail"] == {"release_revision": second["release_revision"]}
    expected = {
        "base_version": 1,
        "expected_head_digest": pulled["digest"],
        "latest_version": 2,
        "latest_digest": second["version"]["digest"],
        "candidate_digest": manifest_digest(files),
        "release_revision": second["release_revision"],
    }
    for dry_run in (False, True):
        response = client.post(
            BASE + "publish/",
            {
                **body,
                "expected_head_version": 1,
                "expected_head_digest": pulled["digest"],
                "dry_run": dry_run,
            },
            format="json",
        )
        assert response.status_code == 409, response.data
        assert response.data["code"] == "release_conflict"
        assert response.data["detail"] == expected
        declared = SkillsConflictError(data=response.data)
        assert declared.is_valid(), declared.errors
    assert row_counts(workspace) == before


def test_push_authorization_decides_before_the_head_check(
    client, user, organization, workspace, make_skill_files
):
    # Push-created identities protect production by default.
    first = push(client, make_skill_files())
    push(client, make_skill_files(body="A second instruction."))
    as_non_admin_writer(user, organization, workspace)
    before = row_counts(workspace)
    for dry_run, files, expected_head_version in (
        (False, make_skill_files(body="A third instruction."), 1),
        (True, make_skill_files(body="A third instruction."), 1),
        # A dry run on a new name applies the new-identity protection too.
        (True, make_skill_files("fresh-desk"), 7),
        # So does a real push on a new name, which inserts no identity first.
        (False, make_skill_files("fresh-desk"), 7),
    ):
        response = client.post(
            BASE + "publish/",
            {
                "files": files,
                "labels": ["production"],
                "expected_release_revision": first["release_revision"],
                "expected_head_version": expected_head_version,
                "dry_run": dry_run,
            },
            format="json",
        )
        assert response.status_code == 403, (dry_run, response.data)
        assert response.data["code"] == "protected_label_forbidden"
        assert "latest_digest" not in json.dumps(response.data)
    assert row_counts(workspace) == before
    # Without the protected label the same writer still gets the head conflict.
    stale(
        client.post(
            BASE + "publish/",
            {
                "files": make_skill_files(body="A third instruction."),
                "expected_head_version": 1,
            },
            format="json",
        )
    )


def test_push_head_fields_and_unknown_fields_are_validated(
    client, workspace, make_skill_files
):
    before = row_counts(workspace)
    for invalid in (
        {"expected_head_digest": "abc"},
        {"expected_head_digest": "sha256:" + "A" * 64},
        {"expected_head_version": 0},
        {"expected_head_version": "one"},
        {"dry_run": "maybe"},
        {"dry_run": 2},
        {"dry_run": None},
        {"dry_run": []},
        # Values a coercing boolean reads as false would become a real publish.
        {"dry_run": 0},
        {"dry_run": "off"},
        {"dry_run": "false"},
        {"dry_run": "0"},
        {"dry_run": "no"},
        {"dry_run": ""},
        # Only a JSON boolean is accepted for true as well.
        {"dry_run": 1},
        {"dry_run": "true"},
        {"dry_run": "on"},
        {"preview": True},
    ):
        response = client.post(
            BASE + "publish/",
            {"files": make_skill_files("fresh-desk"), **invalid},
            format="json",
        )
        assert response.status_code == 400, (invalid, response.data)
        assert response.data["code"] == "invalid_selector", invalid
    assert row_counts(workspace) == before
    assert not HubSkill.no_workspace_objects.filter(workspace=workspace).exists()


@pytest.mark.parametrize(
    "query",
    [
        "dry_run=true",
        "dry_run=1",
        "expected_head_version=1",
        "expected_head_digest=sha256:" + "0" * 64,
    ],
)
def test_push_rejects_body_fields_in_the_query_string(
    client, workspace, make_skill_files, query
):
    # A misplaced dry run or head precondition must never become a real publish.
    before = row_counts(workspace)
    response = client.post(
        BASE + "publish/?" + query, {"files": make_skill_files()}, format="json"
    )
    assert response.status_code == 400, response.data
    assert response.data["code"] == "invalid_selector"
    assert row_counts(workspace) == before
    assert not HubSkill.no_workspace_objects.filter(workspace=workspace).exists()


def test_push_dry_run_flag_true_false_and_omitted(client, workspace, make_skill_files):
    files = make_skill_files()
    before = row_counts(workspace)
    preview = push(client, files, status=200, dry_run=True, tags=["help"])
    assert preview["dry_run"] is True and preview["action"] == "create"
    assert row_counts(workspace) == before
    assert not HubSkill.no_workspace_objects.filter(workspace=workspace).exists()
    created = push(client, files, dry_run=False)
    assert created["version"]["number"] == 1 and "dry_run" not in created
    unchanged = push(client, files, status=200)
    assert unchanged["unchanged"] and "dry_run" not in unchanged


def test_push_keeps_metadata_like_paths_exactly_as_sent(
    client, workspace, make_skill_files
):
    # A push stores the files it is given; nothing is silently dropped.
    files = make_skill_files(
        extra=[
            {"path": ".DS_Store", "content": "finder"},
            {"path": ".git/config", "content": "[core]"},
            {"path": "references/__MACOSX/notes.md", "content": "fork"},
        ]
    )
    stored = push(client, files, acknowledge_warnings=True)
    digest = stored["version"]["digest"]
    assert digest == manifest_digest(files)
    assert stored["version"]["file_count"] == 4
    assert "ignored_paths" not in stored
    before = row_counts(workspace)
    # Resending the stored snapshot with no new options stays a no-op, with and
    # without the reviewed-content and head guards from the earlier pull.
    for extra in (
        {},
        {"expected_digest": digest},
        {"expected_head_version": 1, "expected_head_digest": digest},
    ):
        repeated = push(client, files, status=200, acknowledge_warnings=True, **extra)
        assert repeated["unchanged"], extra
        assert repeated["version"]["digest"] == digest
        assert repeated["version"]["number"] == 1
    assert row_counts(workspace) == before


def test_push_dry_run_for_new_name_writes_nothing(client, workspace, make_skill_files):
    files = make_skill_files("fresh-desk")
    before = row_counts(workspace)
    preview = push(
        client,
        files,
        status=200,
        dry_run=True,
        tags=["help"],
        labels=["production"],
        expected_release_revision=0,
        expected_head_version=None,
        expected_head_digest=None,
    )
    checks = preview.pop("checks")
    assert checks["summary"]["errors"] == 0
    assert preview == {
        "dry_run": True,
        "action": "create",
        "name": "fresh-desk",
        "skill_id": None,
        "head_version": None,
        "head_digest": None,
        "release_revision": 0,
        "candidate_digest": manifest_digest(files),
        "next_version": 1,
        "labels": ["production"],
        "tags": ["help"],
        "file_count": 1,
        "total_bytes": len(files[0]["content"].encode("utf-8")),
        "changes": {"added": 1, "removed": 0, "modified": 0, "unchanged": 0},
    }
    assert row_counts(workspace) == before
    assert not HubSkill.no_workspace_objects.filter(
        workspace=workspace, name="fresh-desk"
    ).exists()
    # The digest the dry run reported is the one the real push stores.
    created = push(client, files, expected_head_version=None)
    assert created["version"]["digest"] == preview["candidate_digest"]


def post_dry_run(client, body):
    return client.post(BASE + "publish/", {**body, "dry_run": True}, format="json")


def test_push_dry_run_for_existing_skill_writes_nothing(
    client, workspace, make_skill_files
):
    first = push(client, make_skill_files(), tags=["help"])
    head = first["version"]
    path = BASE + first["skill"]["id"] + "/"
    before = row_counts(workspace)
    changed = make_skill_files(
        body="A changed instruction.",
        extra=[{"path": "references/policy.md", "content": "Policy."}],
    )
    preview = push(
        client,
        changed,
        status=200,
        dry_run=True,
        tags=["billing"],
        labels=["staging"],
        expected_head_version=1,
        expected_head_digest=head["digest"],
    )
    assert preview["action"] == "publish"
    assert preview["skill_id"] == first["skill"]["id"]
    assert (preview["head_version"], preview["head_digest"]) == (1, head["digest"])
    assert preview["next_version"] == 2 and preview["file_count"] == 2
    assert preview["candidate_digest"] == manifest_digest(changed)
    assert preview["tags"] == ["billing"] and preview["labels"] == ["staging"]
    assert preview["changes"] == {
        "added": 1,
        "removed": 0,
        "modified": 1,
        "unchanged": 0,
    }
    unchanged = push(client, make_skill_files(), status=200, dry_run=True)
    assert unchanged["action"] == "unchanged" and unchanged["next_version"] is None
    assert unchanged["tags"] == ["help"]
    assert unchanged["changes"]["unchanged"] == 1
    detail = stale(post_dry_run(client, {"files": changed, "expected_head_version": 2}))
    assert detail["latest_version"] == 1 and detail["latest_digest"] == head["digest"]
    failed = post_dry_run(client, {"files": []})
    assert failed.status_code == 422 and failed.data["code"] == "checks_failed"
    warned = post_dry_run(
        client, {"files": make_skill_files(extra=[{"path": "empty.md", "content": ""}])}
    )
    assert warned.status_code == 422
    assert warned.data["code"] == "warnings_unacknowledged"
    reviewed = post_dry_run(
        client, {"files": changed, "expected_digest": "sha256:" + "0" * 64}
    )
    assert reviewed.status_code == 409 and reviewed.data["code"] == "candidate_changed"
    assert row_counts(workspace) == before
    skill = result(client.get(path))
    assert skill["tags"] == ["help"] and skill["latest_version"] == 1
    assert result(client.get(path + "labels/")) == []


def test_push_dry_run_compares_nothing_with_a_quarantined_head(
    client, workspace, make_skill_files
):
    files = make_skill_files(
        extra=[{"path": "references/policy.md", "content": "Quarantined policy."}]
    )
    first = push(client, files)
    head = HubSkillVersion.objects.get(pk=first["version"]["id"])
    HubSkillContextQuarantine.objects.create(
        organization_id=head.skill.organization_id,
        workspace_id=head.skill.workspace_id,
        version=head,
        revision=1,
        active=True,
        reason="Synthetic safety control",
    )
    before = row_counts(workspace)
    # A changed candidate: partly equal paths and contents, but nothing derived
    # from the quarantined head's files is reported.
    changed = make_skill_files(
        body="A sanitized replacement.",
        extra=[{"path": "references/policy.md", "content": "Quarantined policy."}],
    )
    preview = push(client, changed, status=200, dry_run=True)
    assert preview["action"] == "publish" and preview["changes"] is None
    assert preview["head_version"] == 1 and preview["next_version"] == 2
    assert "Quarantined policy." not in json.dumps(preview)
    # Identical content is refused exactly as the real push refuses it.
    refused = post_dry_run(client, {"files": files})
    assert refused.status_code == 422, refused.data
    assert refused.data["code"] == "context_quarantined"
    assert refused.data["detail"] == {}
    pushed = client.post(BASE + "publish/", {"files": files}, format="json")
    assert pushed.status_code == 422 and pushed.data["code"] == "context_quarantined"
    assert row_counts(workspace) == before
    # Publishing a replacement over the quarantined head stays possible.
    replaced = push(client, changed)
    assert replaced["version"]["number"] == 2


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
    ("put", "versions/1/labels/", {"labels": [], "expected_release_revision": 0}),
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
    # A same-name skill elsewhere is never our head, and its digest never leaks.
    foreign_digest = foreign.versions.get().digest
    own_files = make_skill_files(foreign.name, body="Our own instructions.")
    conflict = client.post(
        BASE + "publish/",
        {"files": own_files, "expected_head_version": 1},
        format="json",
    )
    assert conflict.status_code == 409 and conflict.data["code"] == "stale_base"
    assert conflict.data["detail"]["latest_version"] is None
    assert conflict.data["detail"]["latest_digest"] is None
    assert foreign_digest not in json.dumps(conflict.data)
    push_preview = result(
        client.post(
            BASE + "publish/", {"files": own_files, "dry_run": True}, format="json"
        )
    )
    assert push_preview["action"] == "create" and push_preview["skill_id"] is None
    assert foreign_digest not in json.dumps(push_preview)
    pushed = result(
        client.post(
            BASE + "publish/", {"files": make_skill_files(foreign.name)}, format="json"
        ),
        201,
    )
    assert pushed["skill"]["id"] != str(foreign.pk)


ALL_VIEWS = [
    (views.SkillListView, "get"),
    (views.SkillListView, "post"),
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
    (views.SkillFilesByHashView, "get"),
    (views.SkillVersionDownloadView, "get"),
    (views.SkillRestoreView, "post"),
    (views.SkillCompareView, "get"),
    (views.SkillLabelsView, "get"),
    (views.SkillVersionLabelsView, "put"),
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
        ("post", "publish/", {"dry_run": True}),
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
        ({"search": "frontmatter.metadata.owner:ALI"}, 1),
        ({"search": "frontmatter.metadata.owner:bob"}, 0),
    ):
        assert result(client.get(BASE, params))["count"] == count, params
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
        {"content_search": ""},
        {"content_search": " ab "},
        {"content_search": "x" * 129},
        {"content_search": "two\nlines"},
        {"latest_test_failed": "sometimes"},
        {"search": " ".join(["frontmatter.metadata.owner:a"] * 6)},
    ):
        response = client.get(BASE, invalid)
        assert (
            response.status_code == 400 and response.data["code"] == "invalid_selector"
        ), invalid
    # Agent contexts share LibraryQuery and have no frontmatter to filter.
    assert set(SkillLibraryQuery().fields) - set(LibraryQuery().fields) == {
        "frontmatter_key",
        "frontmatter_op",
        "frontmatter_value",
        "content_search",
        "latest_test_failed",
        "no_runtime_load_days",
        "regressed_after_last_label_move",
        "used_by_agent_id",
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
    found = result(client.get(BASE, {"content_search": "  handoff  "}))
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
    (row,) = result(client.get(BASE, {"content_search": "handoff"}))["results"]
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
        filtered = result(
            client.get(
                BASE,
                {
                    **query,
                    "tag": "support",
                    "content_search": "handoff",
                    "no_runtime_load_days": 7,
                    "regressed_after_last_label_move": "true",
                    "frontmatter_key": "name",
                    "frontmatter_op": "starts_with",
                    "frontmatter_value": "help",
                },
            )
        )
    runtime.assert_called_once()
    assert filtered["count"] == filtered["total_pages"] == 1
    assert filtered["results"][0]["id"] == str(hub_skill.pk)
    assert filtered["stats"] == plain["stats"]


def test_library_query_takes_one_value_or_several():
    from django.http import QueryDict

    for data, expected in (
        # A JSON string, as MCP sends, is one value.
        ({"tag": "approved", "label": "production"}, (["approved"], ["production"])),
        ({"tag": ["a", "b", "a"], "label": ["latest", ""]}, (["a", "b"], ["latest"])),
        (QueryDict("tag=a&tag=b&label=production"), (["a", "b"], ["production"])),
        # A blank value filters nothing, as a blank single value did.
        (QueryDict("tag=&label="), ([], [])),
    ):
        query = LibraryQuery(data=data)
        assert query.is_valid(), query.errors
        assert (query.validated_data["tag"], query.validated_data["label"]) == expected
    omitted = LibraryQuery(data=QueryDict("page=1"))
    assert omitted.is_valid() and "tag" not in omitted.validated_data
    regressed = SkillLibraryQuery(
        data={
            "regressed_after_last_label_move": True,
            "label": ["production", "staging"],
        }
    )
    assert not regressed.is_valid() and set(regressed.errors) == {"label"}


def test_library_tag_and_label_take_several_values(
    client, organization, workspace, hub_actor, hub_skill, publish_skill
):
    # help-desk holds both labels, so a join on labels would list it twice.
    publish_skill(hub_skill, labels=["production", "staging"])
    guide = create_skill(
        organization=organization,
        workspace=workspace,
        actor=hub_actor,
        name="a-guide",
        description=hub_skill.description,
        tags=["billing"],
    )
    publish_skill(guide, labels=["staging"], expected_release_revision=0)
    # Never published: no label, and not latest.
    create_skill(
        organization=organization,
        workspace=workspace,
        actor=hub_actor,
        name="b-draft",
        description=hub_skill.description,
        tags=["billing", "ops"],
    )

    def fetch(**params):
        return result(client.get(BASE, {"sort": "name", "order": "asc", **params}))

    def names(**params):
        listed = fetch(**params)
        assert listed["count"] == len(listed["results"]), params
        return [row["name"] for row in listed["results"]]

    everything = ["a-guide", "b-draft", "help-desk"]
    # One value keeps its meaning.
    assert names(tag="support") == ["help-desk"]
    assert names(label="production") == ["help-desk"]
    assert names(label="latest") == ["a-guide", "help-desk"]
    assert names(tag="") == everything
    # Repeated keys match any of the values; different fields still all apply.
    assert names(tag=["support", "billing"]) == everything
    assert names(tag=["support", "missing"]) == ["help-desk"]
    assert names(tag=["ops", "billing"]) == ["a-guide", "b-draft"]
    assert names(tag=["support", "", "support"]) == ["help-desk"]
    assert names(label=["production", "missing"]) == ["help-desk"]
    assert names(label=["production", "staging"]) == ["a-guide", "help-desk"]
    # The virtual latest label is OR'd with the stored ones.
    assert names(label=["latest", "production"]) == ["a-guide", "help-desk"]
    assert names(tag=["support", "billing"], label="production") == ["help-desk"]
    assert names(tag="ops", label=["latest", "staging"]) == []
    # Each skill appears once, on one page, and the count agrees.
    both = {"label": ["production", "staging"], "page_size": 1}
    pages = [fetch(**both, page=number) for number in (1, 2)]
    assert [(item["count"], item["total_pages"]) for item in pages] == [(2, 2)] * 2
    assert [row["name"] for item in pages for row in item["results"]] == [
        "a-guide",
        "help-desk",
    ]
    alone = fetch(**both, tag="support")
    assert alone["count"] == alone["total_pages"] == 1


def test_library_value_caps_and_one_label_for_regressions(
    client, hub_skill, publish_skill
):
    publish_skill(hub_skill, labels=["production"])
    tag_cap, label_cap = limits.MAX_TAGS, limits.MAX_LABELS
    full = {
        "tag": ["support"] + [f"tag-{index}" for index in range(tag_cap - 1)],
        "label": ["production"] + [f"label-{i}" for i in range(label_cap - 1)],
    }
    assert result(client.get(BASE, full))["count"] == 1
    with patch(
        "model_hub.services.skills_hub.runtime_api.library_evidence_ids",
        return_value=[hub_skill.pk],
    ) as runtime:
        for invalid in (
            {"tag": full["tag"] + ["one-more"]},
            {"label": full["label"] + ["one-more"]},
            # The regression check reads one label's last move.
            {
                "regressed_after_last_label_move": "true",
                "label": ["production", "staging"],
            },
            # Bracket keys are not the repeated-key form.
            {"tag[]": ["support"]},
        ):
            response = client.get(BASE, invalid)
            assert (
                response.status_code == 400
                and response.data["code"] == "invalid_selector"
            ), invalid
        runtime.assert_not_called()
        # Repeats of one label are one label.
        regressed = {
            "regressed_after_last_label_move": "true",
            "label": ["production", "production"],
        }
        assert result(client.get(BASE, regressed))["count"] == 1
        assert runtime.call_args.kwargs["label"] == "production"
        runtime.reset_mock()
        unchecked = {
            "regressed_after_last_label_move": "false",
            "label": ["production", "staging"],
        }
        assert result(client.get(BASE, unchecked))["count"] == 1
        runtime.assert_not_called()


def test_context_list_takes_several_tags_and_labels(
    client, organization, workspace, hub_actor, hub_skill, publish_skill
):
    publish_skill(hub_skill, labels=["production", "staging"])
    guide = create_skill(
        organization=organization,
        workspace=workspace,
        actor=hub_actor,
        name="a-guide",
        description=hub_skill.description,
        tags=["billing"],
    )
    publish_skill(guide, labels=["staging"], expected_release_revision=0)
    # Published agent contexts, made as the shared usage tests make them.
    HubSkill.no_workspace_objects.filter(pk__in=[hub_skill.pk, guide.pk]).update(
        kind=HubSkill.Kind.AGENT_CONTEXT
    )

    def listed(**params):
        page = result(
            client.get(BASE + "contexts/", {"sort": "name", "order": "asc", **params})
        )
        return page["count"], [row["name"] for row in page["results"]]

    assert listed(tag="support") == (1, ["help-desk"])
    assert listed(label="production") == (1, ["help-desk"])
    assert listed(tag=["support", "billing"]) == (2, ["a-guide", "help-desk"])
    assert listed(tag=["missing", "billing"]) == (1, ["a-guide"])
    assert listed(label=["production", "missing"]) == (1, ["help-desk"])
    assert listed(tag="billing", label=["production", "staging"]) == (1, ["a-guide"])
    # help-desk holds both labels and is listed once, on one page.
    both = {"label": ["production", "staging"], "page_size": 1}
    assert listed(**both) == (2, ["a-guide"])
    assert listed(**both, page=2) == (2, ["help-desk"])
    assert listed(**both, tag="support") == (1, ["help-desk"])
    for invalid in (
        {"tag": [f"tag-{index}" for index in range(limits.MAX_TAGS + 1)]},
        {"label": [f"label-{index}" for index in range(limits.MAX_LABELS + 1)]},
    ):
        response = client.get(BASE + "contexts/", invalid)
        assert (
            response.status_code == 400 and response.data["code"] == "invalid_selector"
        ), invalid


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
    assert result(client.get(BASE, {"content_search": value[6:14]}))["count"] == 0
    found = result(client.get(BASE, {"content_search": "handoff"}))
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
    found = result(client.get(BASE, {"content_search": "handoff"}))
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
    found = result(client.get(BASE, {"content_search": "handoff"}))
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
    found = result(client.get(BASE, {"content_search": "unique handoff"}))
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
        assert result(client.get(BASE, {"content_search": phrase}))["count"] == 0
    (row,) = result(client.get(BASE, {"content_search": "handoff"}))["results"]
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
    assert result(client.get(BASE, {"content_search": "private-tail"}))["count"] == 0
    found = result(client.get(BASE, {"content_search": "handoff"}))
    assert found["content_search_withheld"] == 0
    (row,) = found["results"]
    (hit,) = row["content_matches"]
    assert hit["path"] == "[redacted path]" and "handoff" in hit["snippet"]
    assert prefix not in hit["snippet"] and "private-tail" not in hit["snippet"]


def test_library_content_query_is_not_logged():
    from tfc.logging.middleware import CallbackRequestMiddleware

    request = APIRequestFactory().get(
        BASE, {"content_search": "synthetic-marker", "page": 1}
    )
    assert CallbackRequestMiddleware.format_request(request) == "GET " + BASE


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
