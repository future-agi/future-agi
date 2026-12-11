"""The code of a version: tree, file and changes over its stored archive; a commit
no build stored is fetched once, paths outside the archive are refused, big and
binary files answer their kind and no content."""

import io
import tarfile
from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.models.workspace import Workspace
from simulate.models import AgentDefinition, HarnessAgentVersionRuntime
from simulate.services.agent_code import MAX_FILE_BYTES
from simulate.services.code_archives import store_commit_archive
from simulate.services.harness_agent_versions import create_agent_version
from simulate.services.harness_github import GitHubResponse
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tests.test_code_archives import storage as storage  # noqa: F401
from simulate.tests.test_harness_connected_versions import _source

pytestmark = pytest.mark.django_db

Trigger = HarnessAgentVersionRuntime.Trigger


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True


@pytest.fixture
def agent(organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="support",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )


def _archive(files):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for path, data in files.items():
            body = data if isinstance(data, bytes) else data.encode("utf-8")
            info = tarfile.TarInfo(f"source/{path}")
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    return buffer.getvalue()


FIRST = {
    "README.md": "# Agent\n",
    "agents/support/agent.py": "def run():\n    return 'hi'\n",
    "agents/support/prompts/system.md": "Be kind.\n",
    "agents/billing/agent.py": "print('billing')\n",
    "agents/support/model.bin": b"\x00\x01\x02binary",
    "agents/support/big.txt": "x" * (MAX_FILE_BYTES + 1),
}
SECOND = {
    **FIRST,
    "agents/support/agent.py": "def run():\n    return 'hello'\n",
    "agents/support/tools.py": "TOOLS = []\n",
}
del SECOND["agents/support/prompts/system.md"]


def _stored(agent, commit, files):
    store_commit_archive(
        organization_id=agent.organization_id,
        workspace_id=agent.workspace_id,
        repository="acme/agent",
        commit_sha=commit * 40,
        body=_archive(files),
    )


def _version(agent, *, commit, parent=None, subfolder="agents/support"):
    return create_agent_version(
        agent,
        parent=parent,
        env=None,
        source={**_source(commit), "subfolder": subfolder},
        prompt="You help.",
        agent_payload={"connector": "auto", "config": {}},
        trigger=Trigger.CONNECT if parent is None else Trigger.SYNC,
    )


_ACQUIRE = "simulate.services.hosted_harness_gateway.acquire_source_archive"


def _url(agent, version, leaf):
    return f"/simulate/agent-definitions/{agent.id}/versions/{version.id}/code/{leaf}/"


def test_tree_lists_the_folder_the_agent_lives_in(
    auth_client,
    organization,
    storage,
    agent,  # noqa: F811
):
    _stored(agent, "a", FIRST)
    version = _version(agent, commit="a")

    response = auth_client.get(_url(agent, version, "tree"))

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert body["subfolder"] == "agents/support"
    assert body["truncated"] is False
    assert {one["path"]: one["kind"] for one in body["files"]} == {
        "agents/support/agent.py": "text",
        "agents/support/big.txt": "too_large",
        "agents/support/model.bin": "binary",
        "agents/support/prompts/system.md": "text",
    }
    assert all(one["size"] > 0 for one in body["files"])


def test_tree_covers_the_whole_repository_without_a_subfolder(
    auth_client,
    organization,
    storage,
    agent,  # noqa: F811
):
    _stored(agent, "a", FIRST)
    version = _version(agent, commit="a", subfolder="")

    body = auth_client.get(_url(agent, version, "tree")).json()

    assert body["subfolder"] == ""
    assert [one["path"] for one in body["files"]][:2] == [
        "README.md",
        "agents/billing/agent.py",
    ]


def test_file_answers_text_with_its_language_and_kinds_without_content(
    auth_client,
    organization,
    storage,
    agent,  # noqa: F811
):
    _stored(agent, "a", FIRST)
    version = _version(agent, commit="a")

    text = auth_client.get(
        _url(agent, version, "file"), {"path": "agents/support/agent.py"}
    ).json()
    assert text == {
        "path": "agents/support/agent.py",
        "size": len(FIRST["agents/support/agent.py"]),
        "kind": "text",
        "language": "python",
        "content": FIRST["agents/support/agent.py"],
    }

    binary = auth_client.get(
        _url(agent, version, "file"), {"path": "agents/support/model.bin"}
    ).json()
    assert binary["kind"] == "binary"
    assert "content" not in binary

    big = auth_client.get(
        _url(agent, version, "file"), {"path": "agents/support/big.txt"}
    ).json()
    assert big["kind"] == "too_large"
    assert "content" not in big


@pytest.mark.parametrize(
    "path",
    ["../etc/passwd", "/agents/support/agent.py", "agents/../README.md", "", "a\\b"],
)
def test_a_path_outside_the_archive_is_refused(
    auth_client,
    organization,
    storage,
    agent,
    path,  # noqa: F811
):
    _stored(agent, "a", FIRST)
    version = _version(agent, commit="a")

    response = auth_client.get(_url(agent, version, "file"), {"path": path})

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["code"] == "path_outside_archive"


def test_a_missing_file_and_a_version_without_code_answer_404(
    auth_client,
    organization,
    storage,
    agent,  # noqa: F811
):
    _stored(agent, "a", FIRST)
    version = _version(agent, commit="a")
    assert (
        auth_client.get(_url(agent, version, "file"), {"path": "nope.py"}).status_code
        == status.HTTP_404_NOT_FOUND
    )

    bare = agent.create_version(description="p", commit_message="v0")
    response = auth_client.get(_url(agent, bare, "tree"))

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["code"] == "no_code"


def test_a_stored_archive_that_cannot_be_read_is_unavailable(
    auth_client,
    organization,
    storage,
    agent,  # noqa: F811
):
    _stored(agent, "a", FIRST)
    version = _version(agent, commit="a")
    storage.objects.clear()
    down = HostedHarnessError(
        "github_clone_failed", "timed out", status_code=502, retryable=True
    )

    with patch(_ACQUIRE, side_effect=down):
        response = auth_client.get(_url(agent, version, "tree"))

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["code"] == "archive_unavailable"


def test_a_commit_no_build_stored_is_fetched_once_and_kept(
    auth_client,
    organization,
    storage,
    agent,  # noqa: F811
):
    version = _version(agent, commit="a")

    def fetch(organization_id, workspace_id, source, *, label):
        body = _archive(FIRST)
        store_commit_archive(
            organization_id=organization_id,
            workspace_id=workspace_id,
            repository=source["repository"],
            commit_sha=source["commit_sha"],
            body=body,
        )
        return body, source["commit_sha"]

    with patch(_ACQUIRE, side_effect=fetch) as acquire:
        first = auth_client.get(_url(agent, version, "tree"))
        again = auth_client.get(
            _url(agent, version, "file"), {"path": "agents/support/agent.py"}
        )

    assert first.status_code == status.HTTP_200_OK, first.content
    assert again.status_code == status.HTTP_200_OK, again.content
    assert acquire.call_count == 1
    _, workspace_id, source = acquire.call_args.args
    assert workspace_id == agent.workspace_id
    assert source["kind"] == "github"
    assert source["commit_sha"] == "a" * 40


def test_a_commit_gone_from_github_is_not_kept_and_not_retried(
    auth_client,
    organization,
    storage,
    agent,  # noqa: F811
):
    version = _version(agent, commit="a")
    gone = HostedHarnessError("github_ref_not_found", "not a commit", status_code=422)

    with patch(_ACQUIRE, side_effect=gone):
        response = auth_client.get(_url(agent, version, "tree"))

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["code"] == "code_not_kept"


def test_a_private_repository_without_its_connection_says_so(
    auth_client,
    organization,
    storage,
    agent,  # noqa: F811
):
    version = _version(agent, commit="a")
    disconnected = HostedHarnessError(
        "github_installation_not_connected", "Connect GitHub", status_code=422
    )

    with patch(_ACQUIRE, side_effect=disconnected):
        response = auth_client.get(_url(agent, version, "tree"))

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert response.json()["code"] == "github_installation_not_connected"


def test_compare_fetches_the_older_commit_no_build_stored(
    auth_client,
    organization,
    storage,
    agent,  # noqa: F811
):
    _stored(agent, "b", SECOND)
    first = _version(agent, commit="a")
    second = _version(agent, commit="b", parent=first)

    with patch(_ACQUIRE, return_value=(_archive(FIRST), "a" * 40)) as acquire:
        response = auth_client.get(
            _url(agent, second, "compare"), {"against": str(first.id)}
        )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert acquire.call_count == 1
    assert acquire.call_args.args[2]["commit_sha"] == "a" * 40


def test_changes_compare_with_the_previous_version_within_the_folder(
    auth_client,
    organization,
    storage,
    agent,  # noqa: F811
):
    _stored(agent, "a", FIRST)
    _stored(agent, "b", SECOND)
    first = _version(agent, commit="a")
    second = _version(agent, commit="b", parent=first)

    body = auth_client.get(_url(agent, second, "changes")).json()

    assert body["against"] == str(first.id)
    assert body["files"] == [
        {"path": "agents/support/agent.py", "status": "modified"},
        {"path": "agents/support/prompts/system.md", "status": "removed"},
        {"path": "agents/support/tools.py", "status": "added"},
    ]
    explicit = auth_client.get(
        _url(agent, first, "changes"), {"against": str(second.id)}
    ).json()
    assert {one["path"]: one["status"] for one in explicit["files"]}[
        "agents/support/tools.py"
    ] == "removed"
    assert auth_client.get(_url(agent, first, "changes")).json() == {
        "against": None,
        "files": [],
        "unavailable": "no_previous_version",
    }


def test_another_organization_cannot_read_the_code(
    organization,
    storage,
    agent,
    user,  # noqa: F811
):
    from rest_framework.test import APIClient

    from accounts.models import Organization
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from tfc.constants.roles import OrganizationRoles

    _stored(agent, "a", FIRST)
    version = _version(agent, commit="a")
    other_org = Organization.objects.create(name="Other Org")
    other = User.objects.create_user(
        email="other-org@futureagi.com",
        password="testpassword123",
        name="Other",
        organization=other_org,
        organization_role=OrganizationRoles.OWNER,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=other, organization=other_org, defaults={"role": OrganizationRoles.OWNER}
    )
    theirs = APIClient()
    theirs.force_authenticate(user=other)

    assert (
        theirs.get(_url(agent, version, "tree")).status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert (
        theirs.get(
            _url(agent, version, "file"), {"path": "agents/support/agent.py"}
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert (
        theirs.get(_url(agent, version, "changes")).status_code
        == status.HTTP_404_NOT_FOUND
    )


@pytest.mark.usefixtures("storage")
def test_another_workspace_connecting_the_same_commit_reads_none_of_its_code(
    auth_client, organization, workspace, user, settings, agent
):
    settings.HARNESS_AGENT_READING_ENABLED = True
    _stored(agent, "a", FIRST)
    _version(agent, commit="a")
    other = Workspace.objects.create(
        name="Other", organization=organization, is_active=True, created_by=user
    )
    auth_client.set_workspace(other)

    public = GitHubResponse("ok", {"id": 7, "private": False})
    with patch(
        "simulate.services.harness_agent_changes.github_repository",
        return_value=public,
    ):
        connected = auth_client.post(
            "/simulate/agents/connect/",
            {
                "kind": "github",
                "repository": "acme/agent",
                "ref": "main",
                "commit_sha": "a" * 40,
                "name": "Mirror",
            },
            format="json",
        )
    assert connected.status_code == status.HTTP_201_CREATED, connected.content
    body = connected.json()
    theirs = _archive({**FIRST, "agents/support/agent.py": "print('theirs')\n"})
    with patch(_ACQUIRE, return_value=(theirs, "a" * 40)) as acquire:
        response = auth_client.get(
            f"/simulate/agent-definitions/{body['agent_id']}/versions/"
            f"{body['version_id']}/code/file/",
            {"path": "agents/support/agent.py"},
        )

    assert acquire.call_args.args[1] == other.id
    assert response.status_code == status.HTTP_200_OK, response.content
    assert b"return 'hi'" not in response.content


def test_a_file_with_a_bad_byte_past_its_start_reads_as_binary(
    auth_client,
    organization,
    storage,
    agent,  # noqa: F811
):
    late = b"a" * (70 * 1024) + b"\xff\xfe"
    _stored(agent, "a", {**FIRST, "agents/support/late.txt": late})
    version = _version(agent, commit="a")

    response = auth_client.get(
        _url(agent, version, "file"), {"path": "agents/support/late.txt"}
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["kind"] == "binary"
    assert "content" not in response.json()


@pytest.mark.parametrize(
    "limit",
    ["MAX_ARCHIVE_FILES", "MAX_ARCHIVE_ENTRIES", "MAX_ARCHIVE_INFLATED_BYTES"],
)
def test_an_archive_past_a_limit_is_refused_not_walked(
    auth_client,
    organization,
    storage,
    agent,  # noqa: F811
    monkeypatch,
    limit,
):
    from simulate.services.harness_versioning import archives

    monkeypatch.setattr(archives, limit, 2)
    _stored(agent, "a", FIRST)
    version = _version(agent, commit="a")

    response = auth_client.get(_url(agent, version, "tree"))

    assert response.status_code == 422, response.content
    assert response.json()["code"] == "code_too_large"
