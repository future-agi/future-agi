"""Public authoring journey, immutable locks and fail-closed campaign admission."""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from model_hub.models.skills_hub import HubSkill
from model_hub.models.skills_hub_v12 import HubSkillContextDependency
from model_hub.tests.skills_hub import test_i2_integration as fixtures
from model_hub.tests.skills_hub.r3_l05 import test_release_requests as review_fixtures

admin = fixtures.admin
actors = review_fixtures.actors

pytestmark = pytest.mark.django_db(transaction=True)
BASE = "/model-hub/skills/contexts/"


def result(response, status=200):
    assert response.status_code == status, response.data
    return response.data["result"]


def post(client, url, data, status=200):
    return result(
        client.post(url, data, format="json", HTTP_IDEMPOTENCY_KEY=str(uuid4())), status
    )


@pytest.fixture
def reviewer(actors, organization, workspace):
    key = OrgApiKey.objects.create(
        name="Context HTTP reviewer",
        type="user",
        user_id=actors[1].user_id,
        api_key=f"test-{uuid4()}",
        secret_key=f"test-{uuid4()}",
        organization=organization,
        workspace=workspace,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def release_and_resolve(admin, reviewer, reviewer_id, identity, name, version):
    requests = "/model-hub/skills/release-requests/"
    preview = post(
        admin,
        requests + "preview/",
        {
            "resource_id": identity,
            "kind": "agent_context",
            "candidate_version_id": version["id"],
            "label": "production",
            "evidence": [],
        },
    )
    submitted = post(
        admin,
        requests,
        {
            "packet": preview["packet"],
            "expected_fingerprint": preview["fingerprint"],
            "recipient_ids": [str(reviewer_id)],
        },
        201,
    )
    request_url = requests + submitted["id"] + "/"
    action = {
        "revision": submitted["revision"],
        "expected_fingerprint": preview["fingerprint"],
    }
    post(
        reviewer,
        request_url + "decisions/",
        {
            **action,
            "decision": "approve",
            "comment": "Reviewed exact locked context",
        },
    )
    released = post(admin, request_url + "execute/", action)
    assert released["post_move_state"]["version"] == 1
    credential = post(
        admin,
        BASE + "credentials/",
        {
            "purpose": "consume",
            "grants": [
                {
                    "kind": "agent_context",
                    "resource_id": identity,
                    "labels": ["production"],
                    "version_ids": [],
                }
            ],
            "binding_ids": [],
            "expires_at": (timezone.now() + timedelta(days=1)).isoformat(),
        },
        201,
    )
    consumer = APIClient()
    consumer.credentials(HTTP_AUTHORIZATION="Context " + credential["secret"])
    manifest = result(
        consumer.get(
            BASE + "resolve/",
            {
                "name": name,
                "label": "production",
            },
        )
    )
    assert manifest["version_id"] == version["id"]
    assert manifest["digest"] == version["digest"]
    return consumer, manifest


def test_three_contexts_accept_v8_then_publish_release_and_resolve_without_following_v9(
    admin, hub_skill, publish_skill, make_skill_files, reviewer, actors
):
    for number in range(1, 9):
        publish_skill(
            hub_skill,
            files=make_skill_files(body=f"Policy {number}"),
            labels=["production"],
        )
    ids = []
    for index in range(3):
        receipt = post(
            admin,
            BASE,
            {
                "name": f"support-{index}",
                "description": "Reviewed support policy",
                "tags": [],
                "files": None,
            },
            201,
        )
        identity = receipt["context_id"]
        ids.append(identity)
        root = f"{BASE}{identity}/"
        draft = result(admin.get(root + "draft/"))
        links = [{"skill_id": str(hub_skill.pk), "selector": {"label": "production"}}]
        body = {"revision": draft["revision"], "links": links, "refresh_skill_ids": []}
        preview = post(admin, root + "dependencies/preview/", body)
        assert preview["resolved_lock"]["links"][0]["version"] == 8
        accepted = post(
            admin,
            root + "dependencies/apply/",
            {**body, "expected_fingerprint": preview["fingerprint"]},
        )
        assert accepted["revision"] == draft["revision"] + 1
    publish_skill(
        hub_skill, files=make_skill_files(body="Policy 9"), labels=["production"]
    )
    for identity in ids:
        root = f"{BASE}{identity}/"
        draft = result(admin.get(root + "draft/"))
        saved = result(
            admin.put(
                root + "draft/",
                {
                    "revision": draft["revision"],
                    "base_version": None,
                    "files": [
                        {"path": "AGENTS.md", "content": "Reviewed instructions"}
                    ],
                    "description": "Retain explicitly accepted policy",
                    "note": "Reviewed",
                },
                format="json",
            )
        )
        assert saved["resolved_lock"]["links"][0]["version"] == 8
        review = post(
            admin, root + "draft/head-review/", {"revision": saved["revision"]}
        )
        ack = {
            "revision": saved["revision"],
            "expected_digest": saved["digest"],
            "expected_head_version": review["expected_head_version"],
            "review_fingerprint": review["review_fingerprint"],
        }
        acknowledged = post(admin, root + "draft/acknowledge-head/", ack)
        post(
            admin,
            root + "draft/publish/",
            {
                **ack,
                "revision": acknowledged["revision"],
                "review_fingerprint": acknowledged["review_fingerprint"],
                "base_version": None,
                "note": "Deliberately published",
                "acknowledge_warnings": True,
            },
            201,
        )
        context = HubSkill.no_workspace_objects.get(pk=identity)
        assert context.latest_version_number == 1
        assert not context.labels.exists()
        assert (
            HubSkillContextDependency.objects.get(
                parent_version__skill=context
            ).child_version.number
            == 8
        )
        detail = result(admin.get(root))
        assert detail["context"]["kind"] == "agent_context"
        assert detail["own_draft"] is None
        assert result(admin.get(root + "versions/"))["count"] == 1
        version = result(admin.get(root + "versions/1/"))
        assert version["number"] == 1
        consumer, manifest = release_and_resolve(
            admin,
            reviewer,
            actors[1].user_id,
            identity,
            context.name,
            version,
        )
        headers = {"HTTP_X_CONTEXT_RESOLUTION": manifest["resolution_id"]}
        linked = next(
            row for row in manifest["files"] if row["path"].endswith("/SKILL.md")
        )
        chunk = result(
            consumer.get(
                root + "versions/1/files/", {"path": linked["path"]}, **headers
            )
        )
        assert "Policy 8" in chunk["text"] and "Policy 9" not in chunk["text"]
        access = result(
            consumer.post(
                root + "versions/1/access-check/", {}, format="json", **headers
            )
        )
        assert access["allowed"] is True
    assert result(admin.get(BASE))["count"] == 3


def test_http_authoring_rejects_unknown_fields_leaf_ids_and_stale_discard(
    admin, hub_skill
):
    response = admin.post(
        BASE,
        {
            "name": "wrong",
            "description": "Purpose",
            "tags": [],
            "files": None,
            "published": True,
        },
        format="json",
        HTTP_IDEMPOTENCY_KEY=str(uuid4()),
    )
    assert response.status_code == 400
    assert admin.get(f"{BASE}{hub_skill.pk}/").status_code == 404
    receipt = post(
        admin,
        BASE,
        {"name": "owned", "description": "Purpose", "tags": [], "files": None},
        201,
    )
    root = f"{BASE}{receipt['context_id']}/"
    assert (
        admin.delete(root + "draft/?revision=999", {}, format="json").status_code == 409
    )
    assert (
        admin.delete(
            f"{root}draft/?revision={receipt['revision']}", {}, format="json"
        ).status_code
        == 204
    )
    started = post(admin, root + "draft/start/", {"revision": 0, "from_version": None})
    assert started["revision"] > receipt["revision"]


def test_context_discard_takes_revision_from_query_and_keeps_newer_draft(admin):
    receipt = post(
        admin,
        BASE,
        {"name": "discarded", "description": "Purpose", "tags": [], "files": None},
        201,
    )
    root = f"{BASE}{receipt['context_id']}/"
    path = root + "draft/"
    seen = receipt["revision"]
    newer = result(
        admin.put(
            path,
            {
                "revision": seen,
                "base_version": None,
                "files": [{"path": "AGENTS.md", "content": "Newer instructions"}],
                "description": "Newer purpose",
                "note": "",
            },
            format="json",
        )
    )
    assert newer["revision"] > seen
    # The revision is a required positive query parameter; the body stays empty.
    for bad in ("", "?revision=", "?revision=abc", "?revision=-1", "?revision=0"):
        refused = admin.delete(path + bad, {}, format="json")
        assert refused.status_code == 400, (bad, refused.data)
        assert refused.data["code"] == "invalid_selector"
    # A revision in the body is refused even next to a valid query revision.
    in_body = admin.delete(
        f"{path}?revision={newer['revision']}",
        {"revision": newer["revision"]},
        format="json",
    )
    assert in_body.status_code == 400 and in_body.data["code"] == "invalid_selector"
    assert result(admin.get(path))["revision"] == newer["revision"]
    stale = admin.delete(f"{path}?revision={seen}", {}, format="json")
    assert stale.status_code == 409 and stale.data["code"] == "draft_conflict"
    assert stale.data["detail"]["revision"] == newer["revision"]
    kept = result(admin.get(path))
    assert kept["revision"] == newer["revision"]
    assert kept["files"] == newer["files"] and kept["digest"] == newer["digest"]
    current = admin.delete(f"{path}?revision={newer['revision']}", {}, format="json")
    assert current.status_code == 204
    assert admin.get(path).data["code"] == "draft_not_found"
    assert result(admin.get(root))["own_draft"] is None
    # No live draft remains, so a replayed discard is a conflict, as before.
    retry = admin.delete(f"{path}?revision={newer['revision']}", {}, format="json")
    assert retry.status_code == 409 and retry.data["code"] == "draft_conflict"


@pytest.mark.parametrize("empty_root", [True, False])
def test_incomplete_draft_save_stays_readable_with_diagnostics(admin, empty_root):
    receipt = post(
        admin,
        BASE,
        {"name": "incomplete", "description": "Purpose", "tags": [], "files": None},
        201,
    )
    root = f"{BASE}{receipt['context_id']}/draft/"
    original = result(admin.get(root))
    assert original["revision"] == 1 and original["digest"] is not None
    notes = {"path": "notes.md", "content": "Supporting notes"}
    files = [notes]
    if empty_root:
        files.append({"path": "AGENTS.md", "content": ""})
    body = {
        "revision": 1,
        "base_version": None,
        "description": "Support instructions",
        "note": "",
        "files": files,
    }
    saved = result(admin.put(root, body, format="json"))
    assert saved["revision"] == 2 and saved["digest"] is None
    assert saved["files"] == body["files"]
    assert "root_missing" in {item["code"] for item in saved["checks"]["items"]}
    assert saved["checks"]["summary"]["errors"] >= 1
    reread = result(admin.get(root))
    assert reread["revision"] == 2 and reread["digest"] is None
    assert reread["files"] == body["files"]
    assert reread["checks"] == saved["checks"]
    fixed = result(
        admin.put(
            root,
            {
                **body,
                "revision": 2,
                "files": [
                    notes,
                    {"path": "AGENTS.md", "content": "Reviewed instructions"},
                ],
            },
            format="json",
        )
    )
    assert fixed["revision"] == 3 and fixed["digest"] is not None
    assert "root_missing" not in {item["code"] for item in fixed["checks"]["items"]}


def test_blank_purpose_is_rejected_before_create_or_save(admin, context):
    create = {"name": "blank-purpose", "description": " ", "tags": [], "files": None}
    refused = admin.post(BASE, create, format="json", HTTP_IDEMPOTENCY_KEY=str(uuid4()))
    assert refused.status_code == 400
    assert not HubSkill.no_workspace_objects.filter(name="blank-purpose").exists()

    path = f"{BASE}{context.pk}/draft/"
    original = result(admin.get(path))
    body = {
        "revision": original["revision"],
        "base_version": original["base_version"],
        "description": " ",
        "note": "",
        "files": original["files"],
    }
    refused = admin.put(path, body, format="json")
    assert refused.status_code == 400
    assert result(admin.get(path)) == original

    # A purpose stored before validation was tightened can still be repaired.
    context.drafts.update(context_spec={**original["context_spec"], "description": " "})
    legacy = result(admin.get(path))
    assert legacy["digest"] is None and legacy["files"] == original["files"]
    purpose = next(
        item for item in legacy["checks"]["items"] if item["code"] == "purpose_missing"
    )
    assert purpose["detail"] == {"field": "description"}
    fixed = result(
        admin.put(path, {**body, "description": "New purpose"}, format="json")
    )
    assert fixed["revision"] == original["revision"] + 1 and fixed["digest"] is not None
    # Other malformed definitions are not blank-purpose diagnostics.
    context.drafts.update(context_spec={**fixed["context_spec"], "schema": 2})
    malformed = admin.get(path)
    assert malformed.status_code == 400
    assert malformed.data["code"] == "invalid_context_definition"


def test_campaign_collection_is_mounted_but_execution_stays_disabled(admin, settings):
    settings.SKILLS_CONTEXT_CAMPAIGNS_ENABLED = False
    assert result(admin.get(BASE + "capabilities/")) == {"campaigns_enabled": False}
    assert result(admin.get(BASE + "campaigns/"))["results"] == []
    response = admin.post(
        BASE + "campaigns/",
        {
            "name": "Blocked",
            "targets": [{"binding_id": str(uuid4()), "version": 1}],
            "parent_campaign_id": None,
        },
        format="json",
        HTTP_IDEMPOTENCY_KEY=str(uuid4()),
    )
    assert response.status_code == 503
    assert response.data["code"] == "skills_unavailable"


def test_context_scope_does_not_leak_foreign_identity(
    admin, context, hub_other_workspace
):
    HubSkill.no_workspace_objects.filter(pk=context.pk).update(
        workspace=hub_other_workspace
    )
    assert admin.get(f"{BASE}{context.pk}/").status_code == 404
    assert result(admin.get(BASE))["count"] == 0
