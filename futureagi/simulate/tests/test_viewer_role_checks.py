import uuid
from types import SimpleNamespace

import pytest
from django.urls import URLPattern, URLResolver, get_resolver
from rest_framework import status
from rest_framework.permissions import AllowAny

from accounts.tests.test_rbac_regressions import (
    _jwt_client,
    _make_workspace_user,
    _member_client,
    _viewer_client,
)
from agentcc.services.credential_manager import mask_key
from simulate.models import AgentDefinition, AgentVersion, RunTest
from simulate.services.agent_definition import sync_provider_credentials
from simulate.services.types.agent_definition import ProviderCredentialsInput
from simulate.tests.test_harness_locked_versions import (
    _environment,
    _scenarios,
    _suite,
)
from simulate.tests.test_harness_versioning_backfill import _RealisticStorage
from tfc.utils import storage_client

# Fixed, not uuid4(): these values are part of the pytest ids. Every CI shard
# collects the tests in its own process, and pytest-split runs each case
# exactly once only when all shards see the same ids.
ID = uuid.UUID("00000000-0000-4000-8000-000000000001")
OTHER = uuid.UUID("00000000-0000-4000-8000-000000000002")
ENVIRONMENT = f"/simulate/api/harness-environments/{ID}/"
JOBS = "/simulate/api/harness-jobs/"
AGENT = f"/simulate/agent-definitions/{ID}/"
WRITE_METHODS = ("post", "put", "patch", "delete")
RAW_KEY = "sk-viewer-role-check-123456"

VIEWER_REFUSALS = [
    ("post", f"{ENVIRONMENT}run/", "start a paid run"),
    ("post", f"{JOBS}{ID}/runs/", "start a paid run"),
    ("post", f"/simulate/run-tests/{ID}/execute/", "start a paid run"),
    ("post", f"/simulate/test-executions/{ID}/cancel/", "cancel a run"),
    ("post", f"/simulate/test-executions/{ID}/rerun-calls/", "rerun calls"),
    (
        "post",
        f"/simulate/v3/test-executions/{ID}/asks/check/",
        "check a question about calls",
    ),
    ("post", f"/simulate/v3/test-executions/{ID}/asks/", "ask a question about calls"),
    (
        "post",
        f"/simulate/v3/test-executions/{ID}/asks/{OTHER}/stop/",
        "stop a question about calls",
    ),
    ("post", f"{JOBS}secret-values/", "add or change secrets"),
    ("post", f"{JOBS}secret-files/", "add or change secrets"),
    ("post", f"{JOBS}bundles/", "upload an environment bundle"),
    ("post", f"{ENVIRONMENT}secrets/compare/", "compare secrets"),
    ("post", JOBS, "create an environment"),
    ("post", "/simulate/api/harness-environment-designs/", "create environment design"),
    (
        "post",
        "/simulate/api/certification-campaigns/",
        "start a certification campaign",
    ),
    (
        "post",
        f"/simulate/api/certification-campaigns/{ID}/cancel/",
        "cancel a certification campaign",
    ),
    (
        "post",
        "/simulate/api/harness-environment-designs/documents/",
        "upload environment design documents",
    ),
    (
        "post",
        f"/simulate/api/harness-environment-designs/{ID}/continue/",
        "continue environment design",
    ),
    ("post", "/simulate/api/harness-source-reviews/", "prepare environment sources"),
    (
        "post",
        f"/simulate/api/harness-source-reviews/{ID}/accept/",
        "accept environment sources",
    ),
    (
        "post",
        f"/simulate/api/harness-source-reviews/{ID}/cancel/",
        "cancel environment source review",
    ),
    (
        "post",
        f"/simulate/api/harness-source-reviews/{ID}/reprepare/",
        "repair environment source review",
    ),
    (
        "post",
        f"/simulate/api/harness-source-reviews/{ID}/scenario-generation/",
        "retry environment source scenario generation",
    ),
    (
        "post",
        f"{ENVIRONMENT}sources/uploads/prepare/",
        "prepare environment source uploads",
    ),
    ("post", f"{JOBS}{ID}/cancel/", "cancel a build"),
    ("post", f"{JOBS}{ID}/build-questions/{OTHER}/secret/", "answer a build question"),
    ("post", f"{JOBS}{ID}/conversation/messages/", "send messages to the builder"),
    ("patch", ENVIRONMENT, "edit an environment"),
    ("delete", ENVIRONMENT, "delete an environment"),
    ("delete", f"/simulate/api/rl-ui/{ID}/runs/tr_{OTHER}/", "delete a training run"),
    ("post", f"{ENVIRONMENT}versions/agent/", "create an agent version"),
    ("post", f"{ENVIRONMENT}versions/lock/", "lock versions"),
    ("post", f"{ENVIRONMENT}versions/unlock/", "unlock versions"),
    (
        "post",
        "/simulate/api/rl-ui/workspace/runs/delete/",
        "delete training runs",
    ),
    (
        "post",
        f"{ENVIRONMENT}versions/lock-split/choose/",
        "move a task between train and test",
    ),
    ("post", f"{ENVIRONMENT}nudges/{OTHER}/answer/", "answer a rebuild prompt"),
    ("post", f"{ENVIRONMENT}design-review/edits/", "change the environment's design"),
    (
        "delete",
        f"{ENVIRONMENT}design-review/edits/{OTHER.hex}/",
        "change the environment's design",
    ),
    (
        "post",
        f"{ENVIRONMENT}design-review/approve/",
        "approve the environment's design",
    ),
    (
        "post",
        f"{ENVIRONMENT}design-review/discard/",
        "discard the environment's design",
    ),
    (
        "post",
        f"{ENVIRONMENT}design-review/sources/retry/",
        "change the environment's sources",
    ),
    (
        "post",
        f"{ENVIRONMENT}design-review/sources/remove/",
        "change the environment's sources",
    ),
    ("post", f"{ENVIRONMENT}design-edits/edits/", "change the environment's design"),
    (
        "delete",
        f"{ENVIRONMENT}design-edits/edits/{OTHER.hex}/",
        "change the environment's design",
    ),
    (
        "post",
        f"{ENVIRONMENT}design-edits/approve/",
        "approve the environment's design",
    ),
    ("delete", f"{ENVIRONMENT}evaluations/{OTHER}/", "remove evaluations"),
    ("patch", f"{ENVIRONMENT}evaluations/{OTHER}/", "edit evaluations"),
    (
        "patch",
        f"{ENVIRONMENT}evaluations/{OTHER}/requirement/",
        "edit evaluations",
    ),
    ("post", f"{ENVIRONMENT}build/retry/", "start the build again"),
    ("post", f"{ENVIRONMENT}build/resume/", "resume the build"),
    ("post", f"{ENVIRONMENT}actors/", "change actors"),
    ("put", f"{ENVIRONMENT}actors/caller/", "change actors"),
    ("delete", f"{ENVIRONMENT}actors/caller/", "change actors"),
    ("post", f"{ENVIRONMENT}actor-validation/", "change actors"),
    ("put", f"{ENVIRONMENT}actor-limits/", "change actor limits"),
    ("post", f"{ENVIRONMENT}drafts/hand-edits/", "edit the environment's contract"),
    (
        "post",
        f"{ENVIRONMENT}drafts/hand-edits/{OTHER.hex}/undo/",
        "edit the environment's contract",
    ),
    ("post", f"{ENVIRONMENT}actor-unresolved/accept/", "change actors"),
    ("put", f"{ENVIRONMENT}observability/", "change observability"),
    ("put", f"{ENVIRONMENT}scenario-tags/scenarios/one/", "change scenario tags"),
    ("post", f"{ENVIRONMENT}scenario-tags/change/", "change scenario tags"),
    ("post", "/simulate/agent-definitions/create/", "create an agent"),
    ("put", f"{AGENT}edit/", "edit an agent"),
    ("post", f"{AGENT}versions/create/", "create an agent version"),
    ("post", f"{AGENT}versions/{OTHER}/activate/", "change the production version"),
    ("post", f"{AGENT}versions/change/", "create an agent version"),
    ("post", f"{AGENT}versions/{OTHER}/production/", "change the production version"),
    ("post", f"{AGENT}versions/{OTHER}/retry/", "retry an agent version check"),
    ("post", f"{AGENT}versions/{OTHER}/discard/", "discard an agent version"),
    ("post", f"{AGENT}found-check/", "confirm what a reading found"),
    ("post", f"{AGENT}tracing-pr/", "open a tracing pull request"),
    ("post", "/simulate/agents/scan/", "scan a source for agents"),
    ("post", f"/simulate/agents/scan/{ID}/stop/", "stop a scan"),
    ("post", "/simulate/agents/connect/", "connect an agent"),
    (
        "post",
        "/simulate/api/harness-releases/catalogue/open-environments/",
        "add an open environment",
    ),
    (
        "post",
        "/simulate/api/harness-releases/catalogue/interest/",
        "request support for a catalogue environment",
    ),
    (
        "post",
        "/simulate/api/harness-releases/fit/",
        "check how an agent fits an environment",
    ),
    (
        "post",
        "/simulate/api/harness-releases/customize/",
        "customize a ready environment",
    ),
    (
        "post",
        f"/simulate/api/harness-releases/customize/{ID}/continue/",
        "continue a copy",
    ),
    ("post", "/simulate/api/harness-adaptations/", "adapt an agent"),
    (
        "post",
        f"/simulate/api/harness-adaptations/{ID}/approve/",
        "approve an adaptation",
    ),
    ("post", "/simulate/api/harness-hosted-agents/", "create an environment"),
    (
        "post",
        "/simulate/api/harness-image-worlds/inspect/",
        "inspect a container image world",
    ),
    (
        "post",
        f"/simulate/api/harness-image-worlds/{ID}/review/",
        "review a container image world",
    ),
    (
        "post",
        f"/simulate/api/harness-image-worlds/{ID}/build/",
        "build a container image world",
    ),
    (
        "post",
        f"/simulate/api/harness-image-worlds/{ID}/prove/",
        "prove a container image world",
    ),
    (
        "post",
        f"/simulate/api/harness-image-worlds/{ID}/publish/",
        "publish a container image world",
    ),
    (
        "post",
        f"{ENVIRONMENT}agent-policy/",
        "change whether an environment follows production",
    ),
    (
        "post",
        f"/simulate/v3/test-executions/{ID}/share/",
        "share a simulation run",
    ),
    (
        "delete",
        f"/simulate/v3/test-executions/{ID}/share/",
        "revoke a simulation run share link",
    ),
    (
        "post",
        "/simulate/api/run-groups/",
        "start a run group",
    ),
    (
        "post",
        "/simulate/api/harness-benchmarks/imports/",
        "import a public benchmark",
    ),
    (
        "post",
        f"/simulate/api/harness-benchmarks/imports/{ID}/parity-check/",
        "run a benchmark parity check",
    ),
    (
        "post",
        f"/simulate/api/harness-benchmarks/imports/{ID}/parity-fix/",
        "apply a benchmark parity fix",
    ),
    (
        "post",
        f"/simulate/api/harness-benchmarks/imports/{ID}/lock/",
        "lock a benchmark release",
    ),
    (
        "post",
        f"{ENVIRONMENT}scenarios/archive/",
        "archive scenarios",
    ),
    (
        "post",
        f"{ENVIRONMENT}named-suites/",
        "create a named suite",
    ),
    (
        "patch",
        f"{ENVIRONMENT}named-suites/{ID}/",
        "update a named suite",
    ),
    (
        "delete",
        f"{ENVIRONMENT}named-suites/{ID}/",
        "delete a named suite",
    ),
    (
        "put",
        f"{ENVIRONMENT}scenarios/k/quality-review/",
        "review a scenario",
    ),
    (
        "post",
        f"{ENVIRONMENT}scenarios/quality-review/bulk/",
        "review scenarios",
    ),
    (
        "post",
        "/simulate/api/harness-releases/publishing/publish/",
        "publish an environment",
    ),
    (
        "post",
        "/simulate/api/harness-releases/publishing/install/",
        "install an environment",
    ),
    (
        "post",
        f"{ENVIRONMENT}suite-schedules/",
        "create a schedule",
    ),
    (
        "patch",
        f"{ENVIRONMENT}suite-schedules/{ID}/",
        "update a schedule",
    ),
    (
        "post",
        f"{ENVIRONMENT}suite-schedules/{ID}/pause/",
        "pause a schedule",
    ),
    (
        "post",
        f"{ENVIRONMENT}suite-schedules/{ID}/resume/",
        "resume a schedule",
    ),
    (
        "delete",
        f"{ENVIRONMENT}suite-schedules/{ID}/",
        "delete a schedule",
    ),
    (
        "put",
        f"/simulate/test-executions/{ID}/verdict-overrides/",
        "review grader verdicts",
    ),
    (
        "post",
        f"/simulate/test-executions/{ID}/grader-agreement/regrade/",
        "grade labelled calls again",
    ),
]

# A Member can't take these either, so the refusal names who can.
ADVICE = {"unlock versions": "Ask a workspace admin or owner."}
MEMBER_ROLE_ADVICE = "Ask a workspace admin for the Member role."

LABELS_WITHOUT_A_ROUTE_CASE = {
    "add evaluations",
    "add evaluations to a run",
    "ask about a report on calls",
    "change a build",
    "change an environment's default version",
    "change scenarios",
    "change the tool call evaluation",
    "check an environment setup",
    "claim a publisher namespace",
    "create a test run",
    "delete agents",
    "delete a report on calls",
    "delete an agent",
    "discard environment drafts",
    "dismiss a rebuild prompt",
    "extend a build",
    # Environment Hub routes sit behind feature flags; test_env_hub_* cover their refusals.
    "fork an environment",
    "moderate an environment",
    "preview a report on calls",
    "price a report on calls",
    "restore an agent version",
    "run a report on calls",
    "run evaluations",
    "save a report on calls",
    "save environment drafts",
    "submit an environment package",
    "upload agent code",
}


def _walk(patterns, prefix=""):
    for pattern in patterns:
        if isinstance(pattern, URLResolver):
            yield from _walk(pattern.url_patterns, prefix + str(pattern.pattern))
        elif isinstance(pattern, URLPattern):
            yield prefix + str(pattern.pattern), pattern.callback


def _simulation_write_handlers():
    for route, callback in _walk(get_resolver().url_patterns):
        view_cls = getattr(callback, "cls", None)
        if not route.startswith("simulate/") or view_cls is None:
            continue
        actions = getattr(callback, "actions", None)
        if isinstance(actions, dict):
            handlers = actions.items()
        else:
            handlers = [(m, m) for m in WRITE_METHODS if hasattr(view_cls, m)]
        for method, name in handlers:
            if method in WRITE_METHODS:
                yield route, method, view_cls, getattr(view_cls, name)


def _signs_in_without_a_workspace(view_cls):
    return view_cls.authentication_classes == [] or any(
        permission is AllowAny for permission in view_cls.permission_classes
    )


def _declared_responses(handler, method):
    schema = getattr(handler, "_swagger_auto_schema", None) or {}
    return schema.get(method, schema).get("responses", {})


@pytest.mark.django_db
@pytest.mark.parametrize("method,url,action", VIEWER_REFUSALS)
def test_a_viewer_is_told_which_action_needs_the_member_role(
    organization, workspace, method, url, action
):
    viewer = _viewer_client(organization, workspace)

    response = getattr(viewer, method)(url, {}, format="json")

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
    assert response.data["code"] == "viewer_read_only"
    assert response.data["action"] == action
    assert response.data["detail"] == (
        f"Viewers can't {action}. {ADVICE.get(action, MEMBER_ROLE_ADVICE)}"
    )


@pytest.mark.django_db
def test_an_unlabelled_write_still_gets_the_viewer_message(organization, workspace):
    viewer = _viewer_client(organization, workspace)

    response = viewer.post("/simulate/scenarios/create/", {}, format="json")

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
    assert response.data["code"] == "viewer_read_only"
    assert "action" not in response.data
    assert response.data["detail"] == (
        "Viewers can't make changes in this workspace. "
        "Ask a workspace admin for the Member role."
    )


def _role_client(organization, workspace, org, ws):
    from tfc.constants.levels import Level

    user = _make_workspace_user(
        organization,
        workspace,
        org_role=Level.to_org_string(org),
        org_level=org,
        ws_role=Level.to_ws_role(ws),
        ws_level=ws,
        prefix="read-only-role",
    )
    return _jwt_client(user, organization, workspace)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "org,ws,who",
    [
        (3, 2, "Operators"),
        (2, 2, "Operators"),
        # The workspace role is the one that stops the write.
        (1, 2, "Operators"),
        (2, 1, "Viewers"),
        (3, 1, "Viewers"),
    ],
)
def test_a_refusal_calls_an_operator_an_operator(organization, workspace, org, ws, who):
    client = _role_client(organization, workspace, org, ws)

    named = client.post(f"/simulate/run-tests/{ID}/execute/", {}, format="json")
    unlabelled = client.post("/simulate/scenarios/create/", {}, format="json")

    for response in (named, unlabelled):
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
        # What the web app and other clients read stays the same for both roles.
        assert response.data["code"] == "viewer_read_only"
    assert named.data["detail"] == f"{who} can't start a paid run. {MEMBER_ROLE_ADVICE}"
    assert unlabelled.data["detail"] == (
        f"{who} can't make changes in this workspace. "
        "Ask a workspace admin for the Member role."
    )


@pytest.mark.django_db
@pytest.mark.parametrize("ws,who", [(2, "Operators"), (1, "Viewers")])
def test_a_page_closed_to_read_only_roles_names_the_role(
    organization, workspace, ws, who
):
    client = _role_client(organization, workspace, 3, ws)

    response = client.get("/accounts/keys/")

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
    assert who + " can't see API keys. " in str(response.data)


@pytest.mark.django_db
def test_a_viewer_reads_the_lock_preview(
    organization, workspace, user, settings, monkeypatch
):
    settings.HARNESS_VERSIONING_ENABLED = True
    storage = _RealisticStorage()
    monkeypatch.setattr(storage_client, "_client", storage)
    environment = _environment(user, workspace, storage)
    _suite(environment, _scenarios(20))
    viewer = _viewer_client(organization, workspace)

    response = viewer.get(
        f"/simulate/api/harness-environments/{environment.id}/versions/lock-preview/"
    )

    # A read: a viewer sees what a lock would give, though only a member may lock.
    assert response.status_code == status.HTTP_200_OK, response.data
    assert response.data["can_lock"] is True
    assert (response.data["train"], response.data["test"]) == (14, 6)


def test_a_write_outside_simulation_keeps_its_original_refusal():
    from accounts.authentication import ViewerReadOnly, workspace_write_denied

    refusal = workspace_write_denied(SimpleNamespace(path="/model-hub/datasets/"))

    assert not isinstance(refusal, ViewerReadOnly)
    assert refusal.detail == "Write access denied to this workspace"
    assert refusal.detail.code == "permission_denied"


def test_every_labelled_simulation_write_declares_the_viewer_refusal():
    from tfc.utils.api_serializers import ViewerReadOnlyErrorSerializer

    undeclared = [
        f"{method.upper()} {route}"
        for route, method, _view_cls, handler in _simulation_write_handlers()
        if getattr(handler, "_viewer_denied_action", None)
        # A subclass also describes the route's own 403, as unlock's does.
        and not (
            isinstance(_declared_responses(handler, method).get(403), type)
            and issubclass(
                _declared_responses(handler, method)[403],
                ViewerReadOnlyErrorSerializer,
            )
        )
    ]

    assert undeclared == []


def test_no_simulation_write_skips_the_viewer_check():
    from simulate.views.env_hub import (
        EnvHubEnvironmentPullView,
        EnvHubSubmissionReviewView,
    )
    from simulate.views.harness_environment import HarnessEnvironmentViewSet

    # The selection report accepts read filters in a POST body. Both router
    # forms (with and without a format suffix) resolve to this same action.
    read_only_selection = (
        "post",
        HarnessEnvironmentViewSet,
        HarnessEnvironmentViewSet.select_capabilities,
    )
    # Hub pull only signs download URLs; hub review is gated on the hub
    # maintainer role, which no workspace role grants or takes away.
    hub_views = (EnvHubEnvironmentPullView, EnvHubSubmissionReviewView)
    skipped = [
        f"{method.upper()} {route}"
        for route, method, view_cls, handler in _simulation_write_handlers()
        if not _signs_in_without_a_workspace(view_cls)
        and view_cls not in hub_views
        and (
            getattr(view_cls, "workspace_write_exempt", False)
            or (
                getattr(handler, "_read_query_post", False)
                and (method, view_cls, handler) != read_only_selection
            )
        )
    ]

    assert skipped == []


def test_no_simulation_write_is_exempt_by_its_path():
    from accounts.authentication import WORKSPACE_WRITE_EXEMPT_PATHS

    exempt = [
        f"{method.upper()} {route}"
        for route, method, view_cls, _handler in _simulation_write_handlers()
        if not _signs_in_without_a_workspace(view_cls)
        and any(path in f"/{route}" for path in WORKSPACE_WRITE_EXEMPT_PATHS)
    ]

    assert exempt == []


def test_every_viewer_label_reads_as_a_sentence():
    labels = {
        getattr(handler, "_viewer_denied_action", None)
        for *_, handler in _simulation_write_handlers()
    } - {None}

    assert (
        labels
        == {action for *_, action in VIEWER_REFUSALS} | LABELS_WITHOUT_A_ROUTE_CASE
    )
    for label in labels:
        assert label == label.strip() and label[0].islower(), label
        assert not label.endswith("."), label


@pytest.mark.django_db
@pytest.mark.parametrize("url", ["/accounts/keys/", "/accounts/keys/"])
def test_a_viewer_cannot_see_api_keys(organization, workspace, url):
    viewer = _viewer_client(organization, workspace)

    response = viewer.get(url)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
    assert response.data["code"] == "viewer_read_only"
    assert response.data["detail"] == (
        "Viewers can't see API keys. Ask a workspace admin for the Member role."
    )


@pytest.fixture
def keyed_agent(organization, workspace):
    agent = AgentDefinition.objects.create(
        agent_name="Keyed agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+12345678901",
        inbound=True,
        provider="vapi",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    version = agent.create_version(
        description="v1",
        commit_message="v1",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    sync_provider_credentials(
        version,
        ProviderCredentialsInput(
            provider="vapi",
            api_key=RAW_KEY,
            assistant_id="asst_viewer_role_check",
            provider_was_provided=True,
        ),
    )
    return agent, version


@pytest.mark.django_db
def test_a_viewer_reads_an_agent_without_its_masked_key(
    organization, workspace, keyed_agent
):
    agent, version = keyed_agent
    viewer = _viewer_client(organization, workspace)

    agent_response = viewer.get(f"/simulate/agent-definitions/{agent.id}/")
    version_response = viewer.get(
        f"/simulate/agent-definitions/{agent.id}/versions/{version.id}/"
    )

    assert agent_response.status_code == status.HTTP_200_OK, agent_response.data
    assert agent_response.data["api_key"] == ""
    assert version_response.status_code == status.HTTP_200_OK
    assert version_response.data["api_key"] is None
    assert RAW_KEY[:4] not in str(agent_response.data)
    assert RAW_KEY[:4] not in str(version_response.data)


@pytest.mark.django_db
def test_a_member_reads_an_agent_with_its_masked_key(
    organization, workspace, keyed_agent
):
    agent, version = keyed_agent
    member = _member_client(organization, workspace)

    agent_response = member.get(f"/simulate/agent-definitions/{agent.id}/")
    version_response = member.get(
        f"/simulate/agent-definitions/{agent.id}/versions/{version.id}/"
    )

    assert agent_response.data["api_key"] == mask_key(RAW_KEY)
    assert version_response.data["api_key"] == mask_key(RAW_KEY)
    assert RAW_KEY not in str(agent_response.data)
    assert RAW_KEY not in str(version_response.data)


LIVEKIT_KEY = "lk-viewer-role-check-123456"
LIVEKIT_SECRET = "lk-secret-viewer-role-check"


@pytest.fixture
def livekit_agent(organization, workspace):
    agent = AgentDefinition.objects.create(
        agent_name="LiveKit agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+12345678901",
        inbound=True,
        provider="livekit",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    version = agent.create_version(
        description="v1",
        commit_message="v1",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    sync_provider_credentials(
        version,
        ProviderCredentialsInput(
            provider="livekit",
            livekit_api_key=LIVEKIT_KEY,
            livekit_api_secret=LIVEKIT_SECRET,
            livekit_url="wss://livekit.example.test",
            livekit_agent_name="viewer-role-check",
            provider_was_provided=True,
        ),
    )
    return agent, version


def _livekit_reads(client, agent, version):
    agent_response = client.get(f"/simulate/agent-definitions/{agent.id}/")
    version_response = client.get(
        f"/simulate/agent-definitions/{agent.id}/versions/{version.id}/"
    )
    assert agent_response.status_code == status.HTTP_200_OK, agent_response.data
    assert version_response.status_code == status.HTTP_200_OK, version_response.data
    return agent_response.data, version_response.data["configuration_snapshot"]


@pytest.mark.django_db
def test_a_viewer_reads_a_livekit_agent_without_its_keys(
    organization, workspace, livekit_agent
):
    agent, version = livekit_agent
    viewer = _viewer_client(organization, workspace)

    agent_data, snapshot = _livekit_reads(viewer, agent, version)

    assert agent_data["livekit_api_key"] == ""
    assert agent_data["api_key"] == ""
    assert snapshot.get("livekit_api_key", "") == ""
    assert snapshot.get("livekit_api_secret", "") == ""
    for raw in (LIVEKIT_KEY[:6], LIVEKIT_SECRET[:6]):
        assert raw not in str(agent_data)
        assert raw not in str(snapshot)


@pytest.mark.django_db
def test_a_member_reads_a_livekit_agent_with_its_masked_keys(
    organization, workspace, livekit_agent
):
    agent, version = livekit_agent
    member = _member_client(organization, workspace)

    agent_data, snapshot = _livekit_reads(member, agent, version)

    assert agent_data["livekit_api_key"] == mask_key(LIVEKIT_KEY)
    assert snapshot["livekit_api_key"] == mask_key(LIVEKIT_KEY)
    assert snapshot["livekit_api_secret"] == "********"
    for raw in (LIVEKIT_KEY, LIVEKIT_SECRET):
        assert raw not in str(agent_data)
        assert raw not in str(snapshot)


@pytest.fixture(params=["pinned", "latest"])
def keyed_run_test(request, organization, workspace, keyed_agent):
    agent, version = keyed_agent
    run_test = RunTest.objects.create(
        name="Keyed run",
        agent_definition=agent,
        agent_version=version if request.param == "pinned" else None,
        organization=organization,
        workspace=workspace,
    )
    return run_test, version


@pytest.mark.django_db
def test_a_viewer_reads_a_run_test_without_its_agent_key(
    organization, workspace, keyed_run_test
):
    run_test, version = keyed_run_test
    viewer = _viewer_client(organization, workspace)

    response = viewer.get(f"/simulate/run-tests/{run_test.id}/")

    assert response.status_code == status.HTTP_200_OK, response.data
    assert response.data["agent_version"]["id"] == version.id
    assert "api_key" not in response.data["agent_version"]
    assert RAW_KEY[:4] not in str(response.data)


@pytest.mark.django_db
def test_a_member_reads_a_run_test_with_its_masked_agent_key(
    organization, workspace, keyed_run_test
):
    run_test, version = keyed_run_test
    member = _member_client(organization, workspace)

    response = member.get(f"/simulate/run-tests/{run_test.id}/")

    assert response.status_code == status.HTTP_200_OK, response.data
    assert response.data["agent_version"]["id"] == version.id
    assert response.data["agent_version"]["api_key"] == mask_key(RAW_KEY)
    assert RAW_KEY not in str(response.data)
