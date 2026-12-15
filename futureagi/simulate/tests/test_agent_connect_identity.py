"""Which agent a connect stands for: each entry file picked from one folder or
upload is its own agent, an upload carries no GitHub fields, and a private
repository is known by the id GitHub gives it."""

import uuid
from contextlib import contextmanager, nullcontext
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models.workspace import Workspace
from integrations.services.github_app import GitHubAppError
from integrations.services.source_hosts import Repository, RepositoryPage
from simulate.models import AgentDefinition, AgentScan, HarnessAgentVersionRuntime
from simulate.services import agent_connect
from simulate.services.agent_connect import (
    connect_agent,
    connect_checked_source,
    default_branch_key,
    existing_connected_agent,
    existing_connected_agents,
    start_scan,
)
from simulate.services.harness_github import GitHubResponse
from simulate.services.hosted_harness import HostedHarnessError

pytestmark = pytest.mark.django_db

SCAN = "/simulate/agents/scan/"
CONNECT = "/simulate/agents/connect/"
COMMIT = "a" * 40
ARCHIVE_ID = str(uuid.uuid4())
ARCHIVE_EXISTS = "simulate.services.harness_versioning.archives.archive_exists"
LOOKUP = "simulate.services.harness_agent_changes.github_repository"
CONNECTED = "integrations.services.github_app.installation_connected"
LISTED = "integrations.services.github_app.list_repositories"
ARCHIVE = {"kind": "archive", "archive_artifact_id": ARCHIVE_ID}
PUBLIC = {
    "kind": "github",
    "repository": "acme/agent",
    "ref": "main",
    "commit_sha": COMMIT,
}
PRIVATE = {
    **PUBLIC,
    "visibility": "private",
    "installation_id": "4242",
    "repository_id": 999,
}


@pytest.fixture(autouse=True)
def reading_on(settings):
    settings.HARNESS_AGENT_READING_ENABLED = True
    settings.HARNESS_SOURCE_SUBFOLDER_ENABLED = False


@pytest.fixture
def sources_found():
    public = GitHubResponse("ok", {"id": 7, "private": False})
    with (
        patch(ARCHIVE_EXISTS, return_value=True),
        # Asks storage.
        patch(
            "simulate.services.agent_connect.uploaded_fingerprint", return_value=None
        ),
        patch(LOOKUP, return_value=public),
    ):
        yield


def _page(*names):
    return RepositoryPage(
        repositories=[
            Repository(id=77, full_name=name, default_branch="main", private=True)
            for name in names
        ],
        next_page=None,
    )


class TestEntryIdentity:
    @pytest.mark.usefixtures("sources_found")
    @pytest.mark.parametrize("source", [ARCHIVE, PUBLIC], ids=["archive", "github"])
    def test_each_entry_in_one_source_is_its_own_agent(self, auth_client, source):
        def connect(entry):
            return auth_client.post(
                CONNECT, {**source, "entry": entry, "name": "Harbor"}, format="json"
            )

        first = connect("support/agent.py")
        second = connect("billing/agent.py")
        again = connect("support/agent.py")

        assert first.status_code == 201, first.content
        assert second.status_code == 201, second.content
        assert first.json()["agent_id"] != second.json()["agent_id"]
        assert again.status_code == 200, again.content
        assert again.json()["exists"] is True
        assert again.json()["agent_id"] == first.json()["agent_id"]

    @pytest.mark.usefixtures("sources_found")
    def test_a_source_without_an_entry_is_not_the_agent_of_one_entry(
        self, organization, workspace, user
    ):
        picked = connect_agent(
            organization=organization,
            workspace=workspace,
            user=user,
            source={**ARCHIVE, "entry": "support/agent.py"},
            name="Harbor",
        )
        whole = connect_agent(
            organization=organization,
            workspace=workspace,
            user=user,
            source=dict(ARCHIVE),
            name="Harbor",
        )

        assert whole.created is True
        assert whole.definition.id != picked.definition.id

    @pytest.mark.parametrize("entry", ["/etc/passwd", "../agent.py", "a/../b.py"])
    def test_an_entry_outside_the_source_is_refused(self, auth_client, entry):
        agents = AgentDefinition.objects.count()

        response = auth_client.post(
            CONNECT, {**ARCHIVE, "entry": entry, "name": "Harbor"}, format="json"
        )

        assert response.status_code == 400
        assert AgentDefinition.objects.count() == agents


class TestUploadFields:
    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("repository", "acme/agent"),
            ("ref", "main"),
            ("visibility", "private"),
            ("installation_id", "4242"),
            ("repository_id", 7),
        ],
    )
    @pytest.mark.parametrize("url", [SCAN, CONNECT], ids=["scan", "connect"])
    def test_an_upload_carries_no_github_field(self, auth_client, url, field, value):
        agents = AgentDefinition.objects.count()
        body = {**ARCHIVE, field: value, "name": "Harbor"}
        if url == SCAN:
            body.pop("name")

        with (
            patch(ARCHIVE_EXISTS, return_value=True),
            patch("simulate.tasks.agent_scans.schedule_agent_scan"),
        ):
            response = auth_client.post(url, body, format="json")

        assert response.status_code == 400, response.content
        assert field in response.content.decode()
        assert not AgentScan.objects.exists()
        assert AgentDefinition.objects.count() == agents


class TestPrivateRepositoryId:
    def test_a_scan_keeps_githubs_repository_id_not_the_clients(
        self, organization, workspace, user
    ):
        with (
            patch(CONNECTED, return_value=True),
            patch(LISTED, return_value=_page("acme/agent-two", "Acme/Agent")) as listed,
            patch("simulate.tasks.agent_scans.schedule_agent_scan"),
        ):
            start_scan(
                organization=organization,
                workspace=workspace,
                user=user,
                source=dict(PRIVATE),
            )

        assert listed.call_args.args[0] == "4242"
        [scan] = AgentScan.objects.all()
        assert scan.source["repository_id"] == 77

    def test_a_connect_keeps_githubs_repository_id_not_the_clients(
        self, organization, workspace, user
    ):
        with (
            patch(CONNECTED, return_value=True),
            patch(LISTED, return_value=_page("acme/agent")),
        ):
            connected = connect_agent(
                organization=organization,
                workspace=workspace,
                user=user,
                source=dict(PRIVATE),
                name="Harbor",
            )

        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=connected.version.id
        )
        assert runtime.agent_payload["source_access"]["repository_id"] == 77

    def test_a_repository_the_installation_cannot_read_is_refused(
        self, organization, workspace, user
    ):
        with (
            patch(CONNECTED, return_value=True),
            patch(LISTED, return_value=_page("acme/other")),
        ):
            with pytest.raises(HostedHarnessError) as refused:
                start_scan(
                    organization=organization,
                    workspace=workspace,
                    user=user,
                    source=dict(PRIVATE),
                )

        assert refused.value.code == "github_repository_not_found"
        assert refused.value.status_code == 422
        assert not AgentScan.objects.exists()


class TestBranchIdentity:
    @pytest.mark.usefixtures("sources_found")
    def test_each_branch_of_one_repository_is_its_own_agent(self, auth_client):
        def connect(ref):
            return auth_client.post(
                CONNECT, {**PUBLIC, "ref": ref, "name": "Harbor"}, format="json"
            )

        main = connect("main")
        dev = connect("dev")
        again = connect("main")

        assert (main.status_code, dev.status_code) == (201, 201)
        assert main.json()["agent_id"] != dev.json()["agent_id"]
        assert again.json()["exists"] is True
        assert again.json()["agent_id"] == main.json()["agent_id"]


class TestScannedRequiredNames:
    @pytest.mark.usefixtures("sources_found")
    def test_a_connect_seeds_the_first_version_with_the_scanned_names(
        self, auth_client
    ):
        response = auth_client.post(
            CONNECT,
            {
                **PUBLIC,
                "name": "Harbor",
                "required_env_names": ["B_KEY", "SIMULATOR_TOKEN", "A_KEY", "B_KEY"],
            },
            format="json",
        )

        assert response.status_code == 201, response.content
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=response.json()["version_id"]
        )
        assert runtime.required_variable_names == ["A_KEY", "B_KEY"]
        assert runtime.agent_payload["required_names_from_parent"] is False

    @pytest.mark.usefixtures("sources_found")
    def test_a_connect_keeps_the_scanned_choices_beside_the_names(self, auth_client):
        response = auth_client.post(
            CONNECT,
            {
                **PUBLIC,
                "name": "Harbor",
                "required_env_names": ["A_KEY"],
                "required_env_choices": [
                    ["OPENAI_API_KEY", "AGENTCC_API_KEY"],
                    ["A_KEY", "B_KEY"],
                    ["SIMULATOR_TOKEN", "C_KEY"],
                ],
            },
            format="json",
        )

        assert response.status_code == 201, response.content
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=response.json()["version_id"]
        )
        assert runtime.required_variable_names == ["A_KEY"]
        assert runtime.required_variable_choices == [
            ["AGENTCC_API_KEY", "OPENAI_API_KEY"]
        ]

    @pytest.mark.usefixtures("sources_found")
    def test_a_connect_without_scanned_names_leaves_them_unknown(self, auth_client):
        response = auth_client.post(
            CONNECT, {**PUBLIC, "name": "Harbor"}, format="json"
        )

        assert response.status_code == 201, response.content
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=response.json()["version_id"]
        )
        assert runtime.required_variable_names is None


class TestScanMarksConnectedAgents:
    @pytest.mark.usefixtures("sources_found")
    def test_a_found_agent_names_the_agent_connected_from_it(
        self, auth_client, organization, workspace, user
    ):
        connected = connect_agent(
            organization=organization,
            workspace=workspace,
            user=user,
            source={**PUBLIC, "entry": "support/agent.py"},
            name="Harbor",
        )
        scan = AgentScan.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            source=dict(PUBLIC),
            status=AgentScan.Status.FOUND,
            report={
                "agents": [
                    {"name": "support", "subfolder": "", "entry": "support/agent.py"},
                    {"name": "billing", "subfolder": "", "entry": "billing/agent.py"},
                ]
            },
        )

        response = auth_client.get(f"{SCAN}{scan.id}/")

        assert response.status_code == 200, response.content
        marked = {
            agent["entry"]: agent["connected_agent_id"]
            for agent in response.json()["agents"]
        }
        assert marked == {
            "support/agent.py": str(connected.definition.id),
            "billing/agent.py": None,
        }


FINGERPRINT = "simulate.services.agent_connect.uploaded_fingerprint"


def _github_answers(default_branch="main", lookup_status="ok"):
    def answer(repository, *, credential, purpose):
        if purpose == "connect" and lookup_status != "ok":
            return GitHubResponse(lookup_status)
        body = {"id": 7, "private": False}
        if purpose == "connect":
            body["default_branch"] = default_branch
        return GitHubResponse("ok", body)

    return answer


@pytest.fixture
def github():
    with (
        patch(FINGERPRINT, return_value=None),
        patch(LOOKUP, side_effect=_github_answers()) as looked_up,
    ):
        yield looked_up


def _lookups(looked_up):
    return [
        one for one in looked_up.call_args_list if one.kwargs["purpose"] == "connect"
    ]


def _connect(organization, workspace, user, **fields):
    source = {**PUBLIC, **fields}
    return connect_agent(
        organization=organization,
        workspace=workspace,
        user=user,
        source={name: value for name, value in source.items() if value is not None},
        name="Harbor",
    )


def _marked(auth_client, organization, workspace):
    scan = AgentScan.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        source={name: value for name, value in PUBLIC.items() if name != "ref"},
        status=AgentScan.Status.FOUND,
        report={
            "agents": [
                {"name": "support", "subfolder": "", "entry": "support/agent.py"},
                {"name": "billing", "subfolder": "", "entry": "billing/agent.py"},
            ]
        },
    )
    response = auth_client.get(f"{SCAN}{scan.id}/")
    assert response.status_code == 200, response.content
    return {
        agent["entry"]: agent["connected_agent_id"]
        for agent in response.json()["agents"]
    }


class TestOneAgentPerBranch:
    @pytest.mark.usefixtures("github")
    @pytest.mark.parametrize(
        ("first", "second"), [(None, "main"), ("main", None)], ids=["blank", "main"]
    )
    def test_a_blank_branch_is_the_default_branch(
        self, organization, workspace, user, first, second
    ):
        made = _connect(organization, workspace, user, ref=first)
        again = _connect(organization, workspace, user, ref=second)

        assert made.created is True
        assert again.created is False
        assert again.definition.id == made.definition.id

    def test_a_default_branch_other_than_main_is_read_from_github(
        self, organization, workspace, user, github
    ):
        github.side_effect = _github_answers(default_branch="master")

        made = _connect(organization, workspace, user, ref=None)
        master = _connect(organization, workspace, user, ref="master")
        main = _connect(organization, workspace, user, ref="main")

        assert master.created is False
        assert master.definition.id == made.definition.id
        assert main.created is True
        assert main.definition.id != made.definition.id

    @pytest.mark.usefixtures("github")
    def test_a_named_branch_that_is_not_the_default_is_its_own_agent(
        self, organization, workspace, user
    ):
        made = _connect(organization, workspace, user, ref=None)
        dev = _connect(organization, workspace, user, ref="dev")

        assert dev.created is True
        assert dev.definition.id != made.definition.id

    @pytest.mark.parametrize("status", ["error", "rate_limited", "not_found"])
    def test_when_github_cannot_say_branches_match_only_as_written(
        self, organization, workspace, user, github, status
    ):
        github.side_effect = _github_answers(lookup_status=status)

        made = _connect(organization, workspace, user, ref=None)
        main = _connect(organization, workspace, user, ref="main")
        again = _connect(organization, workspace, user, ref=None)

        assert main.created is True
        assert main.definition.id != made.definition.id
        assert again.created is False
        assert again.definition.id == made.definition.id

    def test_a_private_blank_branch_is_the_default_branch(
        self, organization, workspace, user
    ):
        with (
            patch(CONNECTED, return_value=True),
            patch(LISTED, return_value=_page("acme/agent")),
            patch(FINGERPRINT, return_value=None),
        ):
            made = _connect(organization, workspace, user, **{**PRIVATE, "ref": None})
            again = _connect(organization, workspace, user, **PRIVATE)

        assert made.created is True
        assert again.created is False
        assert again.definition.id == made.definition.id

    def test_a_private_repository_github_cannot_list_matches_as_written(
        self, organization, workspace, user
    ):
        with (
            patch(CONNECTED, return_value=True),
            patch(LISTED, return_value=_page("acme/agent")),
            patch(FINGERPRINT, return_value=None),
        ):
            made = _connect(organization, workspace, user, **PRIVATE)
        with patch(LISTED, side_effect=GitHubAppError("github_down", "down")):
            blank = existing_connected_agent(
                organization.id, workspace.id, {**PRIVATE, "ref": ""}
            )
            main = existing_connected_agent(organization.id, workspace.id, PRIVATE)

        assert blank is None
        assert main[0].id == made.definition.id

    def test_an_installation_the_workspace_has_not_connected_asks_github_nothing(
        self, organization, workspace, user
    ):
        with (
            patch(CONNECTED, return_value=True),
            patch(LISTED, return_value=_page("acme/agent")),
            patch(FINGERPRINT, return_value=None),
        ):
            _connect(organization, workspace, user, **PRIVATE)
        foreign = {**PRIVATE, "installation_id": "999999", "ref": ""}

        with patch(LISTED, return_value=_page("acme/agent")) as listed:
            found = existing_connected_agent(organization.id, workspace.id, foreign)

        assert found is None
        listed.assert_not_called()
        assert cache.get(default_branch_key(workspace.id, "acme/agent")) is None

    @pytest.mark.usefixtures("github")
    def test_a_private_source_without_its_installation_asks_github_nothing(
        self, organization, workspace, user
    ):
        _connect(organization, workspace, user, ref="main")
        source = {"kind": "github", "repository": "acme/agent", "visibility": "private"}

        with patch(LISTED) as listed:
            found = existing_connected_agent(organization.id, workspace.id, source)

        assert found is None
        listed.assert_not_called()

    @pytest.mark.django_db(transaction=True)
    def test_connect_checked_source_never_calls_github_while_holding_lock(
        self, organization, workspace, user, github
    ):
        blank = {name: value for name, value in PUBLIC.items() if name != "ref"}
        existing = connect_checked_source(
            organization=organization,
            workspace=workspace,
            user=user,
            source=blank,
            name="Harbor",
            queue_check=False,
        )
        cache.delete(default_branch_key(workspace.id, "acme/agent"))
        github.reset_mock()

        atomic_depth = 0
        lock_depth = None
        seen = []
        real_lock = agent_connect.advisory_xact_lock
        real_atomic = agent_connect.transaction.atomic

        @contextmanager
        def tracked_atomic(*args, **kwargs):
            nonlocal atomic_depth, lock_depth
            atomic_depth += 1
            try:
                with real_atomic(*args, **kwargs):
                    yield
            finally:
                if lock_depth is not None and atomic_depth <= lock_depth:
                    lock_depth = None
                atomic_depth -= 1

        def tracked_lock(name):
            nonlocal lock_depth
            real_lock(name)
            if lock_depth is None:
                lock_depth = atomic_depth

        answer = _github_answers(default_branch="main")

        def record(repository, *, credential, purpose):
            if purpose == "connect":
                seen.append((lock_depth is not None, connection.in_atomic_block))
            return answer(repository, credential=credential, purpose=purpose)

        github.side_effect = record
        with (
            patch.object(agent_connect, "advisory_xact_lock", side_effect=tracked_lock),
            patch.object(
                agent_connect.transaction, "atomic", side_effect=tracked_atomic
            ),
        ):
            again = connect_checked_source(
                organization=organization,
                workspace=workspace,
                user=user,
                source=dict(PUBLIC),
                name="Harbor",
                queue_check=False,
            )

        assert again.created is False
        assert again.definition.id == existing.definition.id
        assert seen == [(False, False)]

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "in_transaction", [False, True], ids=["outside-transaction", "in-transaction"]
    )
    def test_connect_checked_source_releases_lock_before_github_lookup_on_race(
        self, organization, workspace, user, github, in_transaction
    ):
        cache.delete(default_branch_key(workspace.id, "acme/agent"))
        github.reset_mock()

        atomic_depth = 0
        lock_depth = None
        seen = []
        raced = False
        competing = None
        real_lock = agent_connect.advisory_xact_lock
        real_atomic = agent_connect.transaction.atomic
        real_warm = agent_connect._warm_default_branch

        @contextmanager
        def tracked_atomic(*args, **kwargs):
            nonlocal atomic_depth, lock_depth
            atomic_depth += 1
            try:
                with real_atomic(*args, **kwargs):
                    yield
            finally:
                if lock_depth is not None and atomic_depth <= lock_depth:
                    lock_depth = None
                atomic_depth -= 1

        def tracked_lock(name):
            nonlocal lock_depth
            real_lock(name)
            if lock_depth is None:
                lock_depth = atomic_depth

        def warm_with_race(org_id, ws_id, src):
            nonlocal raced, competing
            result = real_warm(org_id, ws_id, src)
            if not raced:
                raced = True
                blank = {name: value for name, value in PUBLIC.items() if name != "ref"}
                competing = connect_checked_source(
                    organization=organization,
                    workspace=workspace,
                    user=user,
                    source=blank,
                    name="Harbor",
                    queue_check=False,
                )
            return result

        answer = _github_answers(default_branch="main")

        def record(repository, *, credential, purpose):
            if purpose == "connect":
                seen.append((lock_depth is not None, connection.in_atomic_block))
            return answer(repository, credential=credential, purpose=purpose)

        outer = real_atomic() if in_transaction else nullcontext()
        github.side_effect = record
        with (
            patch.object(
                agent_connect, "_warm_default_branch", side_effect=warm_with_race
            ),
            patch.object(agent_connect, "advisory_xact_lock", side_effect=tracked_lock),
            patch.object(
                agent_connect.transaction, "atomic", side_effect=tracked_atomic
            ),
            outer,
        ):
            again = connect_checked_source(
                organization=organization,
                workspace=workspace,
                user=user,
                source=dict(PUBLIC),
                name="Harbor",
                queue_check=False,
            )

        assert competing is not None
        assert again.created is False
        assert again.definition.id == competing.definition.id
        assert seen == [(in_transaction, in_transaction)]
        assert (
            AgentDefinition.no_workspace_objects.filter(
                organization=organization
            ).count()
            == 1
        )


class TestOneAgentPerEntry:
    @pytest.mark.usefixtures("github")
    @pytest.mark.parametrize(
        ("first", "second"),
        [(None, "support/agent.py"), ("support/agent.py", None)],
        ids=["no-entry-first", "entry-first"],
    )
    def test_a_source_naming_no_entry_is_the_one_agent_there(
        self, organization, workspace, user, first, second
    ):
        made = _connect(organization, workspace, user, entry=first)
        again = _connect(organization, workspace, user, entry=second)

        assert made.created is True
        assert again.created is False
        assert again.definition.id == made.definition.id

    @pytest.mark.usefixtures("github")
    def test_two_named_entries_stay_two_agents(self, organization, workspace, user):
        support = _connect(organization, workspace, user, entry="support/agent.py")
        billing = _connect(organization, workspace, user, entry="billing/agent.py")
        whole = _connect(organization, workspace, user, entry=None)

        assert billing.created is True
        assert billing.definition.id != support.definition.id
        assert whole.created is True
        assert whole.definition.id not in {support.definition.id, billing.definition.id}

    @pytest.mark.usefixtures("github")
    def test_an_agent_with_no_entry_stands_for_one_named_entry_only(
        self, organization, workspace, user
    ):
        whole = _connect(organization, workspace, user, entry=None)
        looked = existing_connected_agent(
            organization.id, workspace.id, {**PUBLIC, "entry": "billing/agent.py"}
        )
        support = _connect(organization, workspace, user, entry="support/agent.py")
        billing = _connect(organization, workspace, user, entry="billing/agent.py")
        again = _connect(organization, workspace, user, entry="support/agent.py")

        assert looked[0].id == whole.definition.id
        assert support.created is False
        assert support.definition.id == whole.definition.id
        assert billing.created is True
        assert billing.definition.id != whole.definition.id
        assert again.definition.id == whole.definition.id

    @pytest.mark.usefixtures("github")
    def test_a_claim_keeps_what_was_written_to_the_agent_since_it_was_read(
        self, organization, workspace, user
    ):
        whole = _connect(organization, workspace, user, entry=None)
        claim = agent_connect._claim_entry

        def requested_meanwhile(row, entry):
            HarnessAgentVersionRuntime.no_workspace_objects.filter(id=row.id).update(
                agent_payload={
                    **row.agent_payload,
                    "requested_by_environments": ["environment-1"],
                }
            )
            return claim(row, entry)

        with patch(
            "simulate.services.agent_connect._claim_entry",
            side_effect=requested_meanwhile,
        ):
            support = _connect(organization, workspace, user, entry="support/agent.py")
        payload = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=whole.version.id
        ).agent_payload

        assert support.definition.id == whole.definition.id
        assert payload["entry"] == "support/agent.py"
        assert payload["requested_by_environments"] == ["environment-1"]

    @pytest.mark.usefixtures("github")
    def test_a_legacy_agent_with_a_blank_branch_and_no_entry_is_reused(
        self, organization, workspace, user
    ):
        legacy = _connect(organization, workspace, user, ref=None)
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=legacy.version.id
        )

        picked = _connect(
            organization, workspace, user, ref="main", entry="support/agent.py"
        )

        assert runtime.source.get("ref", "") == ""
        assert "entry" not in runtime.agent_payload
        assert picked.created is False
        assert picked.definition.id == legacy.definition.id

    def test_agents_already_doubled_answer_the_oldest(
        self, organization, workspace, user, github
    ):
        github.side_effect = _github_answers(lookup_status="error")
        oldest = _connect(organization, workspace, user, ref="main")
        doubled = _connect(organization, workspace, user, ref=None)
        github.side_effect = _github_answers()
        cache.delete(default_branch_key(workspace.id, "acme/agent"))

        answers = {
            _connect(organization, workspace, user, ref=ref).definition.id
            for ref in ("main", None, "main")
        }

        assert doubled.definition.id != oldest.definition.id
        assert answers == {oldest.definition.id}

    def test_copies_of_one_entry_answer_the_oldest_for_a_source_with_no_entry(
        self, organization, workspace, user, github
    ):
        github.side_effect = _github_answers(lookup_status="error")
        oldest = _connect(
            organization, workspace, user, ref="main", entry="support/agent.py"
        )
        doubled = _connect(
            organization, workspace, user, ref=None, entry="support/agent.py"
        )
        github.side_effect = _github_answers()
        cache.delete(default_branch_key(workspace.id, "acme/agent"))

        whole = _connect(organization, workspace, user, ref="main", entry=None)

        assert doubled.definition.id != oldest.definition.id
        assert whole.created is False
        assert whole.definition.id == oldest.definition.id


class TestMatchScope:
    @pytest.mark.usefixtures("github")
    def test_another_workspace_gets_its_own_agent(self, organization, workspace, user):
        other = Workspace.objects.create(
            name="Other", organization=organization, created_by=user
        )

        made = _connect(organization, workspace, user, ref=None)
        elsewhere = _connect(organization, other, user, ref="main")

        assert elsewhere.created is True
        assert elsewhere.definition.id != made.definition.id

    @pytest.mark.usefixtures("github")
    def test_an_agent_with_no_workspace_is_found_from_the_default_workspace_only(
        self, organization, workspace, user
    ):
        other = Workspace.objects.create(
            name="Other", organization=organization, created_by=user
        )
        legacy = _connect(organization, workspace, user)
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=legacy.version.id
        ).update(workspace=None)
        AgentDefinition.no_workspace_objects.filter(id=legacy.definition.id).update(
            workspace=None
        )

        again = _connect(organization, workspace, user)
        elsewhere = _connect(organization, other, user)

        assert again.created is False
        assert again.definition.id == legacy.definition.id
        assert elsewhere.created is True
        assert elsewhere.definition.id != legacy.definition.id

    @pytest.mark.usefixtures("github")
    def test_an_unknown_workspace_finds_no_agent_with_no_workspace(
        self, organization, workspace, user
    ):
        legacy = _connect(organization, workspace, user)
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=legacy.version.id
        ).update(workspace=None)
        AgentDefinition.no_workspace_objects.filter(id=legacy.definition.id).update(
            workspace=None
        )

        unscoped = existing_connected_agent(organization.id, None, PUBLIC)
        unknown = existing_connected_agent(organization.id, uuid.uuid4(), PUBLIC)

        assert unscoped is not None
        assert unscoped[0].id == legacy.definition.id
        assert unknown is None

    def test_an_upload_matches_its_entry_as_written(
        self, organization, workspace, user, github
    ):
        def connect(**fields):
            return connect_agent(
                organization=organization,
                workspace=workspace,
                user=user,
                source={**ARCHIVE, **fields},
                name="Harbor",
            )

        with patch(ARCHIVE_EXISTS, return_value=True):
            picked = connect(entry="support/agent.py")
            whole = connect()
            again = connect(entry="support/agent.py")

        assert whole.created is True
        assert whole.definition.id != picked.definition.id
        assert again.definition.id == picked.definition.id
        assert _lookups(github) == []

    @pytest.mark.usefixtures("github")
    def test_one_folder_written_three_ways_is_one_agent(
        self, settings, organization, workspace, user
    ):
        settings.HARNESS_SOURCE_SUBFOLDER_ENABLED = True

        agents = {
            _connect(organization, workspace, user, subfolder=folder).definition.id
            for folder in ("agent/", "/agent", "agent")
        }

        assert len(agents) == 1

    @pytest.mark.usefixtures("github")
    def test_the_dot_folder_is_the_root(self, settings, organization, workspace, user):
        settings.HARNESS_SOURCE_SUBFOLDER_ENABLED = True

        agents = {
            _connect(organization, workspace, user, subfolder=folder).definition.id
            for folder in (None, ".", "./")
        }

        assert len(agents) == 1


class TestScanMarksTheDefaultBranch:
    def test_a_scan_with_a_blank_branch_marks_the_agent_on_the_default_branch(
        self, auth_client, organization, workspace, user, github
    ):
        connected = _connect(organization, workspace, user, entry="support/agent.py")
        github.reset_mock()

        marked = _marked(auth_client, organization, workspace)

        assert marked == {
            "support/agent.py": str(connected.definition.id),
            "billing/agent.py": None,
        }
        assert len(_lookups(github)) == 1

    def test_github_is_asked_once_for_every_agent_found(
        self, auth_client, organization, workspace, user, github
    ):
        _connect(organization, workspace, user, entry="support/agent.py")
        github.side_effect = _github_answers(lookup_status="error")
        github.reset_mock()

        first = _marked(auth_client, organization, workspace)
        second = _marked(auth_client, organization, workspace)

        assert first == second == {"support/agent.py": None, "billing/agent.py": None}
        assert len(_lookups(github)) == 1

    def test_scanning_many_entries_runs_constant_db_queries(
        self, auth_client, organization, workspace, user, github
    ):
        support = _connect(organization, workspace, user, entry="support/agent.py")
        billing = _connect(organization, workspace, user, entry="billing/agent.py")
        blank_source = {name: value for name, value in PUBLIC.items() if name != "ref"}
        small_entries = [
            {"name": "support", "subfolder": "", "entry": "support/agent.py"},
            {"name": "billing", "subfolder": "", "entry": "billing/agent.py"},
        ]
        large_entries = [
            *small_entries,
            {"name": "sales", "subfolder": "", "entry": "sales/agent.py"},
            {"name": "ops", "subfolder": "", "entry": "ops/agent.py"},
            {"name": "hr", "subfolder": "", "entry": "hr/agent.py"},
            {"name": "legal", "subfolder": "", "entry": "legal/agent.py"},
        ]
        small_scan = AgentScan.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            source=blank_source,
            status=AgentScan.Status.FOUND,
            report={"agents": small_entries},
        )
        large_scan = AgentScan.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            source=blank_source,
            status=AgentScan.Status.FOUND,
            report={"agents": large_entries},
        )

        cache.delete(default_branch_key(workspace.id, "acme/agent"))
        github.reset_mock()
        with CaptureQueriesContext(connection) as small_queries:
            small_response = auth_client.get(f"{SCAN}{small_scan.id}/")

        assert small_response.status_code == 200, small_response.content
        assert len(_lookups(github)) == 1

        cache.delete(default_branch_key(workspace.id, "acme/agent"))
        github.reset_mock()
        with CaptureQueriesContext(connection) as large_queries:
            large_response = auth_client.get(f"{SCAN}{large_scan.id}/")

        assert large_response.status_code == 200, large_response.content
        assert len(_lookups(github)) == 1
        assert len(large_queries) == len(small_queries)
        marked = {
            agent["entry"]: agent["connected_agent_id"]
            for agent in large_response.json()["agents"]
        }
        assert marked == {
            "support/agent.py": str(support.definition.id),
            "billing/agent.py": str(billing.definition.id),
            "sales/agent.py": None,
            "ops/agent.py": None,
            "hr/agent.py": None,
            "legal/agent.py": None,
        }

        with CaptureQueriesContext(connection) as batch_queries:
            matched = existing_connected_agents(
                organization.id, workspace.id, PUBLIC, large_entries
            )
        assert len(batch_queries) == 2
        assert [pair[0].id if pair is not None else None for pair in matched] == [
            support.definition.id,
            billing.definition.id,
            None,
            None,
            None,
            None,
        ]
