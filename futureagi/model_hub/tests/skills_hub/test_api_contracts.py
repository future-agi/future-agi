"""Validate actual JSON responses against the generated Skills response schemas."""

import json
import re
from functools import cache
from pathlib import Path
from uuid import uuid4

import pytest
from jsonschema import Draft7Validator

from model_hub.tests.skills_hub import test_api_endpoints as fixtures

BASE = fixtures.BASE
archive = fixtures.archive
client = fixtures.client
credentials = fixtures.credentials
pytestmark = pytest.mark.django_db


@cache
def swagger_contract():
    path = Path(__file__).resolve().parents[4] / "api_contracts/openapi/swagger.json"
    return json.loads(path.read_text())


def json_schema(value):
    """Convert Swagger 2 nullability to JSON Schema for the standard validator."""
    if isinstance(value, list):
        return [json_schema(item) for item in value]
    if not isinstance(value, dict):
        return value
    if value.get("x-json-value"):
        return {}
    if "x-oneOf" in value:
        result = {"oneOf": json_schema(value["x-oneOf"])}
    elif "x-anyOf" in value:
        result = {"anyOf": json_schema(value["x-anyOf"])}
    else:
        result = {
            key: json_schema(item) for key, item in value.items() if key != "x-nullable"
        }
    return {"anyOf": [result, {"type": "null"}]} if value.get("x-nullable") else result


def test_download_contracts_declare_zip_media_type():
    for path in (BASE + "download/", BASE + "{skill_id}/versions/{number}/download/"):
        operation = swagger_contract()["paths"][path]["get"]
        assert "application/zip" in operation["produces"]
        assert operation["responses"]["200"]["schema"]["type"] == "file"


def assert_contract(response):
    request = response.wsgi_request
    contract = swagger_contract()
    path = next(
        route
        for route in contract["paths"]
        if route.startswith(BASE)
        and re.fullmatch(re.sub(r"\{[^}]+\}", "[^/]+", route), request.path)
    )
    operation = contract["paths"][path][request.method.lower()]
    schema = operation["responses"][str(response.status_code)]["schema"]
    validator = Draft7Validator(
        json_schema({**schema, "definitions": contract["definitions"]})
    )
    validator.validate(json.loads(response.content))
    return response.json().get("result")


def test_library_content_and_overflow_match_schema(
    client, hub_skill, publish_skill, monkeypatch
):
    from model_hub.services.skills_hub import limits

    publish_skill(hub_skill)
    matched = assert_contract(client.get(BASE, {"content_search": "request"}))
    assert len(matched["results"][0]["content_matches"]) == 1
    monkeypatch.setattr(limits, "MAX_CONTENT_FILES", 0)
    overflow = client.get(BASE, {"content_search": "request"})
    assert (
        overflow.status_code == 503
        and overflow.data["code"] == "content_search_too_large"
    )
    assert_contract(overflow)


def test_actual_success_and_error_payloads_match_schema(client, make_skill_files):
    created = assert_contract(
        client.post(
            BASE,
            {
                "name": "help-desk",
                "description": "Use when a support request needs clear and verifiable instructions.",
            },
            format="json",
        )
    )
    assert created["latest"] is None
    path = BASE + created["id"] + "/"
    assert_contract(client.get(BASE))
    assert_contract(
        client.get(
            BASE,
            {
                "frontmatter_key": "metadata.owner",
                "frontmatter_op": "equals",
                "frontmatter_value": "x",
            },
        )
    )
    # Repeated filter keys leave the page shape unchanged.
    assert_contract(
        client.get(BASE, {"tag": ["a", "b"], "label": ["latest", "production"]})
    )
    assert_contract(client.get(BASE + "templates/"))
    assert_contract(client.get(path + "draft/"))
    assert_contract(
        client.post(BASE + "checks/", {"files": make_skill_files()}, format="json")
    )
    assert_contract(
        client.post(
            path + "draft/publish/",
            {"labels": ["production"], "expected_release_revision": 0},
            format="json",
        )
    )
    for route, query in [
        (path, {}),
        (path + "versions/", {}),
        (path + "versions/1/", {}),
        (path + "labels/", {}),
        (path + "labels/history/", {}),
        (path + "compare/", {"from": 1, "to": 1}),
        (path + "usage/", {}),
        (path + "versions/1/files/", {"path": "SKILL.md"}),
        (BASE + "resolve/", {"name": "help-desk"}),
    ]:
        assert_contract(client.get(route, query))
    assert_contract(client.get(path + "draft/"))
    assert_contract(client.get(BASE, {"page_size": 101}))
    assert_contract(
        client.post(
            BASE, {"name": "help-desk", "description": "Duplicate"}, format="json"
        )
    )
    assert_contract(
        client.post(
            path + "versions/",
            {"files": make_skill_files(), "base_version": None},
            format="json",
        )
    )
    assert_contract(client.post(BASE + "publish/", {"files": []}, format="json"))
    preview = assert_contract(
        client.post(
            BASE + "import/preview/",
            {"files": archive(make_skill_files())},
            format="multipart",
        )
    )
    assert_contract(
        client.post(
            BASE + "import/",
            {
                "files": archive(make_skill_files()),
                "selected": json.dumps([preview["bundles"][0]["key"]]),
            },
            format="multipart",
        )
    )


def test_upload_plan_responses_match_schema(client, make_skill_files):
    plan = assert_contract(
        client.post(
            BASE + "import/plans/",
            {"files": archive(make_skill_files(name="plan-import"))},
            format="multipart",
        )
    )
    item = plan["inventory"]["items"][0]
    revised = assert_contract(
        client.post(
            BASE + f"import/plans/{plan['id']}/revise/",
            {
                "expected_fingerprint": plan["fingerprint"],
                "items": [{"item_key": item["key"], "name": "plan-import-renamed"}],
            },
            format="json",
        )
    )
    renamed = revised["inventory"]["items"][0]
    assert renamed["rename"] == {"from": "plan-import", "to": "plan-import-renamed"}
    published = assert_contract(
        client.post(
            BASE + f"import/plans/{revised['id']}/publish/",
            {
                "item_key": renamed["key"],
                "expected_fingerprint": revised["fingerprint"],
                "expected_head_version": None,
                "expected_head_digest": None,
                "expected_digest": renamed["digest"],
                "acknowledge_warnings": True,
                "labels": [],
            },
            format="json",
            HTTP_IDEMPOTENCY_KEY=str(uuid4()),
        )
    )
    assert published["status"] == "created"
    # An error answer keeps the structured error contract.
    assert_contract(
        client.post(
            BASE + f"import/plans/{revised['id']}/revise/",
            {
                "expected_fingerprint": "sha256:" + "0" * 64,
                "items": [{"item_key": renamed["key"]}],
            },
            format="json",
        )
    )


def test_list_queries_declare_tag_and_label_as_repeated_keys():
    """Both list routes, as the generator documents them from current code.

    Generated clients must send ?tag=a&tag=b: bracket keys are unknown fields.
    """
    from django.urls import path
    from drf_yasg import openapi
    from drf_yasg.generators import OpenAPISchemaGenerator

    from model_hub.views import skills_context_authoring as contexts
    from model_hub.views import skills_hub as views

    schema = OpenAPISchemaGenerator(
        info=openapi.Info(title="Skills lists", default_version="v1"),
        patterns=[
            path("model-hub/skills/", views.SkillListView.as_view()),
            path("model-hub/skills/contexts/", contexts.ContextListView.as_view()),
        ],
    ).get_schema(request=None, public=True)
    contract = json.loads(json.dumps(schema))
    operations = [item["get"] for item in contract["paths"].values()]
    assert len(operations) == 2
    for operation in operations:
        parameters = {row["name"]: row for row in operation["parameters"]}
        for name in ("tag", "label"):
            parameter = parameters[name]
            assert (parameter["in"], parameter["type"]) == ("query", "array"), name
            assert parameter["items"]["type"] == "string", name
            assert parameter["collectionFormat"] == "multi", name


@pytest.mark.parametrize(
    "method,suffix,limit",
    [
        ("post", "versions/", 2000),
        ("post", "versions/1/restore/", 2000),
        ("post", "draft/publish/", 2000),
        ("put", "draft/", 2000),
        ("put", "labels/staging/", 500),
    ],
)
def test_oversized_notes_keep_the_service_error_code(
    client, hub_skill, make_skill_files, method, suffix, limit
):
    payload = {"note": "n" * (limit + 1)}
    if suffix == "versions/":
        payload["files"] = make_skill_files()
    elif suffix == "draft/":
        payload.update(files=make_skill_files(), base_version=None, revision=1)
    elif suffix.startswith("labels/"):
        payload["version"] = 1
    response = getattr(client, method)(
        BASE + str(hub_skill.pk) + "/" + suffix, payload, format="json"
    )
    assert response.status_code == 413
    assert response.data["code"] == "payload_too_large"
    assert_contract(response)


@cache
def live_push_contract():
    """The publish operation as the generator documents it from current code.

    The committed swagger.json is regenerated separately; this pins the
    response shapes before regeneration so the artifact can be checked against it.
    """
    from django.urls import path
    from drf_yasg import openapi
    from drf_yasg.generators import OpenAPISchemaGenerator

    from model_hub.views import skills_hub as views

    schema = OpenAPISchemaGenerator(
        info=openapi.Info(title="Skills push", default_version="v1"),
        patterns=[path("model-hub/skills/publish/", views.SkillPushView.as_view())],
    ).get_schema(request=None, public=True)
    return json.loads(json.dumps(schema))


def assert_live_push_contract(response):
    contract = live_push_contract()
    # The generator moves the common route prefix into basePath.
    (item,) = contract["paths"].values()
    operation = item["post"]
    schema = operation["responses"][str(response.status_code)]["schema"]
    Draft7Validator(
        json_schema({**schema, "definitions": contract["definitions"]})
    ).validate(json.loads(response.content))
    return response.json()


def live_outer_shape(name):
    """A Swagger 2 union's closed outer object, x-anyOf aside.

    json_schema() validates only the x-anyOf alternatives when they are present,
    so the closed optional properties are checked on their own.
    """
    definitions = live_push_contract()["definitions"]
    union = definitions[name]
    outer = {key: value for key, value in union.items() if key != "x-anyOf"}
    return Draft7Validator(json_schema({**outer, "definitions": definitions}))


def assert_live_unprocessable_outer_shape(response):
    """The Swagger 2 outer 422 detail object, x-anyOf aside, also fits the body."""
    live_outer_shape("SkillsHubUnprocessableDetail").validate(
        json.loads(response.content)["detail"]
    )


def assert_live_push_outcome_outer_shape(body):
    """The Swagger 2 outer 200 result object, x-anyOf aside, also fits the body."""
    live_outer_shape("SkillsHubPushOutcome").validate(body["result"])


def test_push_dry_run_conflict_and_refusal_bodies_match_the_live_contract(
    client, make_skill_files
):
    from model_hub.models.skills_hub import HubSkillVersion
    from model_hub.models.skills_hub_v12 import HubSkillContextQuarantine

    def post(body):
        return client.post(BASE + "publish/", body, format="json")

    files = make_skill_files()
    dry = assert_live_push_contract(post({"files": files, "dry_run": True}))
    assert dry["result"]["dry_run"] is True
    assert_live_push_outcome_outer_shape(dry)
    created = assert_live_push_contract(post({"files": files}))["result"]
    head = created["version"]
    unchanged = assert_live_push_contract(post({"files": files}))  # 200 unchanged
    assert unchanged["result"]["unchanged"] is True
    assert_live_push_outcome_outer_shape(unchanged)
    assert_live_push_outcome_outer_shape(
        assert_live_push_contract(post({"files": files, "dry_run": True}))
    )
    # The outer object is closed: an undocumented field does not fit it.
    outcome = live_outer_shape("SkillsHubPushOutcome")
    for result in (dry["result"], unchanged["result"]):
        assert not outcome.is_valid({**result, "undocumented": True})
    changed = make_skill_files(body="A changed instruction.")
    stale = post({"files": changed, "expected_head_version": 2})
    assert stale.status_code == 409 and stale.data["code"] == "stale_base"
    assert_live_push_contract(stale)
    labelled = assert_live_push_contract(
        post(
            {
                "files": changed,
                "labels": ["production"],
                "expected_release_revision": created["release_revision"],
            }
        )
    )["result"]
    conflict = post(
        {
            "files": make_skill_files(body="A stale edit."),
            "labels": ["production"],
            "expected_release_revision": created["release_revision"],
            "expected_head_version": head["number"],
            "expected_head_digest": head["digest"],
        }
    )
    assert conflict.status_code == 409 and conflict.data["code"] == "release_conflict"
    assert conflict.data["detail"]["latest_version"] == labelled["version"]["number"]
    assert_live_push_contract(conflict)
    checks_failed = post({"files": [], "dry_run": True})
    assert checks_failed.status_code == 422
    assert_live_push_contract(checks_failed)
    assert_live_unprocessable_outer_shape(checks_failed)
    version = HubSkillVersion.objects.select_related("skill").get(
        pk=labelled["version"]["id"]
    )
    HubSkillContextQuarantine.objects.create(
        organization_id=version.skill.organization_id,
        workspace_id=version.skill.workspace_id,
        version=version,
        revision=1,
        active=True,
        reason="Synthetic safety control",
    )
    for dry_run in (True, False):
        refused = post({"files": changed, "dry_run": dry_run})
        assert refused.status_code == 422, refused.data
        assert refused.data["code"] == "context_quarantined"
        assert_live_push_contract(refused)
        assert_live_unprocessable_outer_shape(refused)
    quarantined_dry = assert_live_push_contract(
        post({"files": make_skill_files(body="A replacement."), "dry_run": True})
    )
    assert quarantined_dry["result"]["changes"] is None
    assert_live_push_outcome_outer_shape(quarantined_dry)


def test_push_outcome_runtime_validation_checks_the_actual_result(
    client, make_skill_files
):
    """The declared 200 serializer validates real results, not its outer fields.

    Its optional outer fields only document the Swagger 2 shape. Runtime
    response checks run only in DEBUG or strict mode, so the declared
    serializer is exercised directly in strict mode.
    """
    from rest_framework.exceptions import ValidationError
    from rest_framework.response import Response

    from model_hub.serializers import skills_hub as s
    from tfc.utils.api_contracts import _validate_response

    declared = s.envelope(s.PushOutcome)  # The 200 the push view declares.

    def check(body):
        _validate_response("post", declared, Response(body), strict=True)

    def post(body, status):
        response = client.post(BASE + "publish/", body, format="json")
        assert response.status_code == status, response.data
        return response.json()

    files = make_skill_files()
    preview = post({"files": files, "dry_run": True}, 200)
    post({"files": files}, 201)
    unchanged = post({"files": files}, 200)
    assert preview["result"]["dry_run"] is True and unchanged["result"]["unchanged"]
    check(preview)
    check(unchanged)
    for invalid in (
        {},
        {"dry_run": True},
        {k: v for k, v in preview["result"].items() if k != "candidate_digest"},
        {**preview["result"], "action": "rename"},
        {k: v for k, v in unchanged["result"].items() if k != "version"},
        # Fits the optional outer union, but is neither complete variant.
        {**preview["result"], "dry_run": False},
        {"dry_run": False, "unchanged": True},
        # The former placeholder field names are not a valid result either.
        {"unchanged_push": unchanged["result"]},
        {"dry_run_preview": preview["result"]},
    ):
        with pytest.raises(ValidationError):
            check({"status": True, "result": invalid})


def test_unprocessable_runtime_validation_takes_a_full_result_or_empty_only(client):
    """The declared 422 serializer still checks the actual detail.

    Its optional outer fields only document the Swagger 2 shape: a partial
    check result, an unknown field or a non-object detail is still rejected.
    """
    from model_hub.serializers import skills_hub as s

    failed = client.post(
        BASE + "publish/", {"files": [], "dry_run": True}, format="json"
    )
    assert failed.status_code == 422 and failed.data["code"] == "checks_failed"
    body = failed.json()
    full = body["detail"]

    def valid(detail):
        return s.SkillsUnprocessableError(data={**body, "detail": detail}).is_valid()

    assert valid(full)
    assert valid({})
    for invalid in (
        {"items": []},
        {k: v for k, v in full.items() if k != "summary"},
        {**full, "undocumented": True},
        [],
        "Checks failed.",
        None,
    ):
        assert not valid(invalid), invalid


def test_generated_error_union_validates_structured_details_without_broad_fallback():
    contract = swagger_contract()
    validator = Draft7Validator(
        json_schema(
            {
                "$ref": "#/definitions/SkillsHubV11Error",
                "definitions": contract["definitions"],
            }
        )
    )
    for detail in ["Select a workspace.", {"revision": 7}, {"retry_at": None}]:
        validator.validate({"status": False, "detail": detail})
    for invalid_detail in [{"revision": "wrong"}, {"undocumented": True}, []]:
        assert not validator.is_valid({"status": False, "detail": invalid_detail})


@cache
def live_by_hash_contract():
    """The by-hash read as the generator documents it from current code."""
    from django.urls import path
    from drf_yasg import openapi
    from drf_yasg.generators import OpenAPISchemaGenerator

    from model_hub.views import skills_hub as views

    schema = OpenAPISchemaGenerator(
        info=openapi.Info(title="Skills by hash", default_version="v1"),
        patterns=[
            path(
                "model-hub/skills/<uuid:skill_id>/versions/<int:number>/files/by-hash/",
                views.SkillFilesByHashView.as_view(),
            )
        ],
    ).get_schema(request=None, public=True)
    return json.loads(json.dumps(schema))


def assert_live_by_hash_contract(response):
    contract = live_by_hash_contract()
    (item,) = contract["paths"].values()
    schema = item["get"]["responses"][str(response.status_code)]["schema"]
    Draft7Validator(
        json_schema({**schema, "definitions": contract["definitions"]})
    ).validate(json.loads(response.content))


def test_file_refs_bodies_match_the_live_contract(client, settings, make_skill_files):
    settings.SKILLS_FILE_REFS_ENABLED = True
    from model_hub.services.skills_hub.packages import file_sha256

    policy = "Policy."
    files = make_skill_files(
        extra=[{"path": "references/policy.md", "content": policy}]
    )
    created = assert_live_push_contract(
        client.post(BASE + "publish/", {"files": files}, format="json")
    )["result"]
    digest = file_sha256(policy)
    changed = make_skill_files(body="A changed instruction.")[0]

    def post(body):
        return client.post(BASE + "publish/", body, format="json")

    refused = post(
        {"files": [changed, {"path": "references/other.md", "sha256": "0" * 64}]}
    )
    assert refused.status_code == 422, refused.data
    assert refused.data["code"] == "file_refs_unresolved"
    assert_live_push_contract(refused)
    assert_live_unprocessable_outer_shape(refused)
    published = post(
        {"files": [changed, {"path": "references/policy.md", "sha256": digest}]}
    )
    assert published.status_code == 201, published.data
    assert_live_push_contract(published)
    invalid = post({"files": [changed, {"path": "references/policy.md"}]})
    assert invalid.status_code == 400 and invalid.data["code"] == "invalid_file_input"
    assert_live_push_contract(invalid)
    # The request documents both optional fields; exactly one is enforced at runtime.
    item = live_push_contract()["definitions"]["SkillsHubPushFileInput"]
    assert set(item["properties"]) == {"path", "content", "sha256"}
    assert item["required"] == ["path"]
    # The by-hash read, its empty-hash error and its missing-hash list.
    url = f"{BASE}{created['skill']['id']}/versions/1/files/by-hash/"
    found = client.get(url, {"hashes": f"{digest},{'0' * 64}"})
    assert found.status_code == 200, found.data
    assert found.data["result"]["missing"] == ["0" * 64]
    assert_live_by_hash_contract(found)
    bad = client.get(url, {"hashes": "not-a-hash"})
    assert bad.status_code == 400
    assert_live_by_hash_contract(bad)


def test_langfuse_preview_is_read_only_and_matches_schema(
    client, workspace, make_skill_files
):
    fixtures.push(client, make_skill_files())
    before = fixtures.row_counts(workspace)
    entries = [
        {
            "path": "langfuse-skills.lock",
            "content": json.dumps(
                {
                    "lockVersion": 1,
                    "skills": [
                        {
                            "path": "help-desk",
                            "name": "help-desk",
                            "selector": {"version": 2},
                            "version": 2,
                        }
                    ],
                }
            ),
        },
        {
            "path": "help-desk/SKILL.md",
            "content": make_skill_files(body="Review the new policy.")[0]["content"],
        },
        {
            "path": "another/SKILL.md",
            "content": make_skill_files(name="another")[0]["content"],
        },
    ]
    path = BASE + "import/preview/"
    boundary = "skills-lock-preview"
    parts = "".join(
        f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="{entry["path"]}"\r\nContent-Type: text/plain\r\n\r\n{entry["content"]}\r\n'
        for entry in entries
    )
    loose = assert_contract(
        client.post(
            path,
            data=(parts + f"--{boundary}--\r\n").encode(),
            content_type=f"multipart/form-data; boundary={boundary}",
        )
    )
    zipped = assert_contract(
        client.post(path, {"files": archive(entries)}, format="multipart")
    )
    assert fixtures.row_counts(workspace) == before
    assert loose["rejected"] == zipped["rejected"] == []
    for preview in (loose, zipped):
        assert [
            (b["name"], b["status"], b["file_count"]) for b in preview["bundles"]
        ] == [("another", "new", 1), ("help-desk", "changed", 1)]
        for bundle in preview["bundles"]:
            bundle.pop("key")  # Upload-specific selection handle.
    assert loose == zipped
    missing, matched = loose["bundles"]
    assert "entry missing" in missing["checks"]["items"][-1]["message"]
    assert "matched (v2)" in matched["checks"]["items"][-1]["message"]
