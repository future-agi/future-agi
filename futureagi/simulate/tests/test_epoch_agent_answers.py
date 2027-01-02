"""What an agent reads through MCP of Epochs, evidence imports and Debug failures: no
personal data or keys, every case, both ends of a conversation, tools instead of
commands, and an answer under the MCP limit. The web app, the CLI and API keys read what
they read before."""

import json
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import uuid4

import pytest

from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import _make_workspace_user
from mcp_server.api_executor import (
    APIExecutionError,
    DjangoAPIExecutor,
    MCPRequestContext,
)
from mcp_server.generated_registry import registry
from mcp_server.response_limits import MAX_RESPONSE_BYTES
from model_hub.models.ai_model import AIModel
from simulate.models import (
    AgentFixCandidate,
    AgentFixRun,
    CallTranscript,
    EvidenceImport,
    EvidenceImportCase,
    HostedHarnessJob,
)
from simulate.pydantic_schemas.agent_fix import CheckRecord
from simulate.selectors.agent_fix import TRANSCRIPT_CHARS
from simulate.selectors.failing_case_evidence import failing_case_source_id
from simulate.tests.test_agent_fix_issue import (
    _import,
    _issue,
    _job,
)
from simulate.tests.test_agent_fix_issue import (
    issues_entitled as issues_entitled,  # noqa: F401 - fixture
)
from simulate.tests.test_agent_fix_outside import (
    HELD,
    KEYS,
    _added_as_held,
    _attempt,
    _key_holds_back,
    _submit,
    _transcripts,
)
from simulate.tests.test_agent_fix_outside import (  # noqa: F401 - fixtures
    any_suite_may_launch as any_suite_may_launch,
)
from simulate.tests.test_agent_fix_outside import base_source as base_source
from simulate.tests.test_agent_fix_outside import both_failing as both_failing
from simulate.tests.test_agent_fix_outside import entitled as entitled
from simulate.tests.test_agent_fix_outside import environment as environment
from simulate.tests.test_agent_fix_outside import key_client as key_client
from simulate.tests.test_agent_fix_outside import source_run as source_run
from simulate.tests.test_agent_fix_outside import storage as storage
from simulate.tests.test_agent_fix_outside import temporal as temporal
from simulate.tests.test_agent_fix_outside import turned_on as turned_on
from simulate.tests.test_agent_fix_outside import versioning_on as versioning_on
from simulate.tests.test_agent_fix_services import _executions, _fix_run
from simulate.tests.test_evidence_import_api import _call, _evidence, _observe
from simulate.views import epoch_agent_answers
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.project import Project
from tracer.selectors.observe_evidence import Label, Turn

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("dollar_credit_client")]

ENVIRONMENTS = "/simulate/api/harness-environments"
EPOCHS = "/simulate/api/agent-fix-runs"
ISSUES = "/simulate/api/agent-fix-issues"
State = AgentFixRun.State
EMAIL = "jane.doe@example.com"
CARD = "4111 1111 1111 1111"
T0 = datetime(2026, 11, 10, 9, 0, tzinfo=UTC)
EPOCH_ONLY = frozenset({"epoch", "context"})
EXECUTOR = DjangoAPIExecutor()
# The read of one drafted case, which has no tool in the catalog yet.
CASE_TOOL = replace(
    registry.get("get_evidence_import"),
    name="get_evidence_import_case",
    input_schema={
        "type": "object",
        "properties": {
            name: {"type": "string"} for name in ("id", "import_id", "case_id")
        },
    },
    request={
        "method": "GET",
        "path": "/simulate/api/harness-environments/{id}/evidence-imports/{import_id}"
        "/cases/{case_id}/",
        "parameters": {"path": ["id", "import_id", "case_id"], "query": [], "body": []},
    },
)


@pytest.fixture
def mcp(user, workspace):
    """Call a tool as an MCP connection does; ``scopes`` None is a full sign-in."""

    def call(tool, *, scopes=None, **arguments):
        return EXECUTOR.execute_sync(
            registry.get(tool) if isinstance(tool, str) else tool,
            arguments,
            MCPRequestContext(user, user.organization, workspace, oauth_scopes=scopes),
        )

    return call


@pytest.fixture
def project(environment):
    return Project.objects.create(
        name="Support agent",
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _personal(source_id):
    """A source with an email or a card number in every part redaction reads."""
    return _evidence(
        source_id,
        turns=(
            Turn("user", f"Refund me, I'm {EMAIL}", False, "t", T0),
            Turn("agent", f"Refunded to card {CARD}", False, "t", T0),
        ),
        tool_calls=(
            _call(
                "refund",
                input=json.dumps({"email": EMAIL}),
                output=f"card {CARD}",
                error=f"no customer {EMAIL}",
            ),
        ),
        labels=(Label("note", "text", f"ask {EMAIL}", f"card {CARD}", "session"),),
    )


def _size(answer):
    return len(json.dumps(answer, default=str, ensure_ascii=False).encode())


class TestAnImport:
    def _made(self, auth_client, environment, project, found):
        with _observe(found):
            response = auth_client.post(
                f"{ENVIRONMENTS}/{environment.id}/evidence-imports/",
                {
                    "project_id": str(project.id),
                    "source_kind": "session",
                    "ids": list(found),
                },
                format="json",
            )
        assert response.status_code == 201, response.content
        return response.json()

    def test_no_personal_data_reaches_an_mcp_read_or_create(
        self, auth_client, mcp, environment, project
    ):
        source = str(uuid4())
        found = {source: _personal(source)}
        made = self._made(auth_client, environment, project, found)

        with _observe(found):
            read = mcp(
                "get_evidence_import", id=str(environment.id), import_id=made["id"]
            )
            created = mcp(
                "create_evidence_import",
                id=str(environment.id),
                source_kind="session",
                project_id=str(project.id),
                ids=[source],
            )
            page = auth_client.get(
                f"{ENVIRONMENTS}/{environment.id}/evidence-imports/{made['id']}/"
            ).json()

        for answer in (read, created):
            text = json.dumps(answer, default=str)
            assert EMAIL not in text and CARD not in text
            [case] = answer["cases"]
            assert "<EMAIL_ADDRESS>" in case["transcript"]["turns"][0]["text"]
            assert "<EMAIL_ADDRESS>" in case["tool_calls"]["calls"][0]["input"]
            assert "<EMAIL_ADDRESS>" in case["labels"][0]["value"]
            assert set(answer["redaction"]) == {"method", "reason", "total"}
            assert answer["redaction"]["total"] > 0
        # A person still reviews what redaction replaces.
        for shown in (made, page):
            assert EMAIL in shown["cases"][0]["transcript"]["turns"][0]["text"]
            assert EMAIL in {one["value"] for one in shown["redaction"]["findings"]}

    def test_a_case_made_from_a_scenario_held_back_is_left_out(
        self, mcp, environment, both_failing
    ):
        _key_holds_back(environment, [HELD])
        run_id = both_failing.test_execution_id
        made = EvidenceImport.objects.create(
            organization_id=environment.organization_id,
            workspace_id=environment.workspace_id,
            environment=environment,
            source_kind="failing_case",
        )
        case = EvidenceImportCase.objects.create(
            evidence_import=made,
            position=0,
            status="drafted",
            source_id=failing_case_source_id(run_id, HELD),
            source_ref=HELD,
            source_run_id=run_id,
            source_scenario_key=HELD,
        )
        asked = {"id": str(environment.id), "import_id": str(made.id)}
        one = {**asked, "case_id": str(case.id)}

        read = mcp("get_evidence_import", scopes=EPOCH_ONLY, **asked)
        assert HELD not in json.dumps(read, default=str)
        with pytest.raises(APIExecutionError) as refused:
            mcp(CASE_TOOL, scopes=EPOCH_ONLY, **one)
        assert refused.value.status_code == 404

        before = EvidenceImport.objects.count()
        with pytest.raises(APIExecutionError) as refused:
            mcp(
                "create_evidence_import",
                scopes=EPOCH_ONLY,
                id=str(environment.id),
                source_kind="failing_case",
                run_id=str(run_id),
                scenario_keys=[f" {HELD} "],
            )
        assert refused.value.status_code == 400
        assert "Only failing or flaky cases" in str(refused.value)
        assert EvidenceImport.objects.count() == before

        assert HELD in json.dumps(mcp("get_evidence_import", **asked), default=str)
        assert HELD in json.dumps(mcp(CASE_TOOL, **one), default=str)

    def test_the_answer_of_an_add_is_redacted_too(
        self, auth_client, mcp, environment, project
    ):
        source = str(uuid4())
        found = {source: _personal(source)}
        made = self._made(auth_client, environment, project, found)
        body = {
            "case_ids": [made["cases"][0]["id"]],
            "expected_drafts": {
                "environment": {"id": None, "revision": 0},
                "suite": {"id": None, "revision": 0},
            },
            "idempotency_key": "add",
        }
        with (
            _observe(found),
            patch("simulate.views.harness_environment.add_to_suite", return_value=True),
        ):
            answer = mcp(
                "add_evidence_import_cases",
                id=str(environment.id),
                import_id=made["id"],
                **body,
            )
            web = auth_client.post(
                f"{ENVIRONMENTS}/{environment.id}/evidence-imports/{made['id']}/add/",
                body,
                format="json",
            ).json()

        text = json.dumps(answer, default=str)
        assert answer["saved"] is True and "<EMAIL_ADDRESS>" in text
        assert EMAIL not in text and CARD not in text
        assert EMAIL in json.dumps(web["evidence_import"]["redaction"]["findings"])

    def test_a_large_import_lists_every_case_and_how_each_one_ended(
        self, auth_client, mcp, environment, project
    ):
        """Only a listed case can be added to the suite, so conversations are cut, not
        cases."""
        found = {
            source: _evidence(
                source,
                turns=tuple(
                    Turn("user", f"turn {n} of {source} {'x ' * 90}", False, "t", T0)
                    for n in range(14)
                ),
                tool_calls=tuple(
                    _call("lookup", output="paid " * 60) for _ in range(8)
                ),
            )
            for source in (str(uuid4()) for _ in range(20))
        }
        made = self._made(auth_client, environment, project, found)
        assert _size(made) > MAX_RESPONSE_BYTES

        with _observe(found):
            read = mcp(
                "get_evidence_import", id=str(environment.id), import_id=made["id"]
            )

        assert "_mcp" not in read
        assert _size(read) < MAX_RESPONSE_BYTES
        whole = {one["id"]: one["transcript"]["turns"] for one in made["cases"]}
        assert {one["id"] for one in read["cases"]} == set(whole)
        for case in read["cases"]:
            turns, left_out = (
                case["transcript"]["turns"],
                case["transcript"]["turns_left_out"],
            )
            assert turns[-1]["text"].startswith("turn 13 ")
            assert len(turns) + left_out == len(whole[case["id"]])

    def test_a_very_large_import_keeps_every_id_an_answer_can_hold(
        self, auth_client, mcp, environment, project
    ):
        found = {
            source: _evidence(
                source, turns=(Turn("user", f"Refund order {source}", False, "t", T0),)
            )
            for source in (str(uuid4()) for _ in range(400))
        }
        made = self._made(auth_client, environment, project, found)
        checks = [{"name": f"goal_{n}", "what": "looks it up " * 5} for n in range(3)]
        cases = EvidenceImportCase.no_workspace_objects.filter(
            evidence_import_id=made["id"]
        )
        cases.update(
            status="drafted",
            scenario_name="Customer asks for a refund of a late order",
            new_sub_goals=checks,
        )
        asked = {"id": str(environment.id), "import_id": made["id"]}

        with _observe(found):
            read = mcp("get_evidence_import", **asked)
        position = {str(one.id): one.position for one in cases}
        cases.filter(position__gte=120).delete()
        with _observe(found):
            fewer = mcp("get_evidence_import", **asked)

        for answer, total in ((read, 400), (fewer, 120)):
            assert "_mcp" not in answer
            assert _size(answer) < 56 * 1024
            assert answer["case_count"] == total
            assert len(answer["cases"]) + answer["cases_left_out"] == total
        assert fewer["cases_left_out"] == 0
        shown = [position[str(one["id"])] for one in read["cases"]]
        assert len(shown) > 150 and shown == list(range(len(shown)))

    def test_a_few_long_cases_before_many_short_ones_still_fit(
        self, mcp, environment, project
    ):
        """Cases differ in size, so how many fit does not follow from their average."""
        made = EvidenceImport.objects.create(
            organization_id=environment.organization_id,
            workspace_id=environment.workspace_id,
            environment=environment,
            project=project,
            source_kind="session",
        )
        EvidenceImportCase.objects.bulk_create(
            EvidenceImportCase(
                evidence_import=made,
                position=n,
                source_id=str(uuid4()),
                status="drafted" if n < 300 else "pending",
                scenario_name="ग्राहक पैसा वापस मांगता है " * 7 if n < 300 else "",
            )
            for n in range(1500)
        )

        with _observe({}):
            read = mcp(
                "get_evidence_import", id=str(environment.id), import_id=str(made.id)
            )

        assert "_mcp" not in read
        assert _size(read) < 56 * 1024
        assert {one["status"] for one in read["cases"]} == {"drafted"}
        assert len(read["cases"]) + read["cases_left_out"] == 1500

    def test_drafted_cases_come_first_and_drafting_reads_no_conversation(
        self, auth_client, mcp, environment, project
    ):
        # Two imports of one conversation are one case, so each says something else.
        found = {
            source: _evidence(
                source,
                turns=(
                    Turn("user", said, False, "t", T0),
                    Turn("agent", "Done", False, "t", T0),
                ),
            )
            for source, said in (
                (str(uuid4()), f"Refund my {item}") for item in ("hat", "kite", "lamp")
            )
        }
        made = self._made(auth_client, environment, project, found)
        added, pending, drafted = (one["id"] for one in made["cases"])
        cases = EvidenceImportCase.no_workspace_objects
        cases.filter(id=added).update(status="added")
        cases.filter(id=drafted).update(status="drafted")

        def read():
            with _observe(found):
                return mcp(
                    "get_evidence_import", id=str(environment.id), import_id=made["id"]
                )

        settled = read()
        EvidenceImport.no_workspace_objects.filter(id=made["id"]).update(
            drafting_job=environment
        )
        drafting = read()

        assert [str(one["id"]) for one in settled["cases"]] == [drafted, pending, added]
        assert settled["cases_by_status"] == {"drafted": 1, "pending": 1, "added": 1}
        assert all(one["transcript"]["turns"] for one in settled["cases"])
        assert drafting["drafting"] is True
        assert [one["transcript"]["turns"] for one in drafting["cases"]] == [[], [], []]
        assert drafting["cases"][0]["transcript"]["turns_left_out"] == 2

    def test_an_issue_epoch_s_drafts_are_redacted_too(
        self, auth_client, mcp, environment, project
    ):
        source = str(uuid4())
        found = {source: _personal(source)}
        made = _import(environment, _issue(project), [source], status="drafted")
        # Read when it was made, as an import stores it.
        made.cases.update(parts={})
        job = _job(environment, made)

        with _observe(found):
            read = mcp("get_issue_epoch", id=str(job.id))
            page = auth_client.get(f"{ISSUES}/{job.id}/").json()

        text = json.dumps(read, default=str)
        assert EMAIL not in text and CARD not in text
        [case] = read["evidence_import"]["cases"]
        assert "<EMAIL_ADDRESS>" in case["transcript"]["turns"][0]["text"]
        assert (read["phase"], set(read)) == (page["phase"], set(page))
        assert EMAIL in json.dumps(page["evidence_import"]["redaction"]["findings"])

    def test_one_case_held_back_from_a_coding_agent_reads_as_not_found(
        self, mcp, user, environment
    ):
        _key_holds_back(environment, [HELD])
        made = _transcripts(user, environment, [f"chat about {HELD}", "second one"])
        held, open_case = made.cases.order_by("position")
        _added_as_held(held)

        def read(case, scopes):
            return mcp(
                CASE_TOOL,
                scopes=scopes,
                id=str(environment.id),
                import_id=str(made.id),
                case_id=str(case.id),
            )

        with pytest.raises(APIExecutionError) as refused:
            read(held, EPOCH_ONLY)

        assert refused.value.status_code == 404
        assert read(open_case, EPOCH_ONLY)["id"] == str(open_case.id)
        assert read(held, None)["id"] == str(held.id)


class TestTheBrief:
    def _long_calls(self, source_run):
        """Each call with a conversation past what the engine reads of it."""
        for execution in _executions(source_run):
            for at, text in enumerate(
                ["the opening words", "m" * TRANSCRIPT_CHARS, "it refunded twice"]
            ):
                CallTranscript.objects.create(
                    call_execution=execution.call_execution,
                    speaker_role="user" if at != 1 else "assistant",
                    content=text,
                    start_time_ms=at,
                )

    def test_a_full_sign_in_is_told_the_tools_and_reads_how_each_call_ended(
        self, mcp, key_client, both_failing
    ):
        self._long_calls(both_failing)
        source = str(both_failing.test_execution_id)

        read = mcp("get_epoch_coding_agent_brief", source_run_id=source)
        cli = key_client.get(
            f"{EPOCHS}/coding-agent-brief/", {"source_run_id": source}
        ).json()

        instructions = read["instructions"]
        assert "`submit_epoch_attempt`" in instructions
        assert "`get_epoch_attempt_verdict`" in instructions
        assert "A file you don't send stays as it is." in instructions
        assert "fagi" not in instructions and "npm" not in instructions
        # MCP shortens a text over 2,000 characters in an answer that is too large.
        assert len(instructions) < 2000
        assert {one["key"] for one in read["targets"]} == set(KEYS)
        for failure in read["failures"]:
            assert failure["transcript"][0] == "user: the opening words"
            assert "[middle left out]" in failure["transcript"]
            assert failure["transcript"][-1] == "user: it refunded twice"
        # The command line is told its commands, and reads what it read before.
        assert f"fagi epoch submit --run {source}" in cli["instructions"]
        for failure in cli["failures"]:
            assert failure["transcript"].startswith("user: the opening words\n")
            assert len(failure["transcript"]) == TRANSCRIPT_CHARS

    def test_a_github_agent_is_told_to_send_the_commit(
        self, mcp, auth_client, both_failing
    ):
        commit = "a" * 40
        payload = dict(both_failing.payload)
        payload["source"] = {**(payload.get("source") or {}), "commit_sha": commit}
        HostedHarnessJob.no_workspace_objects.filter(id=both_failing.id).update(
            payload=payload
        )

        with patch(
            "simulate.services.agent_fix_tree.listed_tree_size", return_value=None
        ):
            read = mcp(
                "get_epoch_coding_agent_brief",
                source_run_id=str(both_failing.test_execution_id),
            )
            left_out = _submit(auth_client, both_failing, base_commit="").json()
            moved = _submit(auth_client, both_failing, base_commit="b" * 40).json()

        assert f"`{commit}`" in read["instructions"]
        assert "`base_commit`" in read["instructions"]
        assert left_out["error"] == moved["error"] == "fix_base_commit_moved"
        assert left_out["message"].startswith(f"Send base_commit {commit}")
        assert moved["message"].startswith(f"This run ran commit {commit}.")

    def test_a_large_brief_names_every_target_and_fits_an_answer(
        self, mcp, both_failing
    ):
        """Three thousand paths and sixty long calls, in a script whose characters take
        three bytes each."""

        def failures(_run, _request, clip=str):
            said = "user: मेरा पैसा वापस करो " * 400
            return [
                CheckRecord(
                    scenario_key=f"case-{n}",
                    trial=0,
                    status="ok",
                    error="",
                    sub_goals={"refunded": False},
                    reasons={"refunded": "The agent never called refund. " * 40},
                    transcript=clip(f"{said}\nassistant: call {n} ended here"),
                )
                for n in range(60)
            ]

        paths = [f"services/agent/tools/module_{n:05}/handler.py" for n in range(3000)]
        with (
            patch("simulate.selectors.agent_fix_outside.source_failures", failures),
            patch(
                "simulate.selectors.agent_fix_outside._source_archive_file_paths",
                return_value=paths,
            ),
        ):
            read = mcp(
                "get_epoch_coding_agent_brief",
                source_run_id=str(both_failing.test_execution_id),
            )

        assert "_mcp" not in read
        assert _size(read) < 50 * 1024
        assert {one["key"] for one in read["targets"]} == set(KEYS)
        shown = read["failures"]
        assert len(shown) >= 20
        assert len(shown) + read["failures_left_out"] == 60
        for n, failure in enumerate(shown):
            assert failure["transcript"][-1] == f"assistant: call {n} ended here"
        assert read["files"] == paths[: len(read["files"])]
        assert len(read["files"]) + read["files_left_out"] == 3000


class TestTheList:
    def test_a_default_page_is_short_and_names_no_held_back_case(
        self, mcp, auth_client, source_run
    ):
        for _ in range(25):
            _fix_run(source_run, state=State.NO_IMPROVEMENT)
        won = _attempt(source_run, 1, held=[HELD], state=State.READY)
        winner = AgentFixCandidate.no_workspace_objects.create(
            fix_run=won,
            attempt=1,
            agent_version_id=won.base_agent_version_id,
            patch_object_key="k",
            outcome=AgentFixCandidate.Outcome.WINNER,
            pull_request_url="https://github.com/acme/agent/pull/7",
        )
        AgentFixRun.no_workspace_objects.filter(id=won.id).update(
            report={
                "ending": "ready",
                "summary": "",
                "winner_candidate_id": str(winner.id),
            }
        )

        page = mcp("list_epochs", environment_id=str(source_run.environment_id))
        web = auth_client.get(
            f"{EPOCHS}/", {"environment_id": str(source_run.environment_id)}
        ).json()

        assert (page["count"], len(page["results"])) == (26, 25)
        assert page["next_arguments"]["page"] == 2
        assert _size(page) < 25 * 1024 < _size(web)
        assert HELD not in json.dumps(page, default=str)
        [row] = [one for one in page["results"] if one["id"] == str(won.id)]
        assert row["state"] == "ready"
        assert row["winner_candidate_id"] == str(winner.id)
        assert row["pull_request_url"] == "https://github.com/acme/agent/pull/7"
        assert row["target_count"] == 1
        assert [one["id"] for one in web["results"]] == [
            one["id"] for one in page["results"]
        ]
        assert {"environments", "environment_counts"} <= set(web)
        assert "candidates" in web["results"][0]


class TestShipping:
    @pytest.fixture
    def candidate(self, source_run):
        fix_run = _fix_run(source_run, state=State.NO_IMPROVEMENT)
        return AgentFixCandidate.no_workspace_objects.create(
            fix_run=fix_run,
            attempt=1,
            agent_version_id=fix_run.base_agent_version_id,
            patch_object_key="k",
            changed_files=[["agent.py", 900, 2]],
        )

    @pytest.mark.parametrize(
        ("tool", "route", "service"),
        [
            ("make_epoch_candidate_default", "make-default", "make_candidate_default"),
            ("open_epoch_candidate_pull_request", "pull-request", "open_pull_request"),
        ],
    )
    def test_an_agent_is_never_asked_for_a_reason(
        self, mcp, auth_client, candidate, tool, route, service
    ):
        from simulate.services.hosted_harness import HostedHarnessError

        asks = HostedHarnessError(
            "fix_override_reason_required", "give the reason", status_code=422
        )
        ids = {"id": str(candidate.fix_run_id), "candidate_id": str(candidate.id)}
        with patch(f"simulate.views.agent_fix.{service}", side_effect=asks):
            with pytest.raises(APIExecutionError) as refused:
                mcp(tool, **ids)
            web = auth_client.post(
                f"{EPOCHS}/{ids['id']}/candidates/{ids['candidate_id']}/{route}/",
                {},
                format="json",
            )

        assert refused.value.status_code == 403
        assert refused.value.data["error"] == "fix_override_needs_person"
        assert (web.status_code, web.json()["error"]) == (
            422,
            "fix_override_reason_required",
        )

    def test_a_patch_is_whole_or_refused_never_cut(self, mcp, auth_client, candidate):
        ids = {"id": str(candidate.fix_run_id), "candidate_id": str(candidate.id)}
        small, large = b"+line\n" * 5_000, b"+line\n" * 15_000
        body = "simulate.views.agent_fix.agent_fix_engine.verified_candidate_patch"

        with patch(body, return_value=small):
            whole = mcp("get_epoch_candidate_patch", **ids)
        with patch(body, return_value=large):
            with pytest.raises(APIExecutionError) as refused:
                mcp("get_epoch_candidate_patch", **ids)
            web = auth_client.get(
                f"{EPOCHS}/{ids['id']}/candidates/{ids['candidate_id']}/patch/"
            )

        assert whole == small.decode()
        assert refused.value.status_code == 413
        assert refused.value.data["error"] == "fix_patch_too_large"
        assert "agent.py: 900 lines added, 2 removed." in str(refused.value)
        assert web.content == large


class TestDebugFailures:
    def _finding(self, n, cluster):
        return {
            "id": str(uuid4()),
            "kind": "wrong_action",
            "statement": f"refunded twice in call {n}",
            "recovery": None,
            "category": None,
            "group_label": None,
            "fix_layer": "prompt",
            "confidence": "high",
            "goal": "refunded",
            "cluster": cluster,
            "evidence": [
                {
                    "evidence_id": f"e{one}",
                    "call_execution_id": str(uuid4()),
                    "excerpt": f"start {'x' * 3000} the end",
                }
                for one in range(4)
            ],
        }

    def test_an_agent_reads_every_way_and_a_few_findings_of_each(
        self, mcp, auth_client, source_run
    ):
        clusters = [
            {"id": str(uuid4()), "cluster_id": "S-1", "title": "a", "error_type": "x"}
            for _ in range(2)
        ]
        state = {
            "status": "completed",
            "goals": [{"goal": "refunded", "ways": [{"id": clusters[0]["id"]}]}],
            "findings": [
                *(self._finding(n, clusters[n % 2]) for n in range(40)),
                self._finding(40, None),
            ],
        }
        run = str(source_run.test_execution_id)
        with patch("simulate.views.debug_analysis.debug_analysis_state") as read:
            read.return_value = state
            answer = mcp("get_debug_failures", test_execution_id=run)
            web = auth_client.get(
                f"/simulate/test-executions/{run}/debug-analysis/"
            ).json()

        assert web == state
        assert answer["goals"] == state["goals"]
        assert answer["finding_count"] == 41
        assert [one["cluster_id"] for one in answer["findings"]] == [
            *[one["id"] for one in clusters] * 3,
            None,
        ]
        assert "_mcp" not in answer
        for finding in answer["findings"]:
            assert len(finding["evidence"]) == epoch_agent_answers.EXCERPTS_PER_FINDING
            for one in finding["evidence"]:
                assert one["excerpt"].startswith("start ")
                assert one["excerpt"].endswith(" the end")
                assert len(one["excerpt"]) == epoch_agent_answers.EXCERPT_CHARS

    def test_a_run_that_broke_many_ways_names_an_example_of_each(self, mcp, source_run):
        clusters = [
            {
                "id": str(uuid4()),
                "cluster_id": f"S-{n}",
                "title": "a",
                "error_type": "x",
            }
            for n in range(20)
        ]
        state = {
            "status": "completed",
            "goals": [],
            "findings": [
                *(self._finding(n, clusters[n // 5]) for n in range(100)),
                *(self._finding(n, None) for n in range(100, 140)),
            ],
        }
        with patch(
            "simulate.views.debug_analysis.debug_analysis_state", return_value=state
        ):
            answer = mcp(
                "get_debug_failures",
                test_execution_id=str(source_run.test_execution_id),
            )

        assert "_mcp" not in answer
        assert _size(answer) < 40 * 1024
        assert answer["finding_count"] == 140
        named = {one["cluster_id"] for one in answer["findings"]}
        assert {one["id"] for one in clusters} <= named

    @pytest.mark.parametrize("total", [300, 1000])
    def test_a_large_run_names_every_goal_and_way(
        self, mcp, auth_client, source_run, total
    ):
        """Each call is named under its goal and under its way."""
        calls = [str(uuid4()) for _ in range(total)]
        goals = [
            {
                "goal": f"goal_{n}",
                "broken_call_ids": calls[n::3],
                "ways": [
                    {"id": f"{n}-{way}", "title": "t" * 60, "call_ids": hit}
                    for way in range(4)
                    if (hit := calls[n::3][way::4])
                ],
                "unexplained_call_ids": [],
            }
            for n in range(6)
        ]
        one_offs = [
            {"id": str(uuid4()), "title": "o" * 60, "call_ids": [one]}
            for one in calls[: total // 4]
        ]
        state = {
            "status": "completed",
            "goals": goals,
            "one_offs": one_offs,
            "eval_disagreements": [],
            "findings": [self._finding(n, None) for n in range(total // 4)],
        }
        run = str(source_run.test_execution_id)
        with patch(
            "simulate.views.debug_analysis.debug_analysis_state", return_value=state
        ):
            answer = mcp("get_debug_failures", test_execution_id=run)
            web = auth_client.get(
                f"/simulate/test-executions/{run}/debug-analysis/"
            ).json()

        assert web == state
        assert "_mcp" not in answer
        assert _size(answer) < 60 * 1024
        assert [one["goal"] for one in answer["goals"]] == [
            one["goal"] for one in goals
        ]
        for shown, whole in zip(answer["goals"], goals, strict=True):
            assert shown["broken_call_count"] == len(whole["broken_call_ids"])
            assert shown["broken_call_ids"][0] == whole["broken_call_ids"][0]
            assert [(one["id"], one["call_count"]) for one in shown["ways"]] == [
                (one["id"], len(one["call_ids"])) for one in whole["ways"]
            ]
        assert answer["one_offs"]
        left_out = answer.get("one_offs_left_out", 0)
        assert len(answer["one_offs"]) + left_out == len(one_offs)


class TestWhoReads:
    """Each read as the caller's role and workspace have it: a viewer of the workspace
    reads what an owner does, and nobody reads another workspace's."""

    @pytest.fixture
    def reads(self, environment, project, both_failing):
        source = str(uuid4())
        found = {source: _personal(source)}
        made = _import(environment, _issue(project), [source], status="drafted")
        made.cases.update(parts={})
        job = _job(environment, made)
        fix_run = _fix_run(both_failing, state=State.NO_IMPROVEMENT)
        ids = {"id": str(environment.id), "import_id": str(made.id)}
        run = str(both_failing.test_execution_id)
        with _observe(found):
            yield [
                ("list_epochs", {"environment_id": str(environment.id)}),
                ("get_epoch", {"id": str(fix_run.id)}),
                ("get_epoch_coding_agent_brief", {"source_run_id": run}),
                ("get_evidence_import", ids),
                ("list_evidence_imports", {"id": str(environment.id)}),
                (CASE_TOOL, {**ids, "case_id": str(made.cases.get().id)}),
                ("get_issue_epoch", {"id": str(job.id)}),
                ("get_debug_failures", {"test_execution_id": run}),
            ]

    def _viewer(self, user, workspace):
        """A viewer whose only workspace is ``workspace``."""
        person = _make_workspace_user(
            user.organization,
            workspace,
            org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
            org_level=Level.VIEWER,
            ws_role=OrganizationRoles.WORKSPACE_VIEWER,
            ws_level=Level.WORKSPACE_VIEWER,
            prefix="reader",
        )
        return MCPRequestContext(person, user.organization, workspace)

    def _read(self, context, tool, arguments):
        tool = registry.get(tool) if isinstance(tool, str) else tool
        return EXECUTOR.execute_sync(tool, arguments, context)

    def test_a_viewer_reads_what_an_owner_reads(self, user, workspace, reads):
        owner = MCPRequestContext(user, user.organization, workspace)
        viewer = self._viewer(user, workspace)

        for tool, arguments in reads:
            shown = self._read(viewer, tool, arguments)
            assert shown == self._read(owner, tool, arguments), tool
            text = json.dumps(shown, default=str)
            assert EMAIL not in text and CARD not in text

    def test_another_workspace_reads_none_of_it(self, user, reads):
        other = Workspace.objects.create(
            name="Other",
            organization=user.organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        contexts = (
            MCPRequestContext(user, user.organization, other),
            self._viewer(user, other),
        )

        for context in contexts:
            for tool, arguments in reads:
                with pytest.raises(APIExecutionError) as refused:
                    self._read(context, tool, arguments)
                assert refused.value.status_code == 404, tool
