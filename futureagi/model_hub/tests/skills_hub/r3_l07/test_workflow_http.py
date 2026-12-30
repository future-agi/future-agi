"""Real authenticated HTTP for retained bytes, CAS review and redacted capture."""

import io
import json
import zipfile
from datetime import timedelta
from uuid import uuid4

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import include, path
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from model_hub.models.skills_hub import HubSkillDraft
from model_hub.models.skills_hub_r3 import (
    HubSkillEvidenceAnnotation,
    HubSkillIntakePlan,
)
from model_hub.models.skills_hub_v12 import HubSkillContextCapture
from model_hub.services.skills_hub.drafts import discard_draft
from model_hub.services.skills_hub.packages import manifest_digest
from model_hub.tests.skills_hub.r3_l02.test_intake import (
    accept,
    bind_publish,
    source_plan,
)
from model_hub.tests.skills_hub.r3_l02.test_upload_plans import downgrade
from model_hub.tests.skills_hub.r3_l05.test_release_requests import text_run
from model_hub.tests.skills_hub.r3_l06 import capture_support as capture_tests
from model_hub.tests.skills_hub.r3_l06 import conftest as capture_fixtures
from model_hub.tests.skills_hub.r3_l07 import test_http_contract as http_fixtures

pytestmark = pytest.mark.django_db
urlpatterns = [path("model-hub/skills/", include("model_hub.urls_skills_hub"))]
BASE = "/model-hub/skills/"
admin = http_fixtures.admin
principal = capture_fixtures.principal
context = capture_fixtures.context
trace = capture_tests.trace


@pytest.fixture(autouse=True)
def routes(settings):
    settings.ROOT_URLCONF = __name__
    settings.MIDDLEWARE = [
        "tfc.middleware.workspace_context.WorkspaceContextMiddleware",
        *settings.MIDDLEWARE,
    ]


@pytest.fixture
def other_scope(user, organization, hub_other_workspace):
    key = OrgApiKey.objects.create(
        name="Other workflow scope",
        type="user",
        user=user,
        api_key=f"test-{uuid4()}",
        secret_key=f"test-{uuid4()}",
        organization=organization,
        workspace=hub_other_workspace,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def preview_intake(admin, make_skill_files):
    content = make_skill_files(name="retained-http")[0]["content"]
    response = admin.post(
        BASE + "intake/preview/",
        {"files": [SimpleUploadedFile("SKILL.md", content.encode())]},
        format="multipart",
    )
    assert response.status_code == 200, response.data
    assert response["Cache-Control"] == "private, no-store"
    return response.data["result"], content


def decision(plan):
    item = plan["inventory"]["items"][0]
    return {
        "item_key": item["key"],
        "expected_fingerprint": plan["fingerprint"],
        "expected_head_version": item["expected_head_version"],
        "expected_head_digest": item["expected_head_digest"],
        "decision": "replace",
        "mode": "snapshot",
        "rights_confirmed": True,
    }


def test_retained_intake_exact_bytes_replay_expiry_and_scope(
    admin, other_scope, make_skill_files
):
    plan, content = preview_intake(admin, make_skill_files)
    url = BASE + f"intake/{plan['id']}/"
    assert "payload" not in plan
    assert "content" not in plan["inventory"]["items"][0]["files"][0]
    assert admin.get(url).data["result"] == plan
    assert other_scope.get(url).status_code == 404
    body, key = decision(plan), str(uuid4())
    assert admin.post(url + "accept/", body, format="json").status_code == 428
    assert (
        other_scope.post(
            url + "accept/", body, format="json", HTTP_IDEMPOTENCY_KEY=key
        ).status_code
        == 404
    )
    response = admin.post(
        url + "accept/", body, format="json", HTTP_IDEMPOTENCY_KEY=key
    )
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["published"] is False
    draft = HubSkillDraft.objects.get(skill_id=result["resource_id"])
    assert draft.files == [{"path": "SKILL.md", "content": content}]
    HubSkillIntakePlan.objects.filter(pk=plan["id"]).update(
        payload=None, expires_at=timezone.now() - timedelta(seconds=1)
    )
    assert admin.get(url).status_code == 410
    assert (
        admin.post(url + "accept/", body, format="json", HTTP_IDEMPOTENCY_KEY=key).data
        == response.data
    )
    changed = admin.post(
        url + "accept/",
        {**body, "decision": "keep"},
        format="json",
        HTTP_IDEMPOTENCY_KEY=key,
    )
    assert changed.status_code == 409
    receipts = admin.get(url + "receipts/").data["result"]
    assert receipts["count"] == 1 and receipts["results"][0]["result"] == result
    assert other_scope.get(url + "receipts/").status_code == 404


def test_intake_rejects_fresh_bytes_and_stale_fingerprint(admin, make_skill_files):
    plan, _ = preview_intake(admin, make_skill_files)
    url = BASE + f"intake/{plan['id']}/accept/"
    body = decision(plan)
    headers = {"HTTP_IDEMPOTENCY_KEY": str(uuid4())}
    assert (
        admin.post(url, {**body, "files": []}, format="json", **headers).status_code
        == 400
    )
    assert (
        admin.post(
            url,
            {**body, "expected_fingerprint": "sha256:" + "0" * 64},
            format="json",
            **headers,
        ).status_code
        == 409
    )
    assert (
        admin.post(
            url, {**body, "rights_confirmed": False}, format="json", **headers
        ).status_code
        == 422
    )


def test_annotations_append_cas_scope_and_expiry(
    admin, other_scope, principal, hub_skill, publish_skill
):
    run = text_run(principal, hub_skill, publish_skill(hub_skill).version)
    base = BASE + f"evidence/skills_text/{run.pk}/"
    url = base + "annotations/"
    assert admin.get(base).data["result"]["annotation_revision"] == 0
    body = {
        "annotation_revision": 0,
        "verdict": "disagree",
        "attempt_id": None,
        "check_id": None,
        "cited_text": "",
        "comment": "Review this result.",
    }
    assert other_scope.get(url).status_code == 404
    assert other_scope.post(url, body, format="json").status_code == 404
    assert (
        admin.post(url, {**body, "actor_id": str(uuid4())}, format="json").status_code
        == 400
    )
    response = admin.post(url, body, format="json")
    assert response.status_code == 201, response.data
    assert response.data["result"]["actor_id"] == str(principal.user_id)
    assert response.data["result"]["revision"] == 1
    stale = admin.post(url, body, format="json")
    assert stale.status_code == 409 and stale.data["code"] == "annotation_conflict"
    assert HubSkillEvidenceAnnotation.objects.filter(source_id=run.pk).count() == 1
    assert admin.get(base).data["result"]["annotation_revision"] == 1
    assert admin.get(url).data["result"]["count"] == 1
    assert admin.get(url, {"page_size": 101}).status_code == 400
    run.payload_expires_at = timezone.now() - timedelta(seconds=1)
    run.save(update_fields=["payload_expires_at"])
    assert admin.get(url).status_code == 410
    assert (
        admin.post(url, {**body, "annotation_revision": 1}, format="json").status_code
        == 410
    )


def test_trace_capture_http_redacts_then_accepts_once(
    admin, other_scope, principal, context, trace, hub_skill
):
    ref = trace[0]
    source_url = BASE + f"contexts/{context.pk}/captures/source/"
    assert (
        other_scope.post(source_url, {"trace_ref": ref}, format="json").status_code
        == 404
    )
    source_response = admin.post(source_url, {"trace_ref": ref}, format="json")
    assert source_response.status_code == 200, source_response.data
    source = source_response.data["result"]
    assert set(source) == {"trace_ref", "source_fingerprint", "segments"}
    assert "Private system" not in str(source) and "Failed answer" not in str(source)
    assert HubSkillContextCapture.objects.count() == 0
    body = {"trace_ref": ref, "selected_segment_ids": [source["segments"][0]["id"]]}
    preview_url = BASE + f"contexts/{context.pk}/captures/preview/"
    assert other_scope.post(preview_url, body, format="json").status_code == 404
    assert (
        admin.post(
            BASE + f"contexts/{hub_skill.pk}/captures/preview/", body, format="json"
        ).status_code
        == 404
    )
    response = admin.post(preview_url, body, format="json")
    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["replay_scope"] == "text_only"
    assert "Private system" not in str(result) and "Failed answer" not in str(result)
    accept_url = BASE + f"contexts/{context.pk}/captures/{result['capture_id']}/accept/"
    accept = {
        "source_fingerprint": result["source_fingerprint"],
        "suite_revision": 0,
        "case": capture_tests.case_input(),
        "acknowledge_workspace_sharing": True,
    }
    key = str(uuid4())
    assert admin.post(accept_url, accept, format="json").status_code == 428
    assert (
        other_scope.post(
            accept_url, accept, format="json", HTTP_IDEMPOTENCY_KEY=key
        ).status_code
        == 404
    )
    denied = admin.post(
        accept_url,
        {**accept, "acknowledge_workspace_sharing": False},
        format="json",
        HTTP_IDEMPOTENCY_KEY=key,
    )
    assert denied.status_code == 422
    saved = admin.post(accept_url, accept, format="json", HTTP_IDEMPOTENCY_KEY=key)
    assert saved.status_code == 200, saved.data
    assert saved.data["result"]["revision"] == 1
    assert saved.data["result"]["cases"][0]["prompt"] == accept["case"]["prompt"]
    assert (
        HubSkillContextCapture.objects.get(pk=result["capture_id"]).selected_text
        is None
    )
    assert (
        admin.post(accept_url, accept, format="json", HTTP_IDEMPOTENCY_KEY=key).data
        == saved.data
    )
    assert (
        admin.post(
            accept_url,
            {**accept, "suite_revision": 1},
            format="json",
            HTTP_IDEMPOTENCY_KEY=key,
        ).status_code
        == 409
    )


@pytest.mark.parametrize("choice", ["keep", "manual"])
def test_mapped_intake_keep_or_reviewed_manual_plan(
    admin, principal, make_skill_files, publish_skill, hub_actor, choice
):
    original, identity = source_plan(principal, make_skill_files())
    skill, _, _ = bind_publish(principal, accept(principal, original), publish_skill)
    discard_draft(skill=skill, user=hub_actor.user)
    files = make_skill_files(body="Source revision two")
    source = {**identity, "revision": "2", "digest": manifest_digest(files)}
    response = admin.post(
        BASE + "intake/preview/",
        {
            "files": [SimpleUploadedFile("SKILL.md", files[0]["content"].encode())],
            "source_identities": json.dumps(
                {original.inventory["items"][0]["key"]: source}
            ),
        },
        format="multipart",
    )
    assert response.status_code == 200, response.data
    plan = response.data["result"]
    assert plan["inventory"]["items"][0]["destination_id"] == str(skill.pk)
    manual_files = make_skill_files(body="Reviewed combined instructions")
    if choice == "manual":
        reconciled = admin.post(
            BASE + f"intake/{plan['id']}/reconcile/",
            {
                "item_key": plan["inventory"]["items"][0]["key"],
                "expected_fingerprint": plan["fingerprint"],
                "files": manual_files,
            },
            format="json",
        )
        assert reconciled.status_code == 200, reconciled.data
        plan = reconciled.data["result"]
        assert plan["inventory"]["items"][0]["manual_reconciliation"] is True
    response = admin.post(
        BASE + f"intake/{plan['id']}/accept/",
        {**decision(plan), "decision": choice},
        format="json",
        HTTP_IDEMPOTENCY_KEY=str(uuid4()),
    )
    assert response.status_code == 200, response.data
    assert response.data["result"]["decision"] == choice
    if choice == "keep":
        assert response.data["result"]["draft_revision"] is None
    else:
        assert HubSkillDraft.objects.get(skill=skill).files == manual_files


def test_private_plan_and_private_evidence_never_leak_to_workspace_peer(
    admin, principal, make_skill_files, hub_other_user, hub_skill, publish_skill
):
    plan, _ = preview_intake(admin, make_skill_files)
    HubSkillIntakePlan.objects.filter(pk=plan["id"]).update(owner_id=hub_other_user.pk)
    assert admin.get(BASE + f"intake/{plan['id']}/").status_code == 404
    assert admin.get(BASE + f"intake/{plan['id']}/receipts/").status_code == 404
    run = text_run(principal, hub_skill, publish_skill(hub_skill).version)
    run.visibility = "private"
    run.save(update_fields=["visibility"])
    run.job.owner_user_id = hub_other_user.pk
    run.job.save(update_fields=["owner_user_id"])
    assert (
        admin.get(BASE + f"evidence/skills_text/{run.pk}/annotations/").status_code
        == 404
    )


@pytest.mark.parametrize(
    "suffix",
    [
        "intake/preview/",
        "intake/{id}/accept/",
        "import/plans/",
        "import/plans/{id}/publish/",
        "import/plans/{id}/revise/",
        "contexts/{id}/captures/preview/",
        "evidence/skills_text/{id}/annotations/",
    ],
)
def test_anonymous_workflow_writes_are_denied(suffix):
    response = APIClient().post(BASE + suffix.format(id=uuid4()), {}, format="json")
    assert response.status_code in {401, 403}


@pytest.mark.parametrize(
    "suffix",
    [
        "import/plans/",
        "import/plans/{id}/publish/",
        "import/plans/{id}/revise/",
    ],
)
def test_system_key_is_refused_on_the_upload_plan_routes(
    suffix, user, organization, workspace
):
    key = OrgApiKey.objects.create(
        name="Synthetic system key",
        api_key=f"test-{uuid4()}",
        secret_key=f"test-{uuid4()}",
        type="system",
        user=user,
        organization=organization,
        workspace=workspace,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    before = HubSkillIntakePlan.objects.count()
    response = client.post(BASE + suffix.format(id=uuid4()), {}, format="json")
    assert response.status_code == 403, response.data
    assert response.data["code"] == "principal_not_supported"
    assert HubSkillIntakePlan.objects.count() == before


def test_user_bound_mcp_key_makes_an_upload_plan_as_its_user(
    user, organization, workspace, make_skill_files
):
    # A user-bound MCP key is a private principal: it acts as its user, with
    # the same owner, workspace and write checks as the user's own key.
    key = OrgApiKey.objects.create(
        name="Synthetic MCP key",
        api_key=f"test-{uuid4()}",
        secret_key=f"test-{uuid4()}",
        type="mcp",
        user=user,
        organization=organization,
        workspace=workspace,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    plan = upload_plan(
        client, {"one/SKILL.md": make_skill_files(name="mcp-one")[0]["content"]}
    )
    stored = HubSkillIntakePlan.objects.get(pk=plan["id"])
    assert stored.owner_id == user.pk
    assert stored.workspace_id == workspace.pk


def test_mcp_key_of_a_viewer_cannot_publish_or_revise_its_plan(
    user, organization, workspace, principal, make_skill_files
):
    key = OrgApiKey.objects.create(
        name="Synthetic MCP key",
        api_key=f"test-{uuid4()}",
        secret_key=f"test-{uuid4()}",
        type="mcp",
        user=user,
        organization=organization,
        workspace=workspace,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    plan = upload_plan(
        client, {"one/SKILL.md": make_skill_files(name="mcp-viewer")[0]["content"]}
    )
    item = plan["inventory"]["items"][0]
    # The key keeps working, but its user can now only read the workspace.
    downgrade(principal, viewer=True)
    url = BASE + f"import/plans/{plan['id']}/"
    published = client.post(
        url + "publish/",
        publish_body(plan, item),
        format="json",
        HTTP_IDEMPOTENCY_KEY=str(uuid4()),
    )
    assert published.status_code == 403, published.data
    assert published.data["code"] == "permission_denied"
    revised = client.post(
        url + "revise/",
        {
            "expected_fingerprint": plan["fingerprint"],
            "items": [{"item_key": item["key"], "name": "mcp-renamed"}],
        },
        format="json",
    )
    assert revised.status_code == 403, revised.data
    assert revised.data["code"] == "permission_denied"


def zip_file(entries):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for path, text in entries.items():
            archive.writestr(path, text.encode("utf-8"))
    return SimpleUploadedFile(
        "skills.zip", output.getvalue(), content_type="application/zip"
    )


def upload_plan(client, entries):
    response = client.post(
        BASE + "import/plans/", {"files": [zip_file(entries)]}, format="multipart"
    )
    assert response.status_code == 200, response.data
    assert response["Cache-Control"] == "private, no-store"
    return response.data["result"]


def publish_body(plan, item, **overrides):
    return {
        "item_key": item["key"],
        "expected_fingerprint": plan["fingerprint"],
        "expected_head_version": item["expected_head_version"],
        "expected_head_digest": item["expected_head_digest"],
        "expected_digest": item["digest"],
        "acknowledge_warnings": True,
        "labels": [],
        **overrides,
    }


def test_upload_plan_publish_replay_revise_and_scope(
    admin, other_scope, make_skill_files
):
    plan = upload_plan(
        admin,
        {
            "one/SKILL.md": make_skill_files(name="http-one")[0]["content"],
            "two/SKILL.md": make_skill_files(name="http-two")[0]["content"],
        },
    )
    items = {row["root"]: row for row in plan["inventory"]["items"]}
    assert "payload" not in plan and "content" not in items["one"]["files"][0]
    assert items["one"]["status"] == "new" and items["one"]["blockers"] == []
    url = BASE + f"import/plans/{plan['id']}/"
    body, key = publish_body(plan, items["one"]), str(uuid4())
    assert admin.post(url + "publish/", body, format="json").status_code == 428
    foreign = other_scope.post(
        url + "publish/", body, format="json", HTTP_IDEMPOTENCY_KEY=key
    )
    assert foreign.status_code == 404
    response = admin.post(
        url + "publish/", body, format="json", HTTP_IDEMPOTENCY_KEY=key
    )
    assert response.status_code == 200, response.data
    assert response["Cache-Control"] == "private, no-store"
    result = response.data["result"]
    assert result["status"] == "created" and result["name"] == "http-one"
    assert result["version"] == 1 and result["labels_moved"] == []
    replay = admin.post(url + "publish/", body, format="json", HTTP_IDEMPOTENCY_KEY=key)
    assert replay.data == response.data
    changed = admin.post(
        url + "publish/",
        {**body, "labels": ["staging"]},
        format="json",
        HTTP_IDEMPOTENCY_KEY=key,
    )
    assert changed.status_code == 409
    assert changed.data["code"] == "idempotency_conflict"
    stale = admin.post(
        url + "publish/",
        publish_body(plan, items["two"], expected_fingerprint="sha256:" + "0" * 64),
        format="json",
        HTTP_IDEMPOTENCY_KEY=str(uuid4()),
    )
    assert stale.status_code == 409 and stale.data["code"] == "candidate_changed"
    unknown_field = admin.post(
        url + "publish/",
        {**publish_body(plan, items["two"]), "files": []},
        format="json",
        HTTP_IDEMPOTENCY_KEY=str(uuid4()),
    )
    assert unknown_field.status_code == 400
    revise_url, two = url + "revise/", items["two"]["key"]
    revise_body = {
        "expected_fingerprint": plan["fingerprint"],
        "items": [{"item_key": two, "name": "http-renamed"}],
    }
    assert other_scope.post(revise_url, revise_body, format="json").status_code == 404
    bad_name = admin.post(
        revise_url,
        {**revise_body, "items": [{"item_key": two, "name": "Bad Name"}]},
        format="json",
    )
    assert bad_name.status_code == 400 and bad_name.data["code"] == "invalid_name"
    empty = admin.post(revise_url, {**revise_body, "items": []}, format="json")
    assert empty.status_code == 400
    revised = admin.post(revise_url, revise_body, format="json")
    assert revised.status_code == 200, revised.data
    child = revised.data["result"]
    row = child["inventory"]["items"][0]
    assert row["rename"] == {"from": "http-two", "to": "http-renamed"}
    assert row["parent_plan_id"] == plan["id"] and "content" not in row["files"][0]
    published = admin.post(
        BASE + f"import/plans/{child['id']}/publish/",
        publish_body(child, row),
        format="json",
        HTTP_IDEMPOTENCY_KEY=str(uuid4()),
    )
    assert published.status_code == 200, published.data
    assert published.data["result"]["name"] == "http-renamed"


def test_plan_kinds_do_not_cross_between_intake_and_upload_routes(
    admin, make_skill_files
):
    upload = upload_plan(
        admin, {"one/SKILL.md": make_skill_files(name="kind-one")[0]["content"]}
    )
    intake, _ = preview_intake(admin, make_skill_files)
    base = BASE + f"intake/{upload['id']}/"
    assert admin.get(base).status_code == 404
    assert admin.get(base + "receipts/").status_code == 404
    accept = admin.post(
        base + "accept/",
        decision(upload),
        format="json",
        HTTP_IDEMPOTENCY_KEY=str(uuid4()),
    )
    assert accept.status_code == 404
    reconcile = admin.post(
        base + "reconcile/",
        {
            "item_key": upload["inventory"]["items"][0]["key"],
            "expected_fingerprint": upload["fingerprint"],
            "files": [],
        },
        format="json",
    )
    assert reconcile.status_code == 404
    review = admin.post(
        base + "review/",
        {
            "item_key": upload["inventory"]["items"][0]["key"],
            "expected_fingerprint": upload["fingerprint"],
        },
        format="json",
    )
    assert review.status_code == 404
    item = intake["inventory"]["items"][0]
    wrong = BASE + f"import/plans/{intake['id']}/"
    published = admin.post(
        wrong + "publish/",
        {
            "item_key": item["key"],
            "expected_fingerprint": intake["fingerprint"],
            "expected_head_version": None,
            "expected_head_digest": None,
            "expected_digest": "sha256:" + "0" * 64,
        },
        format="json",
        HTTP_IDEMPOTENCY_KEY=str(uuid4()),
    )
    assert published.status_code == 404
    revised = admin.post(
        wrong + "revise/",
        {
            "expected_fingerprint": intake["fingerprint"],
            "items": [{"item_key": item["key"]}],
        },
        format="json",
    )
    assert revised.status_code == 404
    assert admin.get(BASE + f"intake/{intake['id']}/").status_code == 200
