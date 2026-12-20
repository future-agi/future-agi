"""A build's bind of a reused agent's version and the other writers of that agent's
rows: run at once they never deadlock, and every entry point takes its locks in one
rising order (job, agent, the agent's runtime rows)."""

import hashlib
import re
import threading
import uuid
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

import pytest
from django.db import connection, connections
from django.utils import timezone
from rest_framework.test import APIClient

from simulate.models import (
    AgentDefinition,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
)
from simulate.services import harness_agent_versions as service
from simulate.services.agent_connect import connect_checked_source, connect_lock_name
from simulate.services.agent_reading_sandbox import _store_reading
from simulate.services.agent_versions import set_environment_policy, set_production
from simulate.services.harness_agent_versions import (
    POLICY_FOLLOW,
    make_default,
    provider_agent_key,
    retry_preflight,
)
from simulate.services.hosted_harness import idempotency_lock_name
from simulate.services.production_project import ProductionProjectSelection
from simulate.tests.test_agent_connect_identity import (
    CONNECT,
    FINGERPRINT,
    LOOKUP,
    PUBLIC,
    _github_answers,
)
from simulate.tests.test_agent_move_api import _hosted_vapi_agent
from simulate.tests.test_agent_overview_api import _environment
from simulate.tests.test_agent_setup_service import source_agent
from simulate.tests.test_code_archives import storage as storage  # noqa: F401
from simulate.tests.test_harness_agent_creation import (
    EGRESS,
    VALUES,
    _post,
    _repo,
    _vapi,
)
from simulate.tests.test_harness_agent_creation import (
    gates as gates,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_connected_versions import (
    _built_from,
    _compatible_draft,
    _completed,
    _connect,
    _passed,
    _pinned,
    _runtime,
)
from tracer.models.project import Project
from tracer.services.observability_switch import _org_project_links_lock_key

NUDGE = "simulate.services.harness_versioning.nudges.schedule_environment_nudge"
PREFLIGHT = "simulate.services.harness_agent_versions._schedule_preflight"
E1 = "support/agent.py"
KEY = "bind-lock-order"
JOB, DEFINITION, RUNTIME, PROJECT = "job", "definition", "runtime", "project"
RANKS = {JOB: 2, DEFINITION: 3, RUNTIME: 4, PROJECT: "P"}
_ROW_LOCK = re.compile(r"\bFOR (?:NO KEY )?UPDATE\b")
_FROM = re.compile(r'\bFROM\s+"([^"]+)"')
_UPDATE = re.compile(r'^\s*UPDATE\s+"([^"]+)"')
_UUID = re.compile(
    r"[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}",
    re.IGNORECASE,
)


@pytest.fixture(autouse=True)
def building(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    settings.HARNESS_PROVIDER = "hosted"
    settings.HARNESS_AGENT_READING_ENABLED = True
    settings.HARNESS_SOURCE_SUBFOLDER_ENABLED = True


@pytest.fixture
def quiet():
    # What the writers queue for after their commit, which these tests make real.
    with patch(NUDGE), patch(PREFLIGHT):
        yield


def _tables():
    return {
        HostedHarnessJob._meta.db_table: JOB,
        AgentDefinition._meta.db_table: DEFINITION,
        HarnessAgentVersionRuntime._meta.db_table: RUNTIME,
        Project._meta.db_table: PROJECT,
    }


def _row_lock(sql, cursor):
    """What a statement locked: a locking read (FOR UPDATE or FOR NO KEY UPDATE, with
    or without OF) that found a row, or an UPDATE of an agent or a runtime row that
    changed one. None for anything else."""
    if (cursor.rowcount or 0) < 1:
        return None
    updated = _UPDATE.match(sql)
    if updated is not None:
        kind = _tables().get(updated.group(1))
        return kind if kind in (DEFINITION, RUNTIME) else None
    if not sql.lstrip().upper().startswith("SELECT") or not _ROW_LOCK.search(sql):
        return None
    read = _FROM.search(sql)
    return _tables().get(read.group(1)) if read is not None else None


def _advisory_key(name):
    # As advisory_xact_lock turns a name into Postgres's key.
    return int.from_bytes(
        hashlib.sha256(name.encode("utf-8")).digest()[:8], "big", signed=True
    )


def _agent_lock_name(organization_id, workspace_id, key):
    names = []
    with patch.object(service, "advisory_xact_lock", side_effect=names.append):
        service.lock_provider_identity(organization_id, workspace_id, key)
    return names[0]


def _agent(user, workspace, **fields):
    return AgentDefinition.objects.create(
        agent_name="support",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=user.organization,
        workspace=workspace,
        **fields,
    )


def _two_versions(user, workspace):
    """An agent connected from a repository without an entry: V1, its connect
    version, whose row records no entry, and V2, its later version, both checked."""
    agent = _agent(user, workspace, found_checked_at=timezone.now())
    first = _passed(agent)
    second = _compatible_draft(agent, first)
    return agent, first, second


def _environment_on(agent, version):
    """An environment built on ``version`` and pinned to it."""
    return _pinned(
        _built_from(
            _completed(_environment(agent, 1), version), version, source_agent()
        )
    )


def _client(user):
    api = APIClient()
    api.force_authenticate(user=user)
    return api


def _named(agent, version):
    body = _repo()
    body["metadata"].update(
        agent_definition_id=str(agent.id), agent_version_id=str(version.id)
    )
    return body


def _reading():
    # The first reading of a voice agent's code, in the folder the version names.
    return (
        {"agent": source_agent(type="voice"), "sdk_version": "0.2.3"},
        {"agent": {"name": "support"}},
    )


def _entry_of(version):
    return (_runtime(version).agent_payload or {}).get("entry")


def _connect_row(version_id):
    return HarnessAgentVersionRuntime.no_workspace_objects.get(
        agent_version_id=version_id
    )


def _rendezvous(mine, theirs):
    """Once the thread holds its first row lock on a job, an agent or a runtime row,
    it says so and waits (3 s at most) until the other thread holds its own."""
    fired = []

    def wrapper(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if (
            not fired
            and not many
            and _row_lock(sql, context["cursor"]) in (JOB, DEFINITION, RUNTIME)
        ):
            fired.append(True)
            mine.set()
            theirs.wait(timeout=3)
        return result

    return wrapper


def _side(target, mine, theirs, results, name):
    try:
        with connection.execute_wrapper(_rendezvous(mine, theirs)):
            results[name] = target()
    except Exception as exc:  # noqa: BLE001 - reported below
        results[name] = exc
    finally:
        mine.set()
        connection.close()


def _at_once(build, other):
    a_holds, b_holds = threading.Event(), threading.Event()
    results = {}
    threads = [
        threading.Thread(target=_side, args=(build, a_holds, b_holds, results, "a")),
        threading.Thread(target=_side, args=(other, b_holds, a_holds, results, "b")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    return results["a"], results["b"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("gates", "quiet", "storage")
@pytest.mark.parametrize(
    "other",
    ["named_build", "check_retry", "policy_follow", "activation_move", "first_reading"],
)
def test_an_entry_claim_and_a_bind_of_one_version_never_deadlock(
    user, workspace, other
):
    second = environment = None
    if other == "first_reading":
        # Just connected, as every connected agent is made: a text agent whose one
        # version is still being checked.
        agent = _agent(user, workspace)
        first = _connect(agent)
        admitted = first
    else:
        # A claims V1's row and binds V2, production. Holding the claimed row, A
        # reads V2's row as it stands and never waits for it, so a move holding V2
        # that then needs V1 waits for A, and A never waits for it.
        agent, first, second = _two_versions(user, workspace)
        if other in ("policy_follow", "activation_move"):
            # Built on V1, the row A claims, and pinned to it: the move touches both
            # rows A's bind reads.
            environment = _environment_on(agent, first)
        set_production(second)
        admitted = second
    if other == "check_retry":
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version=first
        ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.FAILED)
    runtime = _runtime(first)
    document, contract = _reading()
    others = {
        "named_build": lambda: _post(_client(user), workspace, _named(agent, first)),
        "check_retry": lambda: retry_preflight(first),
        "policy_follow": lambda: set_environment_policy(
            environment, policy=POLICY_FOLLOW, user=user
        ),
        "activation_move": lambda: make_default(second, environment, user=None),
        "first_reading": lambda: _store_reading(
            runtime, agent, document, contract, None
        ),
    }

    jobs_before = HostedHarnessJob.no_workspace_objects.count()
    built, done = _at_once(
        lambda: _post(_client(user), workspace, _repo(entry=E1)), others[other]
    )

    # Neither side failed, a deadlock (40P01) included.
    assert not isinstance(built, Exception), built
    assert not isinstance(done, Exception), done
    if other == "first_reading":
        assert built.status_code == 409, built.content
        assert built.json()["error"] == "version_not_ready"
        assert HostedHarnessJob.no_workspace_objects.count() == jobs_before
        assert done.status == "stored"
        agent.refresh_from_db()
        assert agent.agent_type == AgentDefinition.AgentTypeChoices.VOICE
        return
    job = HostedHarnessJob.no_workspace_objects.get(id=built.json()["job"]["job_id"])
    assert job.agent_version_id == admitted.id
    assert _entry_of(first) == E1
    if other == "named_build":
        assert done.status_code == 202, done.content
    elif other == "check_retry":
        assert _runtime(first).preflight_status == (
            HarnessAgentVersionRuntime.PreflightStatus.PENDING
        )
    elif other == "policy_follow":
        environment.refresh_from_db()
        assert environment.agent_version_id == second.id
    elif other == "activation_move":
        assert isinstance(done, str) and done
    else:
        assert done.status == "stored"
        agent.refresh_from_db()
        assert agent.agent_type == AgentDefinition.AgentTypeChoices.VOICE


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("quiet", "storage")
def test_an_agents_page_connect_claims_the_entry_in_its_own_transaction(auth_client):
    with (
        patch(FINGERPRINT, return_value=None),
        patch(LOOKUP, side_effect=_github_answers()),
    ):
        connected = auth_client.post(
            CONNECT, {**PUBLIC, "name": "Harbor"}, format="json"
        )
        assert connected.status_code == 201, connected.content
        made = connected.json()
        assert "entry" not in _connect_row(made["version_id"]).agent_payload

        # The same repository, folder and branch, naming an entry: the request opens
        # no transaction, so the connect holds the agent's row in one of its own.
        again = auth_client.post(
            CONNECT, {**PUBLIC, "entry": E1, "name": "Harbor"}, format="json"
        )

    assert again.status_code == 200, again.content
    assert again.json()["exists"] is True
    assert again.json()["agent_id"] == made["agent_id"]
    assert _connect_row(made["version_id"]).agent_payload["entry"] == E1


class _Ranks:
    """The ranked locks each transaction on this connection takes, in order: an
    existing job 2, an agent 3, a runtime row 4, a project row P, and the advisory
    locks named in ``advisory``. A lock the transaction already holds, by key (an
    advisory key, a job or project id, an agent id), is not taken again; runtime rows
    are locked by different columns, so they are all kept."""

    def __init__(self, advisory, definitions):
        self.advisory = advisory
        self.definitions = {str(one) for one in definitions}
        self.transactions = []
        self.current = []
        self.held = set()

    def end(self):
        if self.current:
            self.transactions.append(self.current)
        self.current, self.held = [], set()

    def __call__(self, execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if not many:
            self._note(sql, [str(one) for one in params or ()], context["cursor"])
        if not context["connection"].in_atomic_block:
            # Autocommit: the statement was a transaction of its own.
            self.end()
        return result

    def _note(self, sql, params, cursor):
        if "pg_advisory_xact_lock" in sql:
            rank = self.advisory.get(int(params[0])) if params else None
            key = ("advisory", params[0]) if params else None
        else:
            kind = _row_lock(sql, cursor)
            if kind is None:
                return
            rank = RANKS[kind]
            key = self._key(kind, params)
        if rank is None or key in self.held:
            return
        if key is not None:
            self.held.add(key)
        self.current.append((rank, key))

    def _key(self, kind, params):
        if kind == DEFINITION:
            known = [one for one in params if one in self.definitions]
            return (kind, known[0]) if known else None
        if kind in (JOB, PROJECT):
            ids = [str(uuid.UUID(one)) for one in params if _UUID.fullmatch(one)]
            return (kind, ids[0]) if ids else None
        return None

    def without(self, key):
        """Drop the locks of a row the call itself made."""
        self.end()
        self.transactions = [
            [one for one in transaction if one[1] != key]
            for transaction in self.transactions
        ]

    def sequences(self):
        self.end()
        collapsed = []
        for transaction in self.transactions:
            ranks = []
            for rank, _key in transaction:
                if not ranks or ranks[-1] != rank:
                    ranks.append(rank)
            if ranks:
                collapsed.append(ranks)
        return collapsed


@contextmanager
def _recorded(ranks):
    db = connections["default"]
    commit, rollback = db.commit, db.rollback

    def committed():
        commit()
        ranks.end()

    def rolled_back():
        rollback()
        ranks.end()

    with (
        patch.object(db, "commit", committed),
        patch.object(db, "rollback", rolled_back),
        db.execute_wrapper(ranks),
    ):
        yield ranks


def _rising(sequence):
    # (a) ranks never go down; (b) no project lock after an agent or runtime row.
    numbers = [one for one in sequence if one != "P"]
    assert numbers == sorted(numbers), sequence
    after_rows = False
    for one in sequence:
        after_rows = after_rows or one in (3, 4)
        assert not (one == "P" and after_rows), sequence


def _build_case(user, workspace):
    agent, first, second = _two_versions(user, workspace)
    set_production(second)

    def call():
        response = _post(_client(user), workspace, _repo(entry=E1), key=KEY)
        assert response.status_code == 202, response.content
        assert _entry_of(first) == E1
        return response.json()["job"]["job_id"]

    return agent, call


def _provider_case(user, workspace):
    agent, _version = _hosted_vapi_agent(user.organization, workspace)
    key = provider_agent_key("vapi", "asst_v1", "voice", "")

    def call():
        response = _post(_client(user), workspace, _vapi("asst_v1"), key=KEY)
        assert response.status_code == 202, response.content
        return response.json()["job"]["job_id"]

    return agent, call, _agent_lock_name(user.organization.id, workspace.id, key)


def _named_case(user, workspace):
    agent, first, _second = _two_versions(user, workspace)

    def call():
        response = _post(_client(user), workspace, _named(agent, first), key=KEY)
        assert response.status_code == 202, response.content
        return response.json()["job"]["job_id"]

    return agent, call


def _page_case(user, workspace, auth_client):
    connected = auth_client.post(CONNECT, {**PUBLIC, "name": "Harbor"}, format="json")
    assert connected.status_code == 201, connected.content
    agent = AgentDefinition.no_workspace_objects.get(id=connected.json()["agent_id"])

    def call():
        again = auth_client.post(
            CONNECT, {**PUBLIC, "entry": E1, "name": "Harbor"}, format="json"
        )
        assert again.status_code == 200, again.content
        assert again.json()["exists"] is True
        assert again.json()["agent_id"] == str(agent.id)

    return agent, call


def _selection_case(user, workspace):
    agent, _first, _second = _two_versions(user, workspace)
    source = {
        "kind": "github",
        "repository": "acme/agent",
        "ref": "main",
        "commit_sha": "a" * 40,
        "visibility": "public",
        "entry": E1,
    }

    def call():
        found = connect_checked_source(
            organization=user.organization,
            workspace=workspace,
            user=user,
            source=source,
            name="Harbor",
            project_selection=ProductionProjectSelection(project_name="harbor-prod"),
        )
        assert found.created is False
        assert found.definition.id == agent.id

    return agent, call


def _follow_case(user, workspace):
    agent, first, second = _two_versions(user, workspace)
    environment = _environment_on(agent, first)
    set_production(second)

    def call():
        set_environment_policy(environment, policy=POLICY_FOLLOW, user=user)

    return agent, call


def _activation_case(user, workspace):
    agent, first, second = _two_versions(user, workspace)
    environment = _environment_on(agent, first)

    def call():
        assert make_default(second, environment, user=None)

    return agent, call


def _reading_case(user, workspace):
    agent = _agent(user, workspace)
    runtime = _runtime(_connect(agent))
    document, contract = _reading()

    def call():
        outcome = _store_reading(runtime, agent, document, contract, None)
        assert outcome.status == "stored"

    return agent, call


# The collapsed sequence of each transaction, in order; ``policy_follow`` is a prefix.
# A repository reuse holds only the entry row it claimed and reads the version it
# binds; a provider reuse or a named build holds the bound version's row, the only
# runtime row of the agent it takes, so a discard of that version waits for the pin.
EXPECTED = {
    "repository_reuse": [[0, 1, 3, 4]],
    "provider_reuse": [[0, 1, 3, 4]],
    "named_build": [[0, 3, 4]],
    "agents_page_connect": [[1, 3, 4]],
    "found_with_selection": [[1, 3, 4], ["P", 3]],
    "policy_follow": [[2, 4]],
    "activation_move": [[2, 4], [4]],
    "first_reading": [[3, 4]],
}


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("gates", "quiet", "storage")
@pytest.mark.parametrize("case", list(EXPECTED))
def test_every_bind_entry_takes_locks_in_one_order(user, workspace, auth_client, case):
    organization = user.organization
    advisory = {
        _advisory_key(idempotency_lock_name(organization, KEY)): 0,
        _advisory_key(
            connect_lock_name(
                organization.id,
                workspace.id,
                {"kind": "github", "repository": "acme/agent"},
            )
        ): 1,
        _org_project_links_lock_key(organization.id): "P",
    }
    with (
        patch(FINGERPRINT, return_value=None),
        patch(LOOKUP, side_effect=_github_answers()),
    ):
        if case == "provider_reuse":
            agent, call, agent_lock = _provider_case(user, workspace)
            advisory[_advisory_key(agent_lock)] = 1
        elif case == "agents_page_connect":
            agent, call = _page_case(user, workspace, auth_client)
            advisory[
                _advisory_key(
                    connect_lock_name(
                        organization.id,
                        agent.workspace_id,
                        {"kind": "github", "repository": "acme/agent"},
                    )
                )
            ] = 1
        else:
            agent, call = {
                "repository_reuse": _build_case,
                "named_build": _named_case,
                "found_with_selection": _selection_case,
                "policy_follow": _follow_case,
                "activation_move": _activation_case,
                "first_reading": _reading_case,
            }[case](user, workspace)

        with _recorded(_Ranks(advisory, [agent.id])) as ranks:
            made = call()
    if made is not None:
        # The job the call made is its own row, which no other transaction sees.
        ranks.without((JOB, str(made)))

    sequences = ranks.sequences()
    for sequence in sequences:
        _rising(sequence)
    if case == "policy_follow":
        assert sequences[0][:2] == EXPECTED[case][0], sequences
        # Whatever the move takes after the runtime row, it takes no agent row.
        assert 3 not in sequences[0], sequences
    else:
        assert sequences == EXPECTED[case], sequences


def _build_advisory(organization, workspace):
    """The ranked advisory locks of a build of the repository: its idempotency key 0,
    the connect lock of the repository's folder 1, the project links P."""
    return {
        _advisory_key(idempotency_lock_name(organization, KEY)): 0,
        _advisory_key(
            connect_lock_name(
                organization.id,
                workspace.id,
                {"kind": "github", "repository": "acme/agent"},
            )
        ): 1,
        _org_project_links_lock_key(organization.id): "P",
    }


class _Rows(_Ranks):
    """``_Ranks`` that tells the runtime rows of ``versions`` apart: a row locked by
    its version (a bind's read) or updated by its own id (an entry claim) is keyed by
    its version, and recorded once per transaction."""

    def __init__(self, advisory, definitions, versions):
        super().__init__(advisory, definitions)
        self.rows = {}
        for version in versions:
            self.rows[str(version.id)] = str(version.id)
            self.rows[str(_runtime(version).id)] = str(version.id)

    def _key(self, kind, params):
        if kind != RUNTIME:
            return super()._key(kind, params)
        known = [self.rows[one] for one in params if one in self.rows]
        return (kind, known[0]) if known else None

    def runtime_rows(self):
        """The runtime rows each transaction of ``sequences`` locked, in order."""
        self.end()
        return [
            [key for rank, key in transaction if rank == RANKS[RUNTIME]]
            for transaction in self.transactions
            if transaction
        ]


def _build_after_connect(user, workspace, body, entry=None):
    """Post ``body``, a build naming no agent, whose admission finds no agent to
    reuse: the repository's agent is connected after admission and before the
    build's transaction opens, as a connect on the Agents page committing then would,
    so the build binds through its source's connect. V1, the agent's connect
    version, records ``entry`` when one is given; V2 is production. Every lock taken
    from then on is recorded. The job, the recorder, V1 and V2."""
    connected = {}
    with ExitStack() as stack:

        def connected_meanwhile(*_args, **_kwargs):
            if connected:
                return
            agent, first, second = _two_versions(user, workspace)
            set_production(second)
            if entry:
                # As a connect naming the entry leaves its row.
                payload = {**_runtime(first).agent_payload, "entry": entry}
                HarnessAgentVersionRuntime.no_workspace_objects.filter(
                    agent_version=first
                ).update(agent_payload=payload)
            connected.update(first=first, second=second)
            connected["ranks"] = stack.enter_context(
                _recorded(
                    _Rows(
                        _build_advisory(user.organization, workspace),
                        [agent.id],
                        [first, second],
                    )
                )
            )

        with (
            patch(FINGERPRINT, return_value=None),
            patch(LOOKUP, side_effect=_github_answers()),
            patch(EGRESS, side_effect=connected_meanwhile),
        ):
            built = _post(_client(user), workspace, body, key=KEY)

    assert built.status_code == 202, built.content
    assert connected, "the agent was never connected after the build's admission"
    job = HostedHarnessJob.no_workspace_objects.get(id=built.json()["job"]["job_id"])
    ranks = connected["ranks"]
    # The job the build made is its own row, which no other transaction sees.
    ranks.without((JOB, str(job.id)))
    return job, ranks, connected["first"], connected["second"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("gates", "quiet", "storage")
@pytest.mark.parametrize("entry", [E1, None], ids=["names_its_entry", "names_none"])
def test_a_found_agent_with_no_claim_locks_the_row_it_binds(user, workspace, entry):
    """A build that finds its repository's agent connected already, whose entry row
    needs no claim (the row records the entry the build names, or the build names
    none and the folder has one agent), locks the row of the version it binds after
    the agent's row, as every other bind does, so a discard of that version waits
    for the pin."""
    job, ranks, _first, second = _build_after_connect(
        user, workspace, _repo(values=VALUES, entry=entry), entry=entry
    )

    assert job.agent_version_id == second.id
    sequences = ranks.sequences()
    for sequence in sequences:
        _rising(sequence)
    # One transaction: the build's key, the folder's connect lock, the agent's row,
    # then the row of V2, production, the version bound.
    assert sequences == [[0, 1, 3, 4]], sequences
    assert ranks.runtime_rows() == [[(RUNTIME, str(second.id))]]


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("gates", "quiet", "storage")
def test_a_claim_on_another_row_does_not_lock_the_bound_row(user, workspace):
    """A build that finds its repository's agent connected with no entry claims V1's
    row, the connect version's, for the entry it names, and binds V2, production:
    holding the claimed row, it reads V2's row and never locks it, so it holds one
    runtime row of the agent at most."""
    job, ranks, first, second = _build_after_connect(
        user, workspace, _repo(values=VALUES, entry=E1)
    )

    assert job.agent_version_id == second.id
    assert _entry_of(first) == E1
    sequences = ranks.sequences()
    for sequence in sequences:
        _rising(sequence)
    # One transaction: the build's key, the folder's connect lock, the agent's row,
    # then V1's row, claimed.
    assert sequences == [[0, 1, 3, 4]], sequences
    # The one runtime row held is the claimed one; V2's is read as it stands.
    assert ranks.runtime_rows() == [[(RUNTIME, str(first.id))]]
