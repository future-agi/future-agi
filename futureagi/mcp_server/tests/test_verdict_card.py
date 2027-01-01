"""Skills release card discovery and execution."""

import json
from uuid import uuid4

import pytest

from mcp_server.api_executor import (
    APIExecutionError,
    DjangoAPIExecutor,
    MCPRequestContext,
)
from mcp_server.generated_registry import GeneratedToolRegistry
from mcp_server.tests.test_skills import FIRST_SKILL_CONTENT, required_tool
from mcp_server.tests.test_skills import release_reviewer as release_reviewer
from mcp_server.tests.test_streamable_transport import (
    protocol_client as protocol_client,
)
from mcp_server.verdict_card import MIME, TOOL, URI


@pytest.fixture
def execute(user, organization, workspace):
    executor = DjangoAPIExecutor()
    registry = GeneratedToolRegistry.from_manifest()

    def call(name, *, actor=user, scope=workspace, **args):
        context = MCPRequestContext(
            user=actor, organization=organization, workspace=scope
        )
        return executor.execute_sync(required_tool(registry, name), args, context)

    return call


def publish(call, suffix=""):
    return call(
        "publish_skill",
        files=[{"path": "SKILL.md", "content": FIRST_SKILL_CONTENT + suffix}],
    )["skill"]["id"]


def promote(call, card):
    return call(
        "set_skill_label",
        skill_id=card["skill_id"],
        label=card["label"],
        version=card["candidate"]["version"],
        expected_digest=card["candidate"]["digest"],
        expected_version=card["current_version"],
        expected_release_revision=card["release_revision"],
    )


@pytest.mark.django_db
def test_move_and_rollback(execute):
    skill_id = publish(execute)

    def read():
        return execute(TOOL, resource_id=skill_id, label="staging")

    first = read()
    assert first["comparison"] is first["rollback"] is None
    promote(execute, first)
    publish(execute, "Second edition.")
    second = read()
    assert second["current_version"] == 1
    assert second["rollback"] is None
    promote(execute, second)
    with pytest.raises(APIExecutionError) as stale:
        promote(execute, second)
    assert stale.value.status_code == 409
    card = read()
    assert card["comparison"]["verdict"] in {"watching", "not_enough_data"}
    assert card["comparison"]["event_id"] == card["rollback"]["event_id"]
    assert card["rollback"]["version"] == 1
    body = {
        "skill_id": skill_id,
        "label": "staging",
        "event_id": card["rollback"]["event_id"],
        "expected_digest": card["rollback"]["digest"],
        "expected_version": 2,
        "expected_release_revision": card["release_revision"],
        "idempotency_key": str(uuid4()),
    }
    assert execute("rollback_skill_label", **body)["path"] == "label_move"
    assert execute("rollback_skill_label", **body)["path"] == "label_move"
    assert read()["current_version"] == 1
    body["idempotency_key"] = str(uuid4())
    with pytest.raises(APIExecutionError) as stale:
        execute("rollback_skill_label", **body)
    assert stale.value.status_code == 409


@pytest.mark.django_db
def test_viewer_and_tenant(execute, organization, workspace):
    from accounts.tests.test_rbac_regressions import _make_workspace_user
    from mcp_server.tests.test_runtime_regressions import _org_member_with_own_workspace
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    viewer = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
        prefix="card-viewer",
    )
    skill_id = publish(execute)
    assert execute(TOOL, actor=viewer, resource_id=skill_id)["promotion_blocked"]
    member, other, _, _ = _org_member_with_own_workspace(organization, "card-other")
    with pytest.raises(APIExecutionError) as missing:
        execute(TOOL, actor=member, scope=other, resource_id=skill_id)
    assert missing.value.status_code == 404


@pytest.mark.e2e
@pytest.mark.django_db(transaction=True)
async def test_card_over_mcp(protocol_client, release_reviewer):
    async with protocol_client() as client:
        listed = next(t for t in (await client.list_tools()).tools if t.name == TOOL)
        assert listed.meta == {"ui": {"resourceUri": URI}}
        assert any(
            str(row.uri) == URI for row in (await client.list_resources()).resources
        )
        resource = (await client.read_resource(URI)).contents[0]
        assert resource.mimeType == MIME
        assert resource.meta["ui"]["csp"] == {
            "connectDomains": [],
            "resourceDomains": [],
        }
        assert "ui/initialize" in resource.text
        published = await client.call_tool(
            "publish_skill",
            {"files": [{"path": "SKILL.md", "content": FIRST_SKILL_CONTENT}]},
        )
        skill_id = published.structuredContent["skill"]["id"]
        result = await client.call_tool(TOOL, {"resource_id": skill_id})
        assert not result.isError, result
        assert json.loads(result.content[0].text) == result.structuredContent
        assert "no evaluation data" in result.structuredContent["summary"]
        card = result.structuredContent
        assert (
            card["protected"]
            and "submit_skill_release_request" in card["available_tools"]
        )
        review = (
            await client.call_tool(
                "preview_skill_release_request",
                {
                    "resource_id": skill_id,
                    "kind": "skill",
                    "label": card["label"],
                    "candidate_version_id": card["candidate"]["version_id"],
                },
            )
        ).structuredContent
        assert (
            review["packet"]["transition"]["expected_release_revision"]
            == card["release_revision"]
        )
        receipt = await client.call_tool(
            "submit_skill_release_request",
            {
                "packet": review["packet"],
                "expected_fingerprint": review["fingerprint"],
                "recipient_ids": [str(release_reviewer.pk)],
                "idempotency_key": str(uuid4()),
            },
        )
        assert receipt.structuredContent["status"] == "pending"
        latest = await client.call_tool(TOOL, {"resource_id": skill_id})
        assert latest.structuredContent["current_version"] is None


def test_card_discovery():
    tool = GeneratedToolRegistry.from_manifest().get("get_skill_release_verdict")
    assert tool is not None
    assert tool.to_mcp_tool().meta["ui"]["resourceUri"] == "ui://skills/release.html"


@pytest.mark.django_db
def test_protected_rollback_requires_review(execute, release_reviewer):
    skill_id = publish(execute)
    # Seed two production moves using the existing authorized admin tool.
    promote(execute, execute(TOOL, resource_id=skill_id))
    publish(execute, "Second edition.")
    promote(execute, execute(TOOL, resource_id=skill_id))
    card = execute(TOOL, resource_id=skill_id)
    undo = card["rollback"]
    args = {
        "skill_id": skill_id,
        "label": "production",
        "event_id": undo["event_id"],
        "expected_version": 2,
        "expected_release_revision": card["release_revision"],
        "expected_digest": undo["digest"],
        "idempotency_key": str(uuid4()),
    }
    with pytest.raises(APIExecutionError) as denied:
        execute("rollback_skill_label", **args)
    assert denied.value.status_code == 428
    assert denied.value.data["code"] == "release_precondition_required"
    preview = execute(
        "preview_skill_release_request",
        kind="skill",
        resource_id=skill_id,
        label="production",
        candidate_version_id=str(undo["version_id"]),
    )
    args.update(
        packet=preview["packet"],
        expected_fingerprint=preview["fingerprint"],
        recipient_ids=[str(release_reviewer.pk)],
    )
    receipt = execute("rollback_skill_label", **args)
    assert receipt["path"] == "release_request"
    assert receipt["request"]["status"] == "pending"
    assert execute(TOOL, resource_id=skill_id)["current_version"] == 2
