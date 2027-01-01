"""Skills catalog contracts and lossless reads through the real MCP executor."""

import hashlib
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from mcp_server.api_executor import (
    APIExecutionError,
    DjangoAPIExecutor,
    MCPRequestContext,
)
from mcp_server.constants import (
    DEFAULT_TOOL_GROUPS,
    TOOL_GROUPS,
    build_oauth_consent_groups,
)
from mcp_server.generated_registry import (
    DEFAULT_MANIFEST_PATH,
    GeneratedTool,
    GeneratedToolRegistry,
)
from mcp_server.models.usage import MCPUsageRecord
from mcp_server.response_limits import bounded_response
from mcp_server.tests.test_streamable_transport import (
    protocol_client as protocol_client,
)
from model_hub.models.skills_hub import HubSkill, HubSkillUsageDaily, HubSkillVersion
from model_hub.services.skills_hub.types import Actor
from model_hub.services.skills_hub.versions import create_skill, publish_by_name

SKILL_READS = {
    "get_skill_release_verdict",
    "preview_skill_release_request",
    "list_skills",
    "get_skill",
    "read_skill_file",
    "list_skill_versions",
    "list_agent_contexts",
    "get_agent_context",
    "list_agent_context_versions",
    "get_agent_context_snapshot",
    "get_skill_usage",
    "get_latest_skill_load",
}
SKILL_WRITES = {
    "rollback_skill_label",
    "publish_skill",
    "set_skill_label",
    "replace_skill_version_labels",
    "update_skill_tags",
    "submit_skill_release_request",
}
SKILLS = SKILL_READS | SKILL_WRITES


def required_tool(registry: GeneratedToolRegistry, name: str) -> GeneratedTool:
    tool = registry.get(name)
    assert tool is not None, f"Missing Skills tool: {name}"
    return tool


def test_skills_registry_count_and_default_group():
    registry = GeneratedToolRegistry.from_manifest()
    manifest = json.loads(DEFAULT_MANIFEST_PATH.read_text(encoding="utf-8"))
    assert registry.count() == manifest["tool_count"] == len(manifest["tools"]) > 0
    assert {tool.name for tool in registry.list_by_groups(["skills"])} == SKILLS
    assert len(SKILL_READS) == 12 and len(SKILL_WRITES) == 6
    assert "skills" in TOOL_GROUPS and "skills" in DEFAULT_TOOL_GROUPS
    for name in SKILLS:
        tool = required_tool(registry, name)
        assert tool.annotations["readOnlyHint"] == (name in SKILL_READS)
        assert tool.annotations["destructiveHint"] == (
            name in {"submit_skill_release_request", "rollback_skill_label"}
        )
        assert not tool.annotations["openWorldHint"]
        if name in {"preview_skill_release_request", "submit_skill_release_request"}:
            preview = name == "preview_skill_release_request"
            assert tool.request["method"] == "POST"
            assert tool.request["path"] == "/model-hub/skills/release-requests/" + (
                "preview/" if preview else ""
            )
            assert tool.annotations["idempotentHint"]
            # The Idempotency-Key header is the stable idempotency_key argument.
            assert "header" not in tool.request["parameters"]
            assert tool.request["parameters"].get("headers", {}) == (
                {} if preview else {"idempotency_key": "Idempotency-Key"}
            )
            assert set(tool.input_schema["required"]) == (
                {"resource_id", "kind", "candidate_version_id", "label"}
                if preview
                else {
                    "packet",
                    "expected_fingerprint",
                    "recipient_ids",
                    "idempotency_key",
                }
            )
        else:
            assert (tool.request["method"] == "GET") == (name in SKILL_READS)
            assert not tool.request["parameters"].get("header")
    assert (
        required_tool(registry, "list_skills").input_schema["properties"]["page_size"][
            "maximum"
        ]
        == 100
    )
    assert {"frontmatter_key", "frontmatter_op", "frontmatter_value"} <= set(
        required_tool(registry, "list_skills").request["parameters"]["query"]
    )
    manifest_tool = required_tool(registry, "get_skill")
    assert manifest_tool.input_schema["properties"]["file_limit"]["maximum"] == 25
    assert manifest_tool.input_schema["properties"]["file_offset"]["maximum"] == 200
    assert {"file_offset", "file_limit"} <= set(
        manifest_tool.request["parameters"]["query"]
    )
    assert "next_file_offset" in manifest_tool.description


def test_skills_consent_discloses_release_request_changes():
    assert TOOL_GROUPS["skills"]["access"] == "destructive"
    groups = build_oauth_consent_groups(["prompts"])
    skills = next(group for group in groups if group["slug"] == "skills")
    assert not skills["checked"]
    disclosure = skills["description"].lower()
    assert "submit and revise release requests" in disclosure
    assert "remove or replace reviewers" in disclosure
    assert "reset approval" in disclosure
    assert "supersede" in disclosure


def test_skills_openapi_has_all_routes_and_errors():
    contract = json.loads(
        (
            Path(__file__).resolve().parents[3] / "api_contracts/openapi/swagger.json"
        ).read_text()
    )
    paths = {
        path: item
        for path, item in contract["paths"].items()
        if path.startswith("/model-hub/skills/")
    }
    foundation_paths = {
        "/model-hub/skills/contexts/credentials/",
        "/model-hub/skills/contexts/credentials/{credential_id}/",
    }
    for prefix in ("consumption", "contexts"):
        foundation_paths.add(f"/model-hub/skills/{prefix}/resolve/")
        for suffix in ("access-check", "files", "manifest"):
            foundation_paths.add(
                f"/model-hub/skills/{prefix}/{{resource_id}}/versions/{{number}}/{suffix}/"
            )
    integration_paths = {
        "/model-hub/skills/spend-policy/",
        "/model-hub/skills/version-safety/{version_id}/",
        "/model-hub/skills/contexts/{context_id}/bindings/",
        "/model-hub/skills/contexts/{context_id}/consumers/",
        "/model-hub/skills/contexts/{context_id}/release-state/",
        "/model-hub/skills/contexts/bindings/{binding_id}/",
        "/model-hub/skills/contexts/bindings/{binding_id}/sessions/",
        "/model-hub/skills/contexts/bindings/{binding_id}/sessions/{session_id}/access-check/",
        "/model-hub/skills/contexts/bindings/{binding_id}/receipts/",
    }
    for prefix in ("", "contexts/"):
        base = f"/model-hub/skills/{prefix}"
        integration_paths.update(
            {
                base + "{resource_id}/draft/checkpoints/",
                base + "{resource_id}/draft/checkpoints/{checkpoint_id}/",
                base + "{resource_id}/draft/checkpoints/{checkpoint_id}/restore/",
                base + "{context_id}/versions/{number}/inspection/",
                base + "{context_id}/versions/{number}/inspection/files/",
            }
        )
    # Human authoring, release review and guarded campaigns are independent
    # additions, not extra legacy leaf routes. Pin every new route and method
    # rather than weakening the retained legacy inventory or error contracts.
    authoring_operations = {}
    for base, operations in (
        (
            "/model-hub/skills/contexts/",
            {
                "": {"get", "post"},
                "capabilities/": {"get"},
                "{context_id}/": {"get"},
                "{context_id}/dependencies/apply/": {"post"},
                "{context_id}/dependencies/preview/": {"post"},
                "{context_id}/draft/": {"delete", "get", "put"},
                "{context_id}/draft/acknowledge-head/": {"post"},
                "{context_id}/draft/files/": {"get"},
                "{context_id}/draft/head-review/": {"post"},
                "{context_id}/draft/publish/": {"post"},
                "{context_id}/draft/start/": {"post"},
                "{context_id}/release/review/": {"post"},
                "{context_id}/versions/": {"get"},
                "{context_id}/versions/{number}/": {"get"},
            },
        ),
        (
            "/model-hub/skills/contexts/campaigns/",
            {
                "": {"get", "post"},
                "{campaign_id}/": {"get"},
                "{campaign_id}/authorize/": {"post"},
                "{campaign_id}/cancel/": {"post"},
                "{campaign_id}/pause/": {"post"},
                "{campaign_id}/resume/": {"post"},
                "{campaign_id}/rollback/preview/": {"post"},
                "{campaign_id}/targets/": {"get"},
                "{campaign_id}/targets/{binding_id}/attempts/": {"post"},
                "{campaign_id}/targets/{binding_id}/claim/": {"post"},
                "{campaign_id}/targets/{binding_id}/observations/": {"get"},
                "{campaign_id}/targets/{binding_id}/plan/": {"put"},
            },
        ),
        (
            "/model-hub/skills/",
            {
                "release-requests/": {"get", "post"},
                "release-requests/preview/": {"post"},
                "release-requests/{request_id}/": {"get"},
                "release-requests/{request_id}/decisions/": {"post"},
                "release-requests/{request_id}/execute/": {"post"},
                "release-requests/{request_id}/receipt/": {"get"},
                "review-inbox/": {"get"},
                "review-inbox/{request_id}/seen/": {"post"},
            },
        ),
    ):
        authoring_operations.update(
            {base + suffix: allowed for suffix, allowed in operations.items()}
        )
    workflow_operations = {
        "/model-hub/skills/" + suffix: allowed
        for suffix, allowed in {
            "intake/preview/": {"post"},
            "intake/langfuse/preview/": {"post"},
            "intake/{plan_id}/": {"get"},
            "intake/{plan_id}/accept/": {"post"},
            "intake/{plan_id}/reconcile/": {"post"},
            "intake/{plan_id}/review/": {"post"},
            "intake/{plan_id}/receipts/": {"get"},
            # Reviewed Upload plans: preview, review again, publish one item.
            "import/plans/": {"post"},
            "import/plans/{plan_id}/publish/": {"post"},
            "import/plans/{plan_id}/revise/": {"post"},
            "{resource_id}/versions/{number}/migration-export/": {"get"},
            "contexts/{context_id}/captures/source/": {"post"},
            "contexts/{context_id}/captures/preview/": {"post"},
            "contexts/{context_id}/captures/{capture_id}/accept/": {"post"},
            "evidence/{source}/{source_id}/": {"get"},
            "evidence/{source}/{source_id}/annotations/": {"get", "post"},
            "{skill_id}/context-dependents/": {"get"},
            "contexts/{context_id}/test-runs/": {"get", "post"},
            "contexts/{context_id}/test-runs/preview/": {"post"},
            "contexts/{context_id}/test-runs/{run_id}/": {"get"},
            "contexts/{context_id}/test-runs/{run_id}/results/": {"get"},
            "contexts/{context_id}/test-runs/{run_id}/attempts/{attempt_id}/": {"get"},
            "contexts/{context_id}/test-runs/{run_id}/files/": {"get"},
            "contexts/{context_id}/test-runs/{run_id}/cancel/": {"post"},
            "contexts/{context_id}/test-runs/{run_id}/share/": {"post"},
        }.items()
    }
    # Application verification (native runs and the authenticated guest channel),
    # the whole-context Tests surface and release-request inspection/renewal are
    # a further independent addition. Pinned route by route, like the groups above.
    native_operations = {
        "/model-hub/skills/" + suffix: allowed
        for suffix, allowed in {
            "contexts/{context_id}/native/preview/": {"post"},
            "contexts/{context_id}/native/runs/": {"get", "post"},
            "contexts/{context_id}/native/runs/{evidence_id}/": {"get"},
            "contexts/{context_id}/native/runs/{evidence_id}/share/": {"post"},
            "contexts/{context_id}/native/runtime-configuration/": {"get"},
            "contexts/{context_id}/native/targets/": {"get", "post"},
            "contexts/{context_id}/native/targets/{binding_id}/": {"put"},
            "contexts/{context_id}/tests/": {"get", "put"},
            "native/attempts/{attempt_id}/failure/": {"post"},
            "native/attempts/{attempt_id}/health/": {"post"},
            "native/attempts/{attempt_id}/observations/": {"post"},
            "release-requests/inspection/": {"post"},
            "release-requests/native-evidence/{evidence_id}/share/": {"post"},
            "release-requests/options/": {"get"},
            "release-requests/{request_id}/renewal/": {"get", "post"},
        }.items()
    }
    authoring_paths = set(authoring_operations)
    workflow_paths = set(workflow_operations)
    native_paths = set(native_operations)
    assert len(authoring_paths) == 34
    assert len(workflow_paths) == 25
    assert len(native_paths) == 15
    assert foundation_paths <= paths.keys()
    assert integration_paths <= paths.keys()
    assert authoring_paths <= paths.keys()
    assert workflow_paths <= paths.keys()
    assert native_paths <= paths.keys()
    assert foundation_paths.isdisjoint(integration_paths)
    assert authoring_paths.isdisjoint(foundation_paths | integration_paths)
    assert workflow_paths.isdisjoint(
        foundation_paths | integration_paths | authoring_paths
    )
    assert native_paths.isdisjoint(
        foundation_paths | integration_paths | authoring_paths | workflow_paths
    )
    runtime_operations = {
        f"/model-hub/skills/{resource}/": {"get"}
        for resource in ("usage", "comparison", "loads", "filter-values")
    }
    runtime_paths = set(runtime_operations)
    assert runtime_paths <= paths.keys()
    assert runtime_paths.isdisjoint(
        foundation_paths
        | integration_paths
        | authoring_paths
        | workflow_paths
        | native_paths
    )
    # Workspace-admin webhook endpoints and their recent deliveries.
    webhook_operations = {
        "/model-hub/skills/webhooks/": {"get", "post"},
        "/model-hub/skills/webhooks/{endpoint_id}/": {"patch"},
        "/model-hub/skills/webhooks/{endpoint_id}/deliveries/": {"get"},
    }
    webhook_paths = set(webhook_operations)
    assert webhook_paths <= paths.keys()
    assert webhook_paths.isdisjoint(
        foundation_paths
        | integration_paths
        | authoring_paths
        | workflow_paths
        | native_paths
        | runtime_paths
    )
    legacy_paths = {
        path: item
        for path, item in paths.items()
        if path
        not in foundation_paths
        | integration_paths
        | authoring_paths
        | workflow_paths
        | native_paths
        | runtime_paths
        | webhook_paths
    }
    # A8 adds the admin-only archived list, restore review and restore to the human (legacy) surface.
    archived_operations = {
        "/model-hub/skills/archived/": {"get"},
        "/model-hub/skills/archived/{resource_id}/restore-review/": {"get"},
        "/model-hub/skills/archived/{resource_id}/restore/": {"post"},
        # The deployment's effective Skills limits, read by the editors and import screens.
        "/model-hub/skills/limits/": {"get"},
    }
    for path, allowed in archived_operations.items():
        assert {"get", "post", "put", "patch", "delete"}.intersection(
            legacy_paths[path]
        ) == allowed, path
    # A label move's consequence and one-step rollback, with the receipt read by operation key.
    rollback_operations = {
        "/model-hub/skills/{skill_id}/labels/{label}/rollback/": {"get", "post"},
        "/model-hub/skills/{skill_id}/labels/{label}/rollback/receipts/{operation_key}/": {
            "get"
        },
    }
    for path, allowed in rollback_operations.items():
        assert {"get", "post", "put", "patch", "delete"}.intersection(
            legacy_paths[path]
        ) == allowed, path
    # Includes the by-hash file fetch, a REST read that no MCP tool exposes,
    # the version labels PUT, and the POST library search endpoint.
    assert {"get", "post", "put", "patch", "delete"}.intersection(
        legacy_paths["/model-hub/skills/search/"]
    ) == {"post"}
    assert len(legacy_paths) == 55
    # 162 without the webhook routes, plus the 3 webhook paths.
    assert len(paths) == 165
    methods = {"get", "post", "put", "patch", "delete"}
    for path, allowed in (
        authoring_operations
        | workflow_operations
        | native_operations
        | runtime_operations
        | webhook_operations
    ).items():
        assert methods.intersection(paths[path]) == allowed, path
    assert sum(map(len, authoring_operations.values())) == 39
    assert sum(map(len, workflow_operations.values())) == 27
    assert sum(map(len, native_operations.values())) == 19
    assert sum(len(methods.intersection(item)) for item in legacy_paths.values()) == 68
    assert (
        sum(len(methods.intersection(paths[path])) for path in foundation_paths) == 11
    )
    assert (
        sum(len(methods.intersection(paths[path])) for path in integration_paths) == 25
    )
    for item in paths.values():
        for method in methods.intersection(item):
            assert {"400", "401", "403", "404", "409", "413", "422"} <= item[method][
                "responses"
            ].keys()


@pytest.mark.django_db
def test_read_skill_file_reassembles_100kib_through_executor(
    user, organization, workspace
):
    registry = GeneratedToolRegistry.from_manifest()
    executor = DjangoAPIExecutor()
    context = MCPRequestContext(
        user=user, organization=organization, workspace=workspace
    )
    content = (
        "---\nname: large-skill\ndescription: Use when a long instruction file needs verified chunked retrieval.\n---\n\n"
        + ('A quoted "instruction" with unicode 雪 and a backslash \\.\n' * 2200)
    )
    assert len(content.encode()) > 100 * 1024
    published = publish_by_name(
        organization=organization,
        workspace=workspace,
        actor=Actor(user=user, api_key=None),
        files=[{"path": "SKILL.md", "content": content}],
        note="",
        labels=["production"],
        expected_release_revision=0,
        tags=[],
        acknowledge_warnings=True,
    )
    manifest = executor.execute_sync(
        required_tool(registry, "get_skill"),
        {"name": "large-skill", "include_content": True},
        context,
    )
    assert "content" not in manifest["files"][0]
    assert manifest["version_id"] == str(published.version.pk)
    text, offset = "", 0
    while True:
        response = executor.execute_sync(
            required_tool(registry, "read_skill_file"),
            {
                "skill_id": manifest["skill_id"],
                "number": manifest["version"],
                "path": "SKILL.md",
                "offset": offset,
            },
            context,
        )
        response = bounded_response(response)
        assert "_mcp" not in response
        assert len(json.dumps(response, ensure_ascii=False).encode()) < 65536
        assert len(response["text"].encode()) <= 24000
        assert response["sha256"] == hashlib.sha256(content.encode()).hexdigest()
        text += response["text"]
        if response["eof"]:
            assert response["next_offset"] is None
            break
        assert response["next_offset"] > offset
        offset = response["next_offset"]
    assert text.encode() == content.encode()
    assert list(HubSkillUsageDaily.objects.values_list("channel", "count")) == [
        ("mcp", 2)
    ]
    with pytest.raises(APIExecutionError) as error:
        executor.execute_sync(
            required_tool(registry, "get_skill"),
            {"name": "large-skill", "label": "missing"},
            context,
        )
    assert error.value.status_code == 404


@pytest.mark.django_db
def test_all_skill_tools_execute_against_generated_contract(
    user, organization, workspace
):
    registry = GeneratedToolRegistry.from_manifest()
    executor = DjangoAPIExecutor()
    context = MCPRequestContext(
        user=user, organization=organization, workspace=workspace
    )
    content = "---\nname: mcp-skill\ndescription: Use when a workspace needs reusable instructions for reviewing a request.\n---\n\nRead the request.\n"
    pushed = executor.execute_sync(
        required_tool(registry, "publish_skill"),
        {"files": [{"path": "SKILL.md", "content": content}]},
        context,
    )
    skill_id = pushed["skill"]["id"]
    before = executor.execute_sync(required_tool(registry, "list_skills"), {}, context)[
        "results"
    ][0]
    assert before["protected_label_names"] == ["production"]
    assert before["release_revision"] == 0
    label = executor.execute_sync(
        required_tool(registry, "set_skill_label"),
        {
            "skill_id": skill_id,
            "label": "production",
            "version": 1,
            "expected_version": None,
            "expected_release_revision": before["release_revision"],
        },
        context,
    )
    assert label["version"] == 1
    updated = executor.execute_sync(
        required_tool(registry, "update_skill_tags"),
        {"skill_id": skill_id, "tags": ["approved"]},
        context,
    )
    assert updated["tags"] == ["approved"]
    listed = executor.execute_sync(
        required_tool(registry, "list_skills"), {"tag": "approved"}, context
    )
    assert listed["count"] == 1
    assert listed["stats"]["in_production"] == 1


@pytest.mark.django_db
def test_publish_skill_dry_run_and_stale_head_write_nothing(
    user, organization, workspace
):
    """The generated tool carries dry_run and the head guard to the endpoint.

    A manifest that drops either field would turn these calls into real,
    unguarded publishes.
    """
    registry = GeneratedToolRegistry.from_manifest()
    executor = DjangoAPIExecutor()
    context = MCPRequestContext(
        user=user, organization=organization, workspace=workspace
    )
    tool = required_tool(registry, "publish_skill")
    guarded_fields = {"dry_run", "expected_head_version", "expected_head_digest"}
    assert guarded_fields <= set(tool.request["parameters"]["body"])
    assert guarded_fields <= set(tool.input_schema["properties"])
    content = "---\nname: guarded-skill\ndescription: Use when a workspace needs reusable instructions for reviewing a request.\n---\n\nRead the request.\n"
    files = [{"path": "SKILL.md", "content": content}]
    preview = executor.execute_sync(tool, {"files": files, "dry_run": True}, context)
    assert preview["dry_run"] is True and preview["action"] == "create"
    assert not HubSkill.no_workspace_objects.filter(workspace=workspace).exists()
    pushed = executor.execute_sync(tool, {"files": files}, context)
    pulled = pushed["version"]
    executor.execute_sync(
        tool,
        {"files": [{"path": "SKILL.md", "content": content + "\nCheck the reply.\n"}]},
        context,
    )
    skill_versions = HubSkillVersion.objects.filter(skill_id=pushed["skill"]["id"])
    assert skill_versions.count() == 2
    stale_files = [{"path": "SKILL.md", "content": content + "\nA stale edit.\n"}]
    for extra in ({}, {"dry_run": True}):
        with pytest.raises(APIExecutionError) as error:
            executor.execute_sync(
                tool,
                {
                    "files": stale_files,
                    "expected_head_version": pulled["number"],
                    "expected_head_digest": pulled["digest"],
                    **extra,
                },
                context,
            )
        assert error.value.status_code == 409, extra
    assert skill_versions.count() == 2
    assert HubSkill.no_workspace_objects.filter(workspace=workspace).count() == 1


FIRST_SKILL_CONTENT = (
    "---\nname: first-skill\n"
    "description: Use when a workspace needs reusable instructions for reviewing a request.\n"
    "---\n\nRead the request.\n"
)


@pytest.mark.django_db
def test_first_skill_playbook_sequence_through_executor(user, organization, workspace):
    """The tool calls the first-skill playbook makes, in its order."""
    registry = GeneratedToolRegistry.from_manifest()
    executor = DjangoAPIExecutor()
    context = MCPRequestContext(
        user=user, organization=organization, workspace=workspace
    )
    publish = required_tool(registry, "publish_skill")
    files = [{"path": "SKILL.md", "content": FIRST_SKILL_CONTENT}]

    who = executor.execute_sync(required_tool(registry, "whoami"), {}, context)
    assert who["organization"]["id"] == str(organization.id)
    assert who["default_workspace_id"] == str(workspace.id)

    preview = executor.execute_sync(publish, {"files": files, "dry_run": True}, context)
    assert preview["action"] == "create" and preview["next_version"] == 1
    assert not HubSkill.no_workspace_objects.filter(workspace=workspace).exists()

    pushed = executor.execute_sync(
        publish,
        {"files": files, "expected_head_version": None, "expected_head_digest": None},
        context,
    )
    assert pushed["unchanged"] is False and pushed["version"]["number"] == 1
    assert pushed["version"]["labels"] == []
    skill = HubSkill.no_workspace_objects.get(workspace=workspace)
    assert str(skill.pk) == pushed["skill"]["id"]
    assert not skill.labels.exists()

    listed = executor.execute_sync(
        required_tool(registry, "list_skill_versions"),
        {"skill_id": str(skill.pk), "page_size": 1},
        context,
    )
    assert listed["results"][0]["number"] == pushed["version"]["number"]
    assert listed["results"][0]["digest"] == pushed["version"]["digest"]
    assert not HubSkillUsageDaily.objects.exists()

    rerun = executor.execute_sync(publish, {"files": files, "dry_run": True}, context)
    assert rerun["action"] == "unchanged"
    with pytest.raises(APIExecutionError) as error:
        executor.execute_sync(
            publish,
            {
                "files": [
                    {"path": "SKILL.md", "content": FIRST_SKILL_CONTENT + "\nMore.\n"}
                ],
                "expected_head_version": None,
                "expected_head_digest": None,
            },
            context,
        )
    assert error.value.status_code == 409
    assert error.value.data["code"] == "stale_base"
    assert HubSkillVersion.objects.filter(skill=skill).count() == 1


@pytest.mark.django_db
def test_first_skill_stop_rule_on_draft_only_identity(user, organization, workspace):
    """A name held by a draft-only identity is not a create, so the agent stops."""
    registry = GeneratedToolRegistry.from_manifest()
    executor = DjangoAPIExecutor()
    context = MCPRequestContext(
        user=user, organization=organization, workspace=workspace
    )
    create_skill(
        organization=organization,
        workspace=workspace,
        actor=Actor(user=user, api_key=None),
        name="first-skill",
        description="Use when a workspace needs reusable instructions for reviewing a request.",
        tags=[],
    )
    skill = HubSkill.no_workspace_objects.get(workspace=workspace)
    assert not HubSkillVersion.objects.filter(skill=skill).exists()
    preview = executor.execute_sync(
        required_tool(registry, "publish_skill"),
        {
            "files": [{"path": "SKILL.md", "content": FIRST_SKILL_CONTENT}],
            "dry_run": True,
            "expected_head_version": None,
            "expected_head_digest": None,
        },
        context,
    )
    assert preview["head_version"] is None
    assert preview["action"] == "publish"
    assert not HubSkillVersion.objects.filter(skill=skill).exists()


@pytest.mark.django_db
def test_first_skill_dry_run_needs_write_access(user, organization, workspace):
    from accounts.tests.test_rbac_regressions import _make_workspace_user
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    viewer = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
        prefix="skills-viewer",
    )
    registry = GeneratedToolRegistry.from_manifest()
    executor = DjangoAPIExecutor()
    context = MCPRequestContext(
        user=viewer, organization=organization, workspace=workspace
    )
    with pytest.raises(APIExecutionError) as error:
        executor.execute_sync(
            required_tool(registry, "publish_skill"),
            {
                "files": [{"path": "SKILL.md", "content": FIRST_SKILL_CONTENT}],
                "dry_run": True,
            },
            context,
        )
    assert error.value.status_code == 403
    assert not HubSkill.no_workspace_objects.filter(workspace=workspace).exists()


@pytest.mark.django_db
def test_first_skill_warning_branch(user, organization, workspace):
    registry = GeneratedToolRegistry.from_manifest()
    executor = DjangoAPIExecutor()
    context = MCPRequestContext(
        user=user, organization=organization, workspace=workspace
    )
    publish = required_tool(registry, "publish_skill")
    files = [
        {"path": "SKILL.md", "content": FIRST_SKILL_CONTENT},
        {"path": "references/empty.md", "content": ""},
    ]
    with pytest.raises(APIExecutionError) as error:
        executor.execute_sync(publish, {"files": files, "dry_run": True}, context)
    assert error.value.status_code == 422
    assert error.value.data["code"] == "warnings_unacknowledged"
    items = error.value.data["detail"]["items"]
    assert "file_empty" in {item["code"] for item in items}
    acknowledged = executor.execute_sync(
        publish,
        {"files": files, "dry_run": True, "acknowledge_warnings": True},
        context,
    )
    assert acknowledged["action"] == "create"
    assert not HubSkill.no_workspace_objects.filter(workspace=workspace).exists()


@pytest.mark.django_db
def test_first_skill_workspace_guard_turns_away_another_workspace(
    user, organization, workspace
):
    """whoami names the workspace a publish would go to, and no other is allowed.

    The playbook stops when whoami's default_workspace_id is not the workspace
    the user is looking at. The server side of that guard: a connection bound
    to one workspace reports it, and cannot publish, dry-run or read in a
    workspace its user is not a member of.
    """
    from mcp_server.tests.test_runtime_regressions import (
        _org_member_with_own_workspace,
    )

    member, own_workspace, _, _ = _org_member_with_own_workspace(
        organization, "playbook-member"
    )
    registry = GeneratedToolRegistry.from_manifest()
    executor = DjangoAPIExecutor()
    own = MCPRequestContext(
        user=member, organization=organization, workspace=own_workspace
    )
    elsewhere = MCPRequestContext(
        user=member, organization=organization, workspace=workspace
    )
    publish = required_tool(registry, "publish_skill")
    files = [{"path": "SKILL.md", "content": FIRST_SKILL_CONTENT}]

    who = executor.execute_sync(required_tool(registry, "whoami"), {}, own)
    assert who["organization"]["id"] == str(organization.id)
    assert who["default_workspace_id"] == str(own_workspace.id)
    assert who["default_workspace_id"] != str(workspace.id)
    allowed = executor.execute_sync(publish, {"files": files, "dry_run": True}, own)
    assert allowed["action"] == "create"

    for tool, arguments in (
        (required_tool(registry, "whoami"), {}),
        (publish, {"files": files, "dry_run": True}),
        (publish, {"files": files}),
    ):
        with pytest.raises(APIExecutionError) as error:
            executor.execute_sync(tool, arguments, elsewhere)
        assert error.value.status_code == 403, tool.name
    assert not HubSkill.no_workspace_objects.filter(organization=organization).exists()

    # The workspace whoami named is the one a real publish lands in.
    executor.execute_sync(publish, {"files": files}, own)
    skill = HubSkill.no_workspace_objects.get(organization=organization)
    assert str(skill.workspace_id) == who["default_workspace_id"]
    assert not HubSkill.no_workspace_objects.filter(workspace=workspace).exists()

    # Reads of the published skill are turned away from the other workspace too.
    versions = required_tool(registry, "list_skill_versions")
    listed = executor.execute_sync(versions, {"skill_id": str(skill.pk)}, own)
    assert [row["number"] for row in listed["results"]] == [1]
    with pytest.raises(APIExecutionError) as error:
        executor.execute_sync(versions, {"skill_id": str(skill.pk)}, elsewhere)
    assert error.value.status_code == 403


@pytest.mark.django_db
def test_publish_skill_hash_reference_keeps_file_text_out_of_the_usage_record(
    user, organization, workspace, settings, auth_client
):
    """A ref item publishes through the tool-call endpoint and stores only a hash.

    The endpoint is the path that writes MCPUsageRecord for a tool call, so the
    stored request_params are read back from the record that call wrote.
    """
    settings.SKILLS_FILE_REFS_ENABLED = True
    content = "---\nname: ref-skill\ndescription: Use when a workspace needs reusable instructions for reviewing a request.\n---\n\nRead the request.\n"
    policy = "Refunds above 100 need a lead's approval."
    # The first version is written outside the endpoint, so the one publish_skill
    # record below is the ref publish.
    publish_by_name(
        organization=organization,
        workspace=workspace,
        actor=Actor(user=user, api_key=None),
        files=[
            {"path": "SKILL.md", "content": content},
            {"path": "references/policy.md", "content": policy},
        ],
        note="",
        labels=[],
        acknowledge_warnings=True,
    )
    digest = hashlib.sha256(policy.encode()).hexdigest()
    arguments = {
        "files": [
            {"path": "SKILL.md", "content": content + "\nCheck the reply.\n"},
            {"path": "references/policy.md", "sha256": digest},
        ]
    }
    response = auth_client.post(
        "/mcp/internal/tool-call/",
        {"tool_name": "publish_skill", "params": arguments},
        format="json",
    )
    assert response.status_code == 200, response.content
    assert response.data["result"]["data"]["version"]["number"] == 2
    stored = MCPUsageRecord.objects.get(tool_name="publish_skill")
    assert stored.response_status == "success"
    # The record keeps request params as sent, minus secret-named keys, so a ref
    # item stores a hash where a content item would store file text.
    assert stored.request_params["files"][1] == {
        "path": "references/policy.md",
        "sha256": digest,
    }
    assert policy not in json.dumps(stored.request_params)
    # Batch fetch by hash is a REST/SDK read; no tool exposes it.
    registry = GeneratedToolRegistry.from_manifest()
    assert not any(
        "by-hash" in listed.request["path"] for listed in registry.list_all()
    )


@pytest.mark.django_db
def test_publish_skill_hash_reference_is_refused_when_the_flag_is_off(
    user, organization, workspace, settings
):
    settings.SKILLS_FILE_REFS_ENABLED = False
    registry = GeneratedToolRegistry.from_manifest()
    executor = DjangoAPIExecutor()
    context = MCPRequestContext(
        user=user, organization=organization, workspace=workspace
    )
    content = "---\nname: ref-off-skill\ndescription: Use when a workspace needs reusable instructions for reviewing a request.\n---\n\nRead the request.\n"
    digest = hashlib.sha256(b"Refunds above 100 need a lead's approval.").hexdigest()
    with pytest.raises(APIExecutionError) as error:
        executor.execute_sync(
            required_tool(registry, "publish_skill"),
            {
                "files": [
                    {"path": "SKILL.md", "content": content},
                    {"path": "references/policy.md", "sha256": digest},
                ]
            },
            context,
        )
    # The message the REST path returns for file_refs_disabled.
    assert error.value.status_code == 400
    assert "Sending files by hash is not enabled" in str(error.value)
    assert not HubSkill.no_workspace_objects.filter(workspace=workspace).exists()


@pytest.mark.django_db
def test_set_history_label_through_executor(user, organization, workspace):
    registry = GeneratedToolRegistry.from_manifest()
    executor = DjangoAPIExecutor()
    context = MCPRequestContext(
        user=user, organization=organization, workspace=workspace
    )
    versions: list[HubSkillVersion] = []
    for body in ("Read the request.", "Read the updated instructions."):
        versions.append(
            publish_by_name(
                organization=organization,
                workspace=workspace,
                actor=Actor(user=user, api_key=None),
                files=[
                    {
                        "path": "SKILL.md",
                        "content": (
                            "---\nname: history-skill\n"
                            "description: Use when a workspace needs reusable instructions for reviewing a request.\n"
                            f"---\n\n{body}\n"
                        ),
                    }
                ],
                note="",
                labels=["history"] if not versions else [],
                tags=[],
                acknowledge_warnings=True,
            ).version
        )
    skill = versions[0].skill
    moved = executor.execute_sync(
        required_tool(registry, "set_skill_label"),
        {
            "skill_id": str(skill.pk),
            "label": "history",
            "version": 2,
            "expected_version": 1,
        },
        context,
    )
    assert moved["name"] == "history" and moved["version_id"] == str(versions[1].pk)
    with pytest.raises(APIExecutionError) as error:
        executor.execute_sync(
            required_tool(registry, "set_skill_label"),
            {
                "skill_id": str(skill.pk),
                "label": "history",
                "version": 1,
                "expected_version": 1,
            },
            context,
        )
    assert error.value.status_code == 409
    assert skill.labels.get(name="history").version_id == versions[1].pk


@pytest.mark.django_db
def test_replace_skill_version_labels_through_executor(user, organization, workspace):
    registry = GeneratedToolRegistry.from_manifest()
    executor = DjangoAPIExecutor()
    context = MCPRequestContext(
        user=user, organization=organization, workspace=workspace
    )
    tool = required_tool(registry, "replace_skill_version_labels")
    assert tool.group == "skills"
    assert tool.request["method"] == "PUT"
    assert tool.annotations["idempotentHint"] and not tool.annotations["readOnlyHint"]
    assert set(tool.input_schema["required"]) == {
        "skill_id",
        "number",
        "labels",
        "expected_release_revision",
    }
    assert {"expected_digest", "note"} <= set(tool.input_schema["properties"])
    versions: list[HubSkillVersion] = []
    for body, labels in (
        ("Read the request.", ["staging", "production"]),
        ("Read the updated instructions.", ["canary"]),
    ):
        versions.append(
            publish_by_name(
                organization=organization,
                workspace=workspace,
                actor=Actor(user=user, api_key=None),
                files=[
                    {
                        "path": "SKILL.md",
                        "content": (
                            "---\nname: replace-labels-skill\n"
                            "description: Use when a workspace needs reusable instructions for reviewing a request.\n"
                            f"---\n\n{body}\n"
                        ),
                    }
                ],
                note="",
                labels=labels,
                tags=[],
                acknowledge_warnings=True,
                # Only the new identity's protected production label needs one.
                **({"expected_release_revision": 0} if not versions else {}),
            ).version
        )
    skill = versions[0].skill
    skill.refresh_from_db()
    revision = skill.release_revision
    arguments = {"skill_id": str(skill.pk), "number": 2}
    replaced = executor.execute_sync(
        tool,
        {
            **arguments,
            "labels": ["staging", "qa"],
            "expected_release_revision": revision,
        },
        context,
    )
    assert replaced["version"]["id"] == str(versions[1].pk)
    assert replaced["labels"] == ["qa", "staging"]
    assert replaced["added"] == ["qa"]
    assert replaced["moved"] == [{"label": "staging", "from_version": 1}]
    assert replaced["removed"] == ["canary"]
    assert replaced["changed"] is True
    assert replaced["release_revision"] == revision + 3
    assert {row.name: row.version.number for row in skill.labels.all()} == {
        "production": 1,
        "qa": 2,
        "staging": 2,
    }
    # The same call with the old revision is stale: a structured conflict.
    with pytest.raises(APIExecutionError) as error:
        executor.execute_sync(
            tool,
            {**arguments, "labels": [], "expected_release_revision": revision},
            context,
        )
    assert error.value.status_code == 409
    assert error.value.data["code"] == "release_conflict"
    assert error.value.data["detail"] == {"release_revision": revision + 3}
    # Protected labels are refused outright, and nothing changes.
    with pytest.raises(APIExecutionError) as error:
        executor.execute_sync(
            tool,
            {
                **arguments,
                "labels": ["production"],
                "expected_release_revision": revision + 3,
            },
            context,
        )
    assert error.value.status_code == 403
    assert error.value.data["code"] == "protected_labels_not_settable"
    assert error.value.data["detail"]["protected_labels"] == ["production"]
    skill.refresh_from_db()
    assert skill.release_revision == revision + 3
    assert skill.labels.get(name="production").version_id == versions[0].pk


@pytest.mark.django_db
@pytest.mark.parametrize("path_character", ["x", "雪"])
def test_get_skill_pages_maximum_manifest_through_executor(
    user, organization, workspace, path_character
):
    registry = GeneratedToolRegistry.from_manifest()
    executor = DjangoAPIExecutor()
    context = MCPRequestContext(
        user=user, organization=organization, workspace=workspace
    )
    # 200 files, 255-character paths and legal frontmatter whose expanded metadata
    # would exceed the response budget. SKILL.md remains the lossless source.
    content = (
        "---\nname: many-files\n"
        "description: Use when every supporting file must be discoverable without truncation.\n"
        "metadata:\n  original: &original "
        + "m" * 12000
        + "\n"
        + "".join(f"  copy{index}: *original\n" for index in range(8))
        + "---\n\nRead only the references needed for the task.\n"
    )
    files = [{"path": "SKILL.md", "content": content}] + [
        {
            "path": "references/" + path_character * 236 + f"-{index:04}.md",
            "content": f"Reference {index}.",
        }
        for index in range(199)
    ]
    assert len(files) == 200 and len(files[-1]["path"]) == 255
    published = publish_by_name(
        organization=organization,
        workspace=workspace,
        actor=Actor(user=user, api_key=None),
        files=files,
        note="",
        labels=["production"],
        tags=[],
        acknowledge_warnings=True,
        expected_release_revision=0,
    ).version
    arguments = {"name": "many-files"}
    received: list[dict[str, str | int]] = []
    while True:
        manifest = executor.execute_sync(
            required_tool(registry, "get_skill"), arguments, context
        )
        assert len(json.dumps(manifest, ensure_ascii=False).encode()) < 65536
        assert "_mcp" not in manifest and "frontmatter" not in manifest
        assert manifest["version_id"] == str(published.pk)
        assert manifest["digest"] == published.digest
        assert manifest["file_count"] == 200
        assert manifest["file_offset"] == len(received)
        assert 0 < len(manifest["files"]) <= 25
        received.extend(manifest["files"])
        offset = manifest["next_file_offset"]
        if offset is None:
            break
        assert offset == len(received)
        # Pin continuation requests even if the original request selected a label.
        arguments = {
            "name": "many-files",
            "version": manifest["version"],
            "file_offset": offset,
        }
    expected = [
        {
            "path": file["path"],
            "size_bytes": len(file["content"].encode()),
            "sha256": hashlib.sha256(file["content"].encode()).hexdigest(),
        }
        for file in sorted(files, key=lambda item: item["path"])
    ]
    assert received == expected
    # The final, formerly unreachable file remains readable using immutable IDs.
    last = files[-1]
    chunk = executor.execute_sync(
        required_tool(registry, "read_skill_file"),
        {
            "skill_id": manifest["skill_id"],
            "number": manifest["version"],
            "path": last["path"],
        },
        context,
    )
    assert chunk["eof"] and chunk["text"] == last["content"]
    assert chunk["sha256"] == hashlib.sha256(last["content"].encode()).hexdigest()


def _publish_context(user, organization, workspace, files):
    """Create and publish an agent context through the real authoring services."""
    from model_hub.models.skills_hub import HubSkill
    from model_hub.services.skills_hub.v11.types import SkillPrincipal, SkillScope
    from model_hub.services.skills_hub.v12.authoring import (
        acknowledge_context_head,
        create_context,
        get_compiled_draft,
        publish_context_draft,
        review_context_head,
    )

    principal = SkillPrincipal(
        SkillScope(organization.pk, workspace.pk), user.pk, None, "human"
    )
    created = create_context(
        principal=principal,
        name="support-context",
        description="Support handling with a reviewed shared policy.",
        tags=["support"],
        files=files,
        idempotency_key=uuid4(),
    )
    context = HubSkill.no_workspace_objects.get(pk=UUID(created["context_id"]))
    draft = context.drafts.get(user_id=user.pk)
    compiled = get_compiled_draft(
        principal=principal, context_id=context.pk, revision=draft.revision
    )
    review = review_context_head(
        principal=principal, context_id=context.pk, revision=draft.revision
    )
    draft = acknowledge_context_head(
        principal=principal,
        context_id=context.pk,
        revision=draft.revision,
        expected_digest=compiled.digest,
        expected_head_version=review["expected_head_version"],
        review_fingerprint=review["review_fingerprint"],
    )
    version = publish_context_draft(
        principal=principal,
        context_id=context.pk,
        revision=draft.revision,
        base_version=draft.base_version,
        expected_digest=compiled.digest,
        expected_head_version=draft.expected_head_version,
        review_fingerprint=draft.head_review_fingerprint,
        acknowledge_warnings=True,
        note="first snapshot",
        idempotency_key=uuid4(),
    ).version
    return context, version


@pytest.mark.django_db
def test_history_and_context_reads_are_inspection_only(user, organization, workspace):
    registry = GeneratedToolRegistry.from_manifest()
    executor = DjangoAPIExecutor()
    context = MCPRequestContext(
        user=user, organization=organization, workspace=workspace
    )
    actor = Actor(user=user, api_key=None)
    for body in ("Read the request.", "Read the updated request."):
        published = publish_by_name(
            organization=organization,
            workspace=workspace,
            actor=actor,
            files=[
                {
                    "path": "SKILL.md",
                    "content": (
                        "---\nname: history-reads\n"
                        "description: Use when a workspace needs reusable instructions for reviewing a request.\n"
                        f"---\n\n{body}\n"
                    ),
                }
            ],
            note=f"note for {body}",
            labels=[],
            tags=[],
            acknowledge_warnings=True,
        )
    skill_id = str(published.version.skill_id)
    page = executor.execute_sync(
        required_tool(registry, "list_skill_versions"),
        {"skill_id": skill_id, "page_size": 1},
        context,
    )
    assert page["count"] == 2 and page["total_pages"] == 2
    assert [row["number"] for row in page["results"]] == [2]
    assert page["results"][0]["digest"] == published.version.digest
    second = executor.execute_sync(
        required_tool(registry, "list_skill_versions"),
        {"skill_id": skill_id, "page_size": 1, "page": 2},
        context,
    )
    assert [row["number"] for row in second["results"]] == [1]

    files = [{"path": "AGENTS.md", "content": "# Instructions\n\nBe precise.\n"}] + [
        {"path": f"docs/ref-{index:02}.md", "content": f"Reference {index}.\n"}
        for index in range(29)
    ]
    agent_context, context_version = _publish_context(
        user, organization, workspace, files
    )
    listed = executor.execute_sync(
        required_tool(registry, "list_agent_contexts"), {"tag": "support"}, context
    )
    assert [row["id"] for row in listed["results"]] == [str(agent_context.pk)]
    assert listed["results"][0]["kind"] == "agent_context"
    # Leaf skills never appear in the context list.
    assert skill_id not in {row["id"] for row in listed["results"]}
    detail = executor.execute_sync(
        required_tool(registry, "get_agent_context"),
        {"context_id": str(agent_context.pk)},
        context,
    )
    assert detail["context"]["id"] == str(agent_context.pk)
    assert detail["latest"]["number"] == context_version.number
    assert detail["release_state"]["latest_version"] == context_version.number
    versions = executor.execute_sync(
        required_tool(registry, "list_agent_context_versions"),
        {"context_id": str(agent_context.pk)},
        context,
    )
    assert [row["digest"] for row in versions["results"]] == [context_version.digest]

    received, offset = [], 0
    while True:
        snapshot = executor.execute_sync(
            required_tool(registry, "get_agent_context_snapshot"),
            {
                "context_id": str(agent_context.pk),
                "number": context_version.number,
                "file_offset": offset,
            },
            context,
        )
        assert len(json.dumps(snapshot, ensure_ascii=False).encode()) < 65536
        assert snapshot["distribution_blocked"] is False
        assert snapshot["descriptor"]["entrypoint"] == "AGENTS.md"
        manifest = snapshot["manifest"]
        assert manifest["digest"] == context_version.digest
        # Publishing adds the generated context descriptor to the authored files.
        assert manifest["file_count"] == len(files) + 1
        assert 0 < len(manifest["files"]) <= 25
        received.extend(file["path"] for file in manifest["files"])
        if manifest["next_file_offset"] is None:
            break
        offset = manifest["next_file_offset"]
    assert len(received) == len(set(received)) == len(files) + 1
    assert received == sorted(received)
    assert {file["path"] for file in files} < set(received)
    assert snapshot["descriptor"]["descriptor_path"] in received

    # A user-bound MCP key is a private principal, so key-authenticated MCP
    # sessions reach the private context reads as well.
    from accounts.models import OrgApiKey

    key = OrgApiKey.objects.create(
        name="Synthetic MCP key",
        type="mcp",
        user=user,
        api_key=f"test-{uuid4()}",
        secret_key=f"test-{uuid4()}",
        organization=organization,
        workspace=workspace,
    )
    keyed = MCPRequestContext(
        user=user, organization=organization, workspace=workspace, api_key=key
    )
    for name, arguments in (
        ("get_agent_context", {"context_id": str(agent_context.pk)}),
        (
            "get_agent_context_snapshot",
            {"context_id": str(agent_context.pk), "number": context_version.number},
        ),
    ):
        assert executor.execute_sync(required_tool(registry, name), arguments, keyed)

    # Context IDs are rejected by leaf-skill history, and inspection reads
    # record neither fetches nor loads.
    with pytest.raises(APIExecutionError) as error:
        executor.execute_sync(
            required_tool(registry, "list_skill_versions"),
            {"skill_id": str(agent_context.pk)},
            context,
        )
    assert error.value.status_code == 404
    assert not HubSkillUsageDaily.objects.exists()


@pytest.mark.django_db
def test_list_tools_take_one_tag_and_label_or_several(user, organization, workspace):
    """One string or a list sent as repeated keys; any of the values matches."""
    registry = GeneratedToolRegistry.from_manifest()
    executor = DjangoAPIExecutor()
    context = MCPRequestContext(
        user=user, organization=organization, workspace=workspace
    )
    for name in ("list_skills", "list_agent_contexts"):
        properties = required_tool(registry, name).input_schema["properties"]
        for field in ("tag", "label"):
            branches = [branch["type"] for branch in properties[field]["anyOf"]]
            assert branches == ["string", "array", "null"], (name, field)
    published = publish_by_name(
        organization=organization,
        workspace=workspace,
        actor=Actor(user=user, api_key=None),
        files=[
            {
                "path": "SKILL.md",
                "content": (
                    "---\nname: tagged-skill\ndescription: Use when a workspace "
                    "needs reusable instructions for reviewing a request.\n"
                    "---\n\nRead the request.\n"
                ),
            }
        ],
        note="",
        labels=["production"],
        expected_release_revision=0,
        tags=["approved"],
        acknowledge_warnings=True,
    )
    skill_id = str(published.version.skill_id)
    for arguments, expected in (
        ({"tag": "approved"}, [skill_id]),
        ({"label": "production"}, [skill_id]),
        ({"tag": ["missing", "approved"]}, [skill_id]),
        ({"label": ["staging", "production"]}, [skill_id]),
        ({"tag": ["approved"], "label": ["latest", "staging"]}, [skill_id]),
        ({"tag": ["missing", "other"]}, []),
    ):
        listed = executor.execute_sync(
            required_tool(registry, "list_skills"), arguments, context
        )
        assert [row["id"] for row in listed["results"]] == expected, arguments
    agent_context, _ = _publish_context(
        user,
        organization,
        workspace,
        [{"path": "AGENTS.md", "content": "# Instructions\n\nBe precise.\n"}],
    )
    for tag in ("support", ["missing", "support"]):
        listed = executor.execute_sync(
            required_tool(registry, "list_agent_contexts"), {"tag": tag}, context
        )
        assert [row["id"] for row in listed["results"]] == [str(agent_context.pk)]


@pytest.mark.django_db
def test_usage_and_load_reads_never_report_a_fetch_as_a_load(
    user, organization, workspace, monkeypatch
):
    from django.utils import timezone

    from model_hub.services.skills_hub import runtime_api, runtime_loads

    registry = GeneratedToolRegistry.from_manifest()
    executor = DjangoAPIExecutor()
    context = MCPRequestContext(
        user=user, organization=organization, workspace=workspace
    )
    version = publish_by_name(
        organization=organization,
        workspace=workspace,
        actor=Actor(user=user, api_key=None),
        files=[
            {
                "path": "SKILL.md",
                "content": "---\nname: runtime-reads\ndescription: Use when a workspace needs reusable instructions for reviewing a request.\n---\n\nRead the request.\n",
            }
        ],
        note="",
        labels=[],
        tags=[],
        acknowledge_warnings=True,
    ).version
    now = timezone.now()
    HubSkillUsageDaily.objects.create(
        skill=version.skill,
        version=version,
        day=now.date(),
        channel="sdk",
        consumer_key="credential:private",
        consumer_label="private credential",
        sdk_version="0.8.0",
        sdk_language="python",
        tracing_mode="on",
        count=1,
        last_at=now,
    )

    class EmptyAnalytics:
        def execute_ch_query(self, sql, params, **kwargs):
            return SimpleNamespace(data=[], row_count=0)

    monkeypatch.setattr(runtime_api, "V2AnalyticsQueryService", EmptyAnalytics)
    monkeypatch.setattr(runtime_loads, "V2AnalyticsQueryService", EmptyAnalytics)

    latest = executor.execute_sync(
        required_tool(registry, "get_latest_skill_load"),
        {
            "resource_id": str(version.skill_id),
            "kind": "skill",
            "since": (now - timedelta(minutes=5)).isoformat(),
        },
        context,
    )
    assert latest["load"] is None
    assert latest["fetch"]["sdk_version"] == "0.8.0"
    assert latest["fetch"]["can_record"] is True
    assert "private" not in json.dumps(latest)

    usage = executor.execute_sync(
        required_tool(registry, "get_skill_usage"),
        {
            "from": (now - timedelta(days=1)).isoformat(),
            "to": now.isoformat(),
            "skill_ids": str(version.skill_id),
            "limit": 100,
        },
        context,
    )
    assert usage["rows"] == []
    assert usage["next_cursor"] is None
    assert len(json.dumps(usage, ensure_ascii=False).encode()) < 65536
    with pytest.raises(APIExecutionError) as error:
        executor.execute_sync(
            required_tool(registry, "get_skill_usage"),
            {"from": now.isoformat(), "to": now.isoformat(), "limit": 101},
            context,
        )
    assert error.value.status_code == 400


def _release_reviewer(organization, workspace):
    from accounts.tests.test_rbac_regressions import _make_workspace_user
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    return _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="release-reviewer",
    )


@pytest.fixture
def release_reviewer(organization, workspace):
    return _release_reviewer(organization, workspace)


@pytest.mark.django_db
def test_skill_release_request_through_executor(
    user, organization, workspace, release_reviewer
):
    from accounts.tests.test_rbac_regressions import _make_workspace_user
    from mcp_server.tests.test_runtime_regressions import _org_member_with_own_workspace
    from model_hub.services.skills_hub.v11.types import SkillPrincipal, SkillScope
    from model_hub.tests.skills_hub.r3_l05.test_release_requests import (
        approve,
        text_run,
    )
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    registry = GeneratedToolRegistry.from_manifest()
    executor = DjangoAPIExecutor()
    context = MCPRequestContext(
        user=user, organization=organization, workspace=workspace
    )
    preview = required_tool(registry, "preview_skill_release_request")
    submit = required_tool(registry, "submit_skill_release_request")
    publish = required_tool(registry, "publish_skill")
    first = executor.execute_sync(
        publish,
        {
            "files": [{"path": "SKILL.md", "content": FIRST_SKILL_CONTENT}],
            "labels": ["production"],
            "expected_release_revision": 0,
        },
        context,
    )
    skill = HubSkill.no_workspace_objects.get(pk=first["skill"]["id"])
    second = executor.execute_sync(
        publish,
        {
            "files": [
                {"path": "SKILL.md", "content": FIRST_SKILL_CONTENT + "Check again.\n"}
            ]
        },
        context,
    )
    args = {
        "resource_id": str(skill.pk),
        "kind": "skill",
        "candidate_version_id": second["version"]["id"],
        "label": "production",
    }

    def rejected(tool, body, status, actor=context, *, code=None):
        with pytest.raises(APIExecutionError) as error:
            executor.execute_sync(tool, body, actor)
        assert error.value.status_code == status
        if code:
            assert error.value.data["code"] == code

    rejected(preview, {}, 400)
    rejected(preview, {**args, "label": "Invalid!"}, 400)
    for field in ("resource_id", "candidate_version_id"):
        rejected(preview, {**args, field: str(uuid4())}, 404)
    member, other, _, _ = _org_member_with_own_workspace(organization, "release")
    elsewhere = MCPRequestContext(
        user=member, organization=organization, workspace=other
    )
    rejected(preview, args, 404, elsewhere)

    assert preview.input_schema["properties"]["evidence"]["maxItems"] == 20
    packet_schema = submit.input_schema["definitions"]["SkillsContextReleasePacket"]
    assert packet_schema["properties"]["evidence"]["maxItems"] == 20
    assert submit.input_schema["properties"]["idempotency_key"]["type"] == "string"
    run = text_run(
        SkillPrincipal(
            SkillScope(organization.pk, workspace.pk), user.pk, None, "human"
        ),
        skill,
        skill.versions.get(number=2),
        baseline=skill.versions.get(number=1),
    )
    args["evidence"] = [
        {"source": "skills_text", "source_id": str(run.pk), "annotation_revision": 0}
    ]
    review = executor.execute_sync(preview, args, context)
    assert review["packet"]["evidence"][0]["configuration"]["text"]["judge"] is None
    transition = review["packet"]["transition"]
    assert transition["expected_version"] == 1
    assert transition["version"] == 2
    assert transition["expected_release_revision"] == skill.release_revision
    requests = skill.hub_skill_release_requests
    assert not requests.exists()

    body = {
        "packet": review["packet"],
        "expected_fingerprint": review["fingerprint"],
        "recipient_ids": [str(release_reviewer.pk)],
    }
    rejected(submit, body, 400)
    rejected(submit, {**body, "idempotency_key": "invalid"}, 400)
    body["idempotency_key"] = str(uuid4())
    rejected(submit, {**body, "recipient_ids": []}, 400)
    rejected(submit, {**body, "recipient_ids": [str(user.pk)]}, 400)
    rejected(submit, {**body, "revision": -1}, 400)
    rejected(
        submit,
        {**body, "expected_fingerprint": "sha256:" + "0" * 64},
        409,
        code="review_stale",
    )
    viewer = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
        prefix="release-viewer",
    )
    rejected(
        submit,
        body,
        403,
        MCPRequestContext(user=viewer, organization=organization, workspace=workspace),
    )
    assert not requests.exists()

    receipt = executor.execute_sync(submit, body, context)
    assert executor.execute_sync(submit, body, context) == receipt
    request = requests.get()
    assert receipt == {"id": str(request.pk), "revision": 1, "status": "pending"}
    assert request.author_id == user.pk and request.status == "pending"
    assert request.hub_skill_recipients.get().recipient_id == release_reviewer.pk
    assert request.hub_skill_packets.get().packet == review["packet"]
    # A revision can remove the original reviewer and invalidate their approval.
    approve(
        SkillPrincipal(
            SkillScope(organization.pk, workspace.pk),
            release_reviewer.pk,
            None,
            "human",
        ),
        receipt,
        review,
    )
    request.refresh_from_db()
    assert request.status == "approved"
    replacement = _release_reviewer(organization, workspace)
    update = {
        **body,
        "request_id": receipt["id"],
        "revision": 1,
        "recipient_ids": [str(replacement.pk)],
    }
    rejected(
        submit, update, 409, code="idempotency_conflict"
    )  # Same key, different body.
    revised = executor.execute_sync(
        submit, {**update, "idempotency_key": str(uuid4())}, context
    )
    assert revised == {**receipt, "revision": 2}
    request.refresh_from_db()
    assert request.status == "pending"
    assert request.hub_skill_recipients.get().recipient_id == replacement.pk
    rejected(
        submit, {**update, "idempotency_key": str(uuid4())}, 409, code="review_conflict"
    )
    assert skill.labels.get(name="production").version.number == 1
    assert skill.label_events.count() == 1

    # A separate admin move invalidates the old preview for a fresh submission.
    executor.execute_sync(
        required_tool(registry, "set_skill_label"),
        {
            "skill_id": str(skill.pk),
            "label": "production",
            "version": 2,
            "expected_version": 1,
            "expected_release_revision": skill.release_revision,
        },
        context,
    )
    rejected(
        submit, {**body, "idempotency_key": str(uuid4())}, 409, code="release_conflict"
    )
    assert requests.count() == 1


@pytest.mark.e2e
@pytest.mark.django_db(transaction=True)
async def test_skill_release_request_over_mcp(protocol_client, release_reviewer):
    async with protocol_client() as client:

        async def call(name, arguments):
            result = await client.call_tool(name, arguments)
            assert not result.isError, result
            return result.structuredContent

        published = await call(
            "publish_skill",
            {"files": [{"path": "SKILL.md", "content": FIRST_SKILL_CONTENT}]},
        )
        preview = await call(
            "preview_skill_release_request",
            {
                "resource_id": published["skill"]["id"],
                "kind": "skill",
                "label": "production",
                "candidate_version_id": published["version"]["id"],
            },
        )
        assert preview["packet"]["transition"]["expected_version"] is None
        receipt = await call(
            "submit_skill_release_request",
            {
                "packet": preview["packet"],
                "expected_fingerprint": preview["fingerprint"],
                "recipient_ids": [str(release_reviewer.pk)],
                "idempotency_key": str(uuid4()),
            },
        )
        assert receipt["status"] == "pending"
        assert receipt["revision"] == 1
