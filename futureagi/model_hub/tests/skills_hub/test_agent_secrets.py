"""A model cannot store a suspected secret for others, whatever it acknowledges."""

import hashlib
import json
from dataclasses import replace
from uuid import uuid4

import pytest

from mcp_server.api_executor import (
    APIExecutionError,
    DjangoAPIExecutor,
    MCPRequestContext,
)
from mcp_server.generated_registry import GeneratedToolRegistry
from mcp_server.tests.test_streamable_transport import (
    protocol_client as protocol_client,
)
from model_hub.models.skills_hub import HubSkill, HubSkillDraft, HubSkillVersion
from model_hub.models.skills_hub_r3 import HubSkillIntakePlan
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.r3.import_plans import accept_import, preview_import
from model_hub.services.skills_hub.r3.push_plans import (
    preview_push,
    restore_skill_version,
)
from model_hub.services.skills_hub.r3.upload_plans import preview_upload_plan
from model_hub.services.skills_hub.v11.types import SkillPrincipal, SkillScope
from model_hub.services.skills_hub.v12.authoring import (
    create_context,
    restore_context,
    save_context_draft,
)
from model_hub.services.skills_hub.v12.releases import remove_context_label
from model_hub.tests.skills_hub.r3_l02.test_push import accept as accept_push
from model_hub.tests.skills_hub.r3_l02.test_upload_plans import publish as publish_item
from model_hub.tests.skills_hub.r3_l02.test_upload_plans import zip_upload
from model_hub.tests.skills_hub.r3_l03.conftest import publish_context as context_tools

pytestmark = pytest.mark.django_db
publish_context = context_tools
MADE_UP = "hunter2Wq8zXkP4tLmN7"
KEY = "sk-hunter2wq8zxkp4tlmn7"
SECRET = f"password = '{MADE_UP}'\n"
SKILL = (
    "---\nname: refund-policy\ndescription: Use when a customer asks for a refund. "
    "Gives limits and steps.\n---\n# Steps\n"
)
CLEAN = [{"path": "SKILL.md", "content": SKILL}]
FILES = [{"path": "SKILL.md", "content": SKILL + SECRET}]
ACK = {"acknowledge_warnings": True}


@pytest.fixture
def principal(organization, workspace, user):
    return SkillPrincipal(
        SkillScope(organization.pk, workspace.pk), user.pk, None, "human"
    )


@pytest.fixture
def by_person(auth_client):
    """The web app of a signed-in person."""

    def call(method, path, body, status):
        answer = getattr(auth_client, method)(
            f"/model-hub/skills/{path}", body, format="json"
        )
        assert answer.status_code == status, answer.data
        return answer.data["result"]

    return call


@pytest.fixture
def by_agent(user, organization, workspace):
    """Any Skills route the way a tool reaches it: the MCP executor."""
    template = GeneratedToolRegistry.from_manifest().get("publish_skill")
    context = MCPRequestContext(
        user=user, organization=organization, workspace=workspace
    )

    def call(method, path, body):
        tool = replace(
            template,
            input_schema={"type": "object"},
            request={
                "method": method,
                "path": f"/model-hub/skills/{path}",
                "parameters": {
                    "path": [],
                    "query": [],
                    "body": [key for key in body if key != "idempotency_key"],
                    "headers": {"idempotency_key": "Idempotency-Key"},
                },
            },
        )
        return DjangoAPIExecutor().execute_sync(tool, body, context)

    return call


def refused(call, *args, **kwargs):
    with pytest.raises((APIExecutionError, SkillsHubError)) as error:
        call(*args, **kwargs)
    if isinstance(error.value, SkillsHubError):
        code, detail = error.value.code, error.value.detail
    else:
        assert error.value.status_code == 422, error.value
        code, detail = error.value.data["code"], error.value.data
    assert code == "secret_suspected", (code, str(error.value))
    # Where it is, never what it is.
    assert MADE_UP not in f"{error.value} {json.dumps(detail, default=str)}"
    return str(error.value)


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(
    "arguments",
    [
        {"files": FILES},
        {"files": [*CLEAN, {"path": "scripts/run.sh", "content": SECRET}]},
        {"files": [*CLEAN, {"path": f"password='{MADE_UP}'.md", "content": "Hi"}]},
        {"files": CLEAN, "note": SECRET},
        {"files": CLEAN, "tags": [KEY]},
        {"files": CLEAN, "labels": [KEY]},
    ],
    ids=["skill", "script", "file-name", "note", "tag", "label"],
)
def test_the_publish_tool_refuses_what_a_model_acknowledged(
    auth_client, workspace, arguments, dry_run
):
    answer = auth_client.post(
        "/mcp/internal/tool-call/",
        {
            "tool_name": "publish_skill",
            "params": {**arguments, **ACK, "dry_run": dry_run},
        },
        format="json",
    )
    assert answer.status_code == 422, answer.data
    text = json.dumps(answer.json())
    assert "looks like a password or key" in text
    assert MADE_UP not in text and KEY not in text
    assert not HubSkill.no_workspace_objects.filter(workspace=workspace).exists()


@pytest.mark.parametrize(
    "tool, arguments",
    [
        ("update_skill_tags", {"tags": [KEY]}),
        ("set_skill_label", {"label": "staging", "version": 1, "note": SECRET}),
        ("set_skill_label", {"label": KEY, "version": 1}),
        (
            "replace_skill_version_labels",
            {"number": 1, "labels": ["dev"], "note": SECRET},
        ),
        ("replace_skill_version_labels", {"number": 1, "labels": [], "note": SECRET}),
    ],
    ids=["tags", "label-note", "label-name", "labels-note", "removal-note"],
)
def test_the_label_and_tag_tools_refuse_it(auth_client, by_person, tool, arguments):
    published = by_person("post", "publish/", {"files": CLEAN, "labels": ["qa"]}, 201)
    skill = HubSkill.no_workspace_objects.get(pk=published["skill"]["id"])
    if tool == "replace_skill_version_labels":
        arguments = {**arguments, "expected_release_revision": skill.release_revision}
    answer = auth_client.post(
        "/mcp/internal/tool-call/",
        {"tool_name": tool, "params": {"skill_id": str(skill.pk), **arguments}},
        format="json",
    )
    text = json.dumps(answer.json())
    assert answer.status_code == 422 and "looks like a password or key" in text, text
    assert MADE_UP not in text and KEY not in text
    skill.refresh_from_db()
    assert skill.tags == [] and skill.label_events.count() == 1


def test_a_release_request_refuses_it_from_a_model(auth_client, by_person):
    published = by_person("post", "publish/", {"files": CLEAN}, 201)
    pipeline = {
        "url": "https://ci.example/run/7",
        "configuration_identity": "nightly",
        "decision": SECRET,
        "trust": "operator_recorded_unimported",
        "recorded_by": str(uuid4()),
    }
    params = {
        "kind": "skill",
        "resource_id": published["skill"]["id"],
        "candidate_version_id": published["version"]["id"],
        "label": "production",
    }

    def preview(decision, **more):
        external = {**pipeline, "decision": decision}
        body = {**params, "external_pipeline": external, **more}
        return auth_client.post(
            "/mcp/internal/tool-call/",
            {"tool_name": "preview_skill_release_request", "params": body},
            format="json",
        )

    answer = preview(SECRET)
    assert answer.status_code == 422, answer.data
    assert "looks like a password or key" in json.dumps(answer.json())
    assert MADE_UP not in json.dumps(answer.json())
    assert preview("All cases passed.").status_code == 200

    # The name of the label is stored and shown to the reviewers too.
    answer = preview("All cases passed.", label=KEY)
    assert answer.status_code == 422, answer.data
    assert "looks like a password or key" in json.dumps(answer.json())
    assert KEY not in json.dumps(answer.json())


@pytest.mark.e2e
@pytest.mark.django_db(transaction=True)
async def test_the_publish_tool_refuses_it_over_the_mcp_protocol(protocol_client):
    async with protocol_client() as client:
        answer = await client.call_tool("publish_skill", {"files": FILES, **ACK})
    assert answer.isError, answer
    assert "looks like a password or key" in str(answer.content)
    assert MADE_UP not in str(answer)
    assert not await HubSkillVersion.objects.aexists()


def test_a_person_still_acknowledges_and_a_model_still_publishes_the_rest(
    by_person, by_agent
):
    # A real warning that is no secret: an empty file.
    empty = [*CLEAN, {"path": "references/later.md", "content": ""}]
    assert by_agent("POST", "publish/", {"files": empty, **ACK})["version"]
    published = by_person("post", "publish/", {"files": FILES, **ACK}, 201)
    assert published["version"]["number"] == 2


def test_a_hash_does_not_carry_what_a_person_acknowledged(
    by_person, by_agent, settings
):
    settings.SKILLS_FILE_REFS_ENABLED = True
    script = {"path": "scripts/run.sh", "content": SECRET}
    by_person("post", "publish/", {"files": [*CLEAN, script], **ACK}, 201)
    digest = hashlib.sha256(SECRET.encode()).hexdigest()
    root = {"path": "SKILL.md", "content": SKILL + "1. Read it.\n"}
    refused(
        by_agent,
        "POST",
        "publish/",
        {"files": [root, {"path": "scripts/run.sh", "sha256": digest}], **ACK},
    )


def test_every_other_skill_route_refuses_it_from_a_model(by_person, by_agent):
    """None of these is a tool today: a new one must not open the way again."""
    skill = by_person("post", "publish/", {"files": FILES, **ACK}, 201)["skill"]["id"]
    by_person("post", "publish/", {"files": CLEAN}, 201)
    version = {"files": FILES, "base_version": 2, **ACK}
    refused(by_agent, "POST", f"{skill}/versions/", version)
    refused(by_agent, "POST", f"{skill}/versions/1/restore/", {"note": ""})
    draft = {"files": FILES, "base_version": 2, "revision": 0}
    refused(by_agent, "PUT", f"{skill}/draft/", draft)
    # Nothing a later call of another client could publish.
    assert not HubSkillDraft.all_objects.filter(skill_id=skill).exists()
    refused(
        by_agent,
        "POST",
        "",
        {"name": "vpn-access", "description": f"Use {SECRET}", "tags": []},
    )
    refused(
        by_agent,
        "POST",
        "contexts/",
        {
            "name": "support-context",
            "description": "How the support agent works.",
            "tags": [],
            "files": [{"path": "AGENTS.md", "content": SECRET}],
            "idempotency_key": str(uuid4()),
        },
    )
    assert HubSkill.no_workspace_objects.count() == 1

    # A model cannot finish what a person began; the person can.
    by_person("put", f"{skill}/draft/", draft, 200)
    refused(by_agent, "POST", f"{skill}/draft/publish/", {"revision": 1, **ACK})
    assert HubSkillVersion.objects.filter(skill_id=skill).count() == 2
    by_person("post", f"{skill}/draft/publish/", {"revision": 1, **ACK}, 201)
    by_person("post", f"{skill}/versions/1/restore/", {"note": ""}, 201)


@pytest.mark.parametrize("kind", ["push", "upload", "import"])
def test_a_reviewed_plan_is_no_way_around(principal, kind):
    model = replace(principal, agent=True)
    uploads = zip_upload({"refund-policy/SKILL.md": SKILL + SECRET})

    def preview(who):
        if kind == "push":
            return preview_push(principal=who, files=FILES, mode="snapshot")
        if kind == "upload":
            return preview_upload_plan(principal=who, uploads=uploads)
        return preview_import(principal=who, uploads=uploads)

    def finish(who, plan):
        item = plan.inventory["items"][0]
        if kind == "push":
            return accept_push(who, plan)
        if kind == "upload":
            return publish_item(who, plan, item)
        return accept_import(
            principal=who,
            plan_id=plan.pk,
            item_key=item["key"],
            expected_fingerprint=plan.fingerprint,
            decision="replace",
            expected_head_version=None,
            expected_head_digest=None,
            rights_confirmed=True,
            idempotency_key=uuid4(),
        )

    refused(preview, model)
    # No plan is kept, so no other client can complete it.
    assert not HubSkillIntakePlan.objects.exists()
    plan = preview(principal)
    refused(finish, model, plan)
    assert not HubSkill.no_workspace_objects.exists()
    assert finish(principal, plan)


def test_a_reviewed_restoration_refuses_it_from_a_model(principal, by_person):
    published = by_person("post", "publish/", {"files": FILES, **ACK}, 201)

    def restore(who):
        return restore_skill_version(
            principal=who,
            resource_id=published["skill"]["id"],
            number=1,
            expected_head_version=1,
            expected_digest=published["version"]["digest"],
            note="",
            idempotency_key=uuid4(),
        )

    refused(restore, replace(principal, agent=True))
    assert restore(principal)["version"] == 2


def test_an_agent_context_refuses_it_from_a_model(principal, publish_context):
    model = replace(principal, agent=True)
    created = create_context(
        principal=principal,
        name="support-context",
        description="How the support agent works.",
        tags=[],
        files=[{"path": "AGENTS.md", "content": SECRET}],
        idempotency_key=uuid4(),
    )
    context = HubSkill.no_workspace_objects.get(pk=created["context_id"])

    def save(who):
        return save_context_draft(
            principal=who,
            context_id=context.pk,
            revision=1,
            base_version=None,
            files=[{"path": "AGENTS.md", "content": f"# Use\n{SECRET}"}],
            description="How the support agent works.",
            note="",
        )

    refused(save, model)
    assert HubSkillDraft.objects.get(skill=context).files[0]["content"] == SECRET
    refused(publish_context, context, principal=model)
    refused(
        remove_context_label,
        principal=model,
        context_id=context.pk,
        label="staging",
        request={"note": SECRET},
    )
    published = publish_context(context).version

    def restore(who):
        return restore_context(
            principal=who,
            context_id=context.pk,
            number=1,
            base_version=1,
            expected_digest=published.digest,
            note="",
            idempotency_key=uuid4(),
        )

    refused(restore, model)
    assert restore(principal).version.number == 2
