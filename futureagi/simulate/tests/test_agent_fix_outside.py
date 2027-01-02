"""Outside attempts: a fix a person's own coding agent submits, which an Epoch verifies
without a model call. The brief, the refusals at submit, the attempts' lineage and budget
hold, the two refusals that stop an engine template from before verify mode, the verdict,
and the Epoch read that names a held-back case to a person's signed-in session only."""

import io
import json
import math
import os
import tarfile
from contextlib import ExitStack, nullcontext
from dataclasses import replace
from datetime import UTC, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import pytest
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import resolve
from django.utils import timezone
from rest_framework.parsers import MultiPartParser
from rest_framework.test import APIClient

from accounts.models import Organization, OrgApiKey
from conftest import WorkspaceAwareAPIClient
from mcp_server.api_executor import (
    APIExecutionError,
    DjangoAPIExecutor,
    MCPRequestContext,
)
from mcp_server.generated_registry import registry
from model_hub.models.ai_model import AIModel
from simulate.authentication import CODING_AGENT_ROUTES
from simulate.held_back_metadata import FULL_SCOPE_READ_AT, HELD_BACK_METADATA_KEY
from simulate.models import (
    AgentDefinition,
    AgentFixCandidate,
    AgentFixEvalTopUp,
    AgentFixIssueJob,
    AgentFixRun,
    AgentVersion,
    CallExecution,
    CodeArchive,
    EvidenceImport,
    EvidenceImportCase,
    HarnessSuiteMember,
    HostedHarnessJob,
    HostedHarnessScenario,
    HostedHarnessStageOutput,
)
from simulate.models.harness_versioning import (
    HarnessLockedVersion,
    HarnessLockedVersionMember,
)
from simulate.pydantic_schemas.agent_fix import (
    EngineReport,
    EvalGrading,
    EvalReview,
    FixRequest,
    LaunchDefaults,
    LaunchEnvironment,
    LaunchLimits,
    LaunchOptions,
    LaunchScenario,
    LaunchSourceRun,
    LaunchSuggested,
    Surface,
)
from simulate.selectors import agent_fix as fix_selectors
from simulate.selectors.agent_fix import (
    VERDICT_TIERS,
    base_commit,
    fix_lineage,
    graded_check_runs,
    launch_options,
    org_epoch_quota_usage,
    outside_attempt_hold_usd,
    split_held_back,
    with_spend,
)
from simulate.selectors.agent_fix_outside import (
    HELD_BACK_RULE,
    _archive_file_paths,
    _org_epoch_quota_usage_fast,
    _source_archive_cache_key,
    attempts_used,
    coding_agent_brief,
    hidden_launch_options,
    outside_attempt_request,
    readable_cases,
)
from simulate.selectors.agent_fix_wording import FixNames
from simulate.selectors.held_back import (
    CODING_AGENT_TOOL_GROUPS,
    held_back,
    verify_result,
)
from simulate.serializers.agent_fix import AgentFixCodingAgentAttemptSerializer
from simulate.services import agent_fix_engine as engine
from simulate.services import agent_fix_github
from simulate.services.agent_fix_engine import archive_files, store_outside_trees
from simulate.services.agent_fix_outside import submit_outside_attempt
from simulate.services.agent_fix_runs import close_fix_run, refuse_outside_the_epoch
from simulate.services.agent_setup import store_agent
from simulate.services.agent_versions import set_production
from simulate.services.evidence_drafts import scenario_key_for
from simulate.services.evidence_import import (
    ImportSettings,
    TranscriptInput,
    create_evidence_import,
    create_transcript_import,
    discard_evidence_import,
)
from simulate.services.harness_run_evals import EVAL_QUEUE_STAMP_WINDOW
from simulate.services.harness_verify import ensure_held_back, start_verify
from simulate.services.harness_versioning.versions import record_authoring
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.test_executor import TestExecutor
from simulate.tests.harness_validation import settle_validations
from simulate.tests.test_agent_fix_api import ENGINE_MODEL, _armed, _engine
from simulate.tests.test_agent_fix_api import (  # noqa: F401 - fixture
    browser_client as browser_client,
)
from simulate.tests.test_agent_fix_services import (
    KEYS,
    _candidate,
    _check,
    _complete_check,
    _degraded,
    _executions,
    _finished_and_sealed,
    _fix_run,
    _locked_version,
    _receipts,
    _run,
    _runtime,
    _tree,
)
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - fixtures
    any_suite_may_launch as any_suite_may_launch,
)
from simulate.tests.test_agent_fix_services import environment as environment
from simulate.tests.test_agent_fix_services import source_run as source_run
from simulate.tests.test_agent_fix_services import temporal as temporal
from simulate.tests.test_agent_fix_services import versioning_on as versioning_on
from simulate.tests.test_agent_overview_api import _environment as _agent_environment
from simulate.tests.test_agent_setup_service import source_agent
from simulate.tests.test_agent_versions_api import AGENTS, NUDGE
from simulate.tests.test_coding_agent_key import _job as _key_job
from simulate.tests.test_coding_agent_key import _versioned
from simulate.tests.test_harness_affected_scenarios import _proved_on
from simulate.tests.test_harness_agent_source_api import _archive
from simulate.tests.test_harness_agent_versions import (
    _environment,
    _passing,
    _preflight,
)
from simulate.tests.test_harness_amend_archive import NAMES
from simulate.tests.test_harness_connected_versions import (
    Trigger,
    _built_from,
    _completed,
    _connect,
    _following,
)
from simulate.tests.test_harness_environment_regrade import _mapped_eval
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from simulate.tests.test_harness_versioning_picks import _second_agent
from simulate.tests.test_harness_versioning_record import _authoring
from simulate.utils.test_execution_utils import accrue_run_eval_cost
from simulate.utils.verdicts import top_up_payer
from tracer.models.project import Project
from tracer.models.trace_error_analysis import TraceErrorGroup
from tracer.selectors.observe_evidence import SourceEvidence, Turn

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("dollar_credit_client")]

EPOCHS = "/simulate/api/agent-fix-runs"
BASE = {"agent.py": b"PROMPT = ''\n", "prompts/system.md": b"be kind\n"}
FIXED = {**BASE, "agent.py": b"PROMPT = 'refund first'\n"}
State = AgentFixRun.State
HELD, SEEN = KEYS


@pytest.fixture(autouse=True)
def entitled():
    with (
        patch("simulate.views.agent_fix.check_ee_feature"),
        patch("mcp_server.usage_helpers.check_ee_feature"),
    ):
        yield


@pytest.fixture(autouse=True)
def turned_on(settings):
    settings.AGENT_FIX_OUTSIDE_ATTEMPTS_ENABLED = True
    settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION = "0.05"
    settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL = "0.02"


@pytest.fixture(autouse=True)
def base_source():
    """The agent's files as the run ran them."""
    with patch("simulate.services.agent_fix_agents.HostedSourceAcquirer") as acquirer:
        acquirer.return_value.acquire.return_value = (_tree(BASE), "")
        yield acquirer


@pytest.fixture
def both_failing(source_run):
    _receipts(source_run, {HELD: {"refunded": False}, SEEN: {"greeted": False}})
    return source_run


@pytest.fixture
def key_client(user, workspace):
    """An API key, as the `fagi` CLI sends it."""
    key = OrgApiKey.no_workspace_objects.create(
        name="cli",
        organization=user.organization,
        workspace=workspace,
        type="user",
        user=user,
    )
    client = WorkspaceAwareAPIClient()
    client.set_workspace(workspace)
    client.defaults["HTTP_X_API_KEY"] = key.api_key
    client.defaults["HTTP_X_SECRET_KEY"] = key.secret_key
    yield client
    client.stop_workspace_injection()


def _submit(client, source_run, files=FIXED, **fields):
    data = {
        "source_run_id": str(source_run.test_execution_id),
        "summary": "refund before closing",
        "base_commit": base_commit(source_run),
        "tree": SimpleUploadedFile("tree.tar.gz", _tree(files)),
        **fields,
    }
    return client.post(
        f"{EPOCHS}/coding-agent-attempts/", data=data, format="multipart"
    )


def _attempt(source_run, number, *, previous=None, state=State.NO_IMPROVEMENT, held=()):
    """An outside attempt made without the route: targets both cases, ``held`` held back."""
    fix_run = _fix_run(source_run, state=state, attempt_of=previous)
    AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
        request={
            **fix_run.request,
            "target_scenario_keys": KEYS,
            "held_back_scenario_keys": list(held),
            "outside_candidate": {"summary": f"attempt {number}", "number": number},
        }
    )
    fix_run.refresh_from_db()
    return fix_run


def _running(fix_run):
    AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
        state=State.RUNNING, started_at=timezone.now()
    )
    fix_run.refresh_from_db()
    return fix_run


def _add(fix_run, files=FIXED, attempt=1):
    """The engine's candidate upload, in verify mode."""
    with ExitStack() as stack:
        for one in _passing():
            stack.enter_context(one)
        return engine.add_candidate(
            fix_run, attempt=attempt, summary="refund first", tree=_tree(files)
        )[0]


def _finished(fix_run, label, *, state="completed", key=None):
    run = _run(fix_run.environment, keys=[KEYS[0]], key=key or label, fix_run=fix_run)
    if state == "completed":
        _complete_check(run)
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
        fix_label=label, state=state
    )
    run.refresh_from_db()
    return run


class _Configs(list):
    """Evals as runnable_eval_configs answers them: a query the grading orders."""

    def order_by(self, *_fields):
        return self


def _grade(fix_run, winner_id, *, evals=("relevance",), queued=1, lands=True):
    """A winner's grading, run to its commit, with the queue faked: ``queued`` calls
    stamped, and the eval entries still on the calls once it commits unless the dispatch
    failed (``lands`` false), which puts each call back. Returns the executions queued."""
    configs = _Configs(SimpleNamespace(id=name) for name in evals)
    sent = []

    def queue(
        execution, chosen, *, keep_replaced, bill_to=None, expected_revisions=None
    ):
        # A fix's own check is a machine regrade: it never keeps a replaced answer.
        assert keep_replaced is False
        sent.append(execution.id)
        if queued and lands:
            CallExecution.objects.filter(test_execution=execution).update(
                eval_outputs={one.id: {"status": "pending"} for one in chosen}
            )
        return {one.id: {"queued": queued, "skipped_existing": 0} for one in chosen}

    with (
        patch.object(engine, "runnable_eval_configs", return_value=configs),
        patch.object(engine, "queue_evals_for_finished_calls", side_effect=queue),
        TestCase.captureOnCommitCallbacks(execute=True),
    ):
        engine._grade_winner(fix_run, winner_id)
    return sent


def _scenario_name(source_run, key):
    return (
        _executions(source_run)
        .get(source_scenario__scenario_key=key)
        .source_scenario.name
    )


def _read_name(fix_run, key):
    """The name an Epoch's reads give the scenario (its inventory's), blank for none."""
    return FixNames(fix_run).scenarios.get(key, "")


class TestSettingOff:
    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("get", "coding-agent-brief/?source_run_id={run}"),
            ("post", "coding-agent-attempts/"),
            ("get", "{fix}/verdict/"),
        ],
        ids=["brief", "submit", "verdict"],
    )
    def test_the_routes_answer_not_found(
        self, settings, auth_client, source_run, method, path
    ):
        settings.AGENT_FIX_OUTSIDE_ATTEMPTS_ENABLED = False
        fix_run = _attempt(source_run, 1)
        url = f"{EPOCHS}/" + path.format(
            run=source_run.test_execution_id, fix=fix_run.id
        )

        response = (
            _submit(auth_client, source_run)
            if method == "post"
            else auth_client.get(url)
        )

        assert (response.status_code, response.json()["error"]) == (404, "not_found")
        assert AgentFixRun.no_workspace_objects.count() == 1

    @pytest.mark.parametrize(
        ("method", "path"),
        [("get", "coding-agent-brief/"), ("post", "coding-agent-attempts/")],
        ids=["brief", "submit"],
    )
    def test_a_request_they_would_refuse_still_answers_not_found(
        self, settings, auth_client, method, path
    ):
        """Off, the routes are not there for any request: one with no run, or no tree,
        reads as not found, never as a request the route would check."""
        settings.AGENT_FIX_OUTSIDE_ATTEMPTS_ENABLED = False

        response = getattr(auth_client, method)(f"{EPOCHS}/{path}")

        assert (response.status_code, response.json()["error"]) == (404, "not_found")


class TestSubmit:
    def test_the_first_attempt_verifies_the_tree_on_every_failing_case(
        self, auth_client, source_run, storage
    ):
        response = _submit(auth_client, source_run)

        assert response.status_code == 201, response.content
        fix_run = AgentFixRun.no_workspace_objects.get(id=response.json()["id"])
        request = FixRequest.model_validate(fix_run.request)
        assert fix_run.attempt_of_id is None
        assert request.outside_candidate.model_dump() == {
            "summary": "refund before closing",
            "number": 1,
            "reader": None,
            "changed_files": [{"path": "agent.py", "added": 1, "removed": 1}],
        }
        assert (request.target_scenario_keys, request.protected_scenario_keys) == (
            [HELD],
            [SEEN],
        )
        assert set(request.surfaces) == {Surface.PROMPT, Surface.TOOLS}
        # The engine reads the base the tree was checked on, and the tree as sent.
        stored = engine.submitted_archive(fix_run)
        assert engine.archive_files(stored) == FIXED
        assert engine.archive_files(engine.source_archive(fix_run)) == BASE

    def test_a_submitted_tree_cannot_retarget_a_link(
        self, auth_client, source_run, base_source
    ):
        base_source.return_value.acquire.return_value = (
            _tree(BASE, links={"alias": "agent.py"}),
            "",
        )
        tree = _tree(FIXED, links={"alias": "prompts/system.md"})
        response = _submit(
            auth_client, source_run, tree=SimpleUploadedFile("tree.tar.gz", tree)
        )

        assert (response.status_code, response.json()["error"]) == (
            400,
            "fix_tree_invalid",
        )
        assert not AgentFixRun.no_workspace_objects.exists()

    def test_the_default_budget_is_the_attempt_s_own_hold_with_room(
        self, auth_client, source_run
    ):
        response = _submit(auth_client, source_run)

        fix_run = AgentFixRun.no_workspace_objects.get(id=response.json()["id"])
        request = FixRequest.model_validate(fix_run.request)
        hold = outside_attempt_hold_usd(source_run, request, None)
        # Two scenarios, one searched target, no eval: a 0.10 screen, then 0.30 each
        # for the final check, its must-pass re-runs and the baseline. A run that costs
        # more than its estimate holds what it costs: a quarter more is room for that.
        assert hold == Decimal("1.00")
        assert response.json()["request"]["budget_credits"] == math.ceil(
            hold * Decimal("1.25")
        )
        # The submit route's docs state the same default.
        budget = AgentFixCodingAgentAttemptSerializer().fields["budget_credits"]
        assert (
            "Left out, the attempt's hold × 1.25, capped at $500." in budget.help_text
        )

    def test_an_attempt_too_large_for_an_epoch_is_refused_not_cut_short(
        self, auth_client, source_run
    ):
        # $501 of holds is 50,100 credits, past the 50,000 an Epoch may use.
        with patch(
            "simulate.selectors.agent_fix_outside.outside_attempt_hold_usd",
            return_value=Decimal("501"),
        ):
            response = _submit(auth_client, source_run)
            brief = auth_client.get(
                f"{EPOCHS}/coding-agent-brief/",
                {"source_run_id": str(source_run.test_execution_id)},
            ).json()

        assert (response.status_code, response.json()["error"]) == (
            422,
            "fix_attempt_too_large",
        )
        assert "501 credits" in response.json()["message"]
        assert brief["blocked"]["code"] == "fix_attempt_too_large"
        assert not AgentFixRun.no_workspace_objects.exists()

    def test_a_hold_an_epoch_can_take_is_not_refused_for_its_room(
        self, auth_client, source_run
    ):
        # $401 of holds is 40,100 credits: an Epoch can hold it, though the room on top
        # (50,125) is more than the 50,000 it may use. The default stops at that limit.
        with patch(
            "simulate.selectors.agent_fix_outside.outside_attempt_hold_usd",
            return_value=Decimal("401"),
        ):
            brief = auth_client.get(
                f"{EPOCHS}/coding-agent-brief/",
                {"source_run_id": str(source_run.test_execution_id)},
            ).json()
            response = _submit(auth_client, source_run)

        assert brief["blocked"] is None
        assert response.status_code == 201, response.content
        assert response.json()["request"]["budget_credits"] == 500

    def test_a_summary_may_be_left_out(self, auth_client, source_run):
        response = auth_client.post(
            f"{EPOCHS}/coding-agent-attempts/",
            {
                "source_run_id": str(source_run.test_execution_id),
                "base_commit": base_commit(source_run),
                "tree": SimpleUploadedFile("tree.tar.gz", _tree(FIXED)),
            },
            format="multipart",
        )

        assert response.status_code == 201, response.content
        assert response.json()["request"]["outside_candidate"] == {
            "summary": "",
            "number": 1,
            "changed_files": [{"path": "agent.py", "added": 1, "removed": 1}],
        }

    def test_a_change_already_checked_is_refused_without_using_an_attempt(
        self, auth_client, source_run, temporal
    ):
        first = _submit(auth_client, source_run)
        assert first.status_code == 201, first.content
        close_fix_run(first.json()["id"], State.NO_IMPROVEMENT)

        again = _submit(auth_client, source_run)
        changed = {**FIXED, "agent.py": FIXED["agent.py"] + b" "}
        brief = auth_client.get(
            f"{EPOCHS}/coding-agent-brief/",
            {"source_run_id": str(source_run.test_execution_id)},
        ).json()
        one_byte = _submit(auth_client, source_run, changed)

        assert (again.status_code, again.json()["error"]) == (
            409,
            "fix_outside_tree_checked",
        )
        assert again.json()["message"] == (
            "This exact change was already checked as attempt 1. Change something,"
            " then submit again."
        )
        assert brief["attempts"]["used"] == 1
        assert one_byte.status_code == 201, one_byte.content
        assert one_byte.json()["request"]["outside_candidate"]["number"] == 2

    def test_a_twin_sent_while_its_first_is_checked_is_told_an_epoch_runs(
        self, auth_client, source_run
    ):
        """Two sends of one tree at once: the second passed the refusals before the run's
        lock while the first was not stored yet. Under the lock it reads the first as the
        Epoch in progress, not as a change already checked."""
        first = _submit(auth_client, source_run)
        assert first.status_code == 201, first.content

        # The second's checks before the lock ran before the first was stored.
        with patch(
            "simulate.services.agent_fix_outside.launch_blocker", return_value=None
        ):
            again = _submit(auth_client, source_run)

        assert (again.status_code, again.json()["error"]) == (409, "fix_run_active")
        assert AgentFixRun.no_workspace_objects.count() == 1

    def test_a_change_whose_attempt_failed_unchecked_may_be_sent_again(
        self, auth_client, source_run
    ):
        first = _submit(auth_client, source_run)
        close_fix_run(
            first.json()["id"],
            State.FAILED,
            failure={"code": "fix_engine_failed", "message": "the engine stopped"},
        )

        again = _submit(auth_client, source_run)

        assert again.status_code == 201, again.content

    @pytest.mark.parametrize(
        "state",
        [
            State.FAILED,
            State.NOT_REPRODUCED,
            State.OUT_OF_BUDGET,
            State.OUT_OF_TIME,
            State.STOPPED,
            State.TOO_FEW_CASES,
        ],
    )
    def test_an_attempt_that_ended_before_a_verdict_does_not_count(
        self, auth_client, source_run, state
    ):
        """Whatever ended it, a person's own Stop included: no verdict on the change told
        the coding agent nothing, so the brief, the verdict and the Epoch read say it does
        not count, and the same tree is checked again as the same attempt."""
        first = _submit(auth_client, source_run)
        assert first.status_code == 201, first.content
        close_fix_run(
            first.json()["id"],
            state,
            failure={"code": "fix_engine_failed", "message": "x"}
            if state == State.FAILED
            else None,
        )

        brief = auth_client.get(
            f"{EPOCHS}/coding-agent-brief/",
            {"source_run_id": str(source_run.test_execution_id)},
        ).json()
        verdict = auth_client.get(f"{EPOCHS}/{first.json()['id']}/verdict/").json()
        read = auth_client.get(f"{EPOCHS}/{first.json()['id']}/").json()
        again = _submit(auth_client, source_run)

        assert brief["attempts"]["used"] == 0
        assert (verdict["counted"], read["counted"]) == (False, False)
        assert again.status_code == 201, again.content
        assert again.json()["request"]["outside_candidate"]["number"] == 1

    @pytest.mark.parametrize("how", ["checking", "static-refusal", "verdict"])
    def test_an_attempt_checking_or_with_a_verdict_counts(
        self, auth_client, source_run, how
    ):
        """Still being checked, it may get a verdict, so it holds its attempt: two
        submissions at once never pass the cap. A static refusal is the static check's
        verdict; a stop after a verdict on the change still counts. A still-checking
        attempt is refused as an Epoch in progress; once it has a verdict, the same tree
        is refused as already checked."""
        first = _submit(auth_client, source_run)
        attempt = AgentFixRun.no_workspace_objects.get(id=first.json()["id"])
        if how == "static-refusal":
            close_fix_run(attempt.id, State.NO_IMPROVEMENT)
        elif how == "verdict":
            AgentFixCandidate.no_workspace_objects.create(
                fix_run=attempt,
                attempt=1,
                agent_version_id=attempt.base_agent_version_id,
                patch_object_key="k",
                verdict={"accepted": False, "reason": "", "must_pass_regressions": []},
            )
            close_fix_run(attempt.id, State.STOPPED)

        brief = auth_client.get(
            f"{EPOCHS}/coding-agent-brief/",
            {"source_run_id": str(source_run.test_execution_id)},
        ).json()
        verdict = auth_client.get(f"{EPOCHS}/{attempt.id}/verdict/").json()
        again = _submit(auth_client, source_run)

        assert brief["attempts"]["used"] == 1
        assert verdict["counted"] is True
        assert (again.status_code, again.json()["error"]) == (
            409,
            "fix_run_active" if how == "checking" else "fix_outside_tree_checked",
        )

    def test_an_engine_epoch_reads_as_no_attempt(self, auth_client, source_run):
        fix_run = _fix_run(source_run, state=State.FAILED)

        read = auth_client.get(f"{EPOCHS}/{fix_run.id}/").json()

        assert read["counted"] is None

    def test_a_given_budget_is_kept(self, auth_client, source_run):
        response = _submit(auth_client, source_run, budget_credits=9)

        assert response.json()["request"]["budget_credits"] == 9

    @pytest.mark.parametrize(
        ("hold", "given", "code"),
        [
            # The fixture's $1.00 hold is 100 credits: 99 would refuse its own runs.
            (Decimal("5"), 4, "fix_budget_below_hold"),
            # $501 of holds is past the 50,000 credits an Epoch may use, whatever is given.
            (Decimal("501"), 500, "fix_attempt_too_large"),
        ],
        ids=["below-the-hold", "past-the-limit"],
    )
    def test_a_given_budget_is_held_to_what_the_attempt_needs(
        self, auth_client, source_run, hold, given, code
    ):
        with (
            patch(
                "simulate.selectors.agent_fix_outside.outside_attempt_hold_usd",
                return_value=hold,
            )
            if hold is not None
            else nullcontext()
        ):
            response = _submit(auth_client, source_run, budget_credits=given)

        assert (response.status_code, response.json()["error"]) == (422, code)
        assert not AgentFixRun.no_workspace_objects.exists()

    def test_the_trees_are_stored_before_the_run_is_locked(
        self, auth_client, source_run
    ):
        stored_at = []
        with CaptureQueriesContext(connection) as queries:
            real = store_outside_trees

            def store(*args, **kwargs):
                stored_at.append(len(queries.captured_queries))
                return real(*args, **kwargs)

            with patch(
                "simulate.services.agent_fix_outside.store_outside_trees",
                side_effect=store,
            ):
                response = _submit(auth_client, source_run)

        assert response.status_code == 201, response.content
        locked_at = next(
            index
            for index, one in enumerate(queries.captured_queries)
            if "FOR UPDATE" in one["sql"]
            and "simulate_hosted_harness_job" in one["sql"]
        )
        assert stored_at and stored_at[0] <= locked_at

    @pytest.mark.parametrize(
        ("files", "fields", "status", "code"),
        [
            (BASE, {}, 422, "fix_outside_tree_unchanged"),
            (
                {**FIXED, "prompts/system.md": b"never refund\n"},
                {"locked_paths": ["prompts/*"]},
                422,
                "fix_locked_path_changed",
            ),
            (
                {**FIXED, "big.bin": os.urandom(3 * 1024 * 1024)},
                {},
                413,
                "fix_patch_too_large",
            ),
            (
                {"agent.py": FIXED["agent.py"]},
                {"locked_paths": ["prompts/*"]},
                422,
                "fix_locked_path_changed",
            ),
            ({**FIXED, "../escape.py": b"x"}, {}, 400, "fix_tree_invalid"),
            ({**FIXED, "./a.py": b"x"}, {}, 400, "fix_tree_invalid"),
            ({**FIXED, "a//b.py": b"x"}, {}, 400, "fix_tree_invalid"),
            ({**FIXED, "a/./b.py": b"x"}, {}, 400, "fix_tree_invalid"),
            ({**FIXED, "a/b/": b"x"}, {}, 400, "fix_tree_invalid"),
            ({**FIXED, ".git/hooks/post": b"x"}, {}, 400, "fix_tree_invalid"),
            ({**FIXED, "src/.GIT/config": b"x"}, {}, 400, "fix_tree_invalid"),
            (
                {**FIXED, "__pycache__/agent.pyc": b"\0\1"},
                {},
                422,
                "fix_outside_tree_untracked",
            ),
            (
                {**FIXED, "notes.txt": b"caf\xe9\n"},
                {},
                422,
                "fix_outside_tree_encoding",
            ),
            (
                {**FIXED, ".gitattributes": b"# endings\n* text=auto eol=lf\n"},
                {},
                422,
                "fix_outside_tree_attributes",
            ),
            (
                {**FIXED, "prompts/.gitattributes": b"*.md filter=lfs\n"},
                {},
                422,
                "fix_outside_tree_attributes",
            ),
        ],
        ids=[
            "unchanged",
            "locked-path",
            "patch-size",
            "locked-file-deleted",
            "path-escapes",
            "dot-part",
            "doubled-slash",
            "inner-dot",
            "trailing-slash",
            "under-git",
            "under-git-any-case",
            "under-pycache",
            "not-utf8",
            "line-endings",
            "filter",
        ],
    )
    def test_a_tree_is_refused_before_any_sandbox(
        self, auth_client, source_run, temporal, files, fields, status, code
    ):
        response = _submit(auth_client, source_run, files, **fields)

        assert (response.status_code, response.json()["error"]) == (status, code)
        assert not AgentFixRun.no_workspace_objects.exists()
        temporal.start.assert_not_called()

    def test_an_unreadable_tree_is_refused(self, auth_client, source_run):
        response = auth_client.post(
            f"{EPOCHS}/coding-agent-attempts/",
            data={
                "source_run_id": str(source_run.test_execution_id),
                "tree": SimpleUploadedFile("tree.tar.gz", b"not a tarball"),
            },
            format="multipart",
        )

        assert (response.status_code, response.json()["error"]) == (
            400,
            "fix_tree_invalid",
        )

    def test_a_truncated_tree_is_refused_as_unreadable(self, auth_client, source_run):
        """A gzip cut off mid-stream raises EOFError, which is not a TarError."""
        body = _tree({**FIXED, "big.bin": os.urandom(200_000)})

        response = _submit(
            auth_client,
            source_run,
            tree=SimpleUploadedFile("tree.tar.gz", body[: len(body) // 2]),
        )

        assert (response.status_code, response.json()["error"]) == (
            400,
            "fix_tree_invalid",
        )
        assert not AgentFixRun.no_workspace_objects.exists()

    def test_a_tree_over_the_upload_limit_is_refused_before_it_is_read(
        self, auth_client, source_run, settings
    ):
        settings.AGENT_FIX_MAX_UPLOAD_BYTES = 1024 * 1024
        tree = _tree({**FIXED, "big.bin": os.urandom(1024 * 1024)})
        assert len(tree) > settings.AGENT_FIX_MAX_UPLOAD_BYTES

        with patch(
            "simulate.views.agent_fix.submit_outside_attempt",
            wraps=submit_outside_attempt,
        ) as submitted:
            response = _submit(
                auth_client,
                source_run,
                tree=SimpleUploadedFile("tree.tar.gz", tree),
            )

        assert (response.status_code, response.json()["error"]) == (
            413,
            "fix_tree_too_large",
        )
        assert response.json()["message"] == (
            "The tree is too large. An attempt takes a tree of at most 1 MB."
        )
        submitted.assert_not_called()

    def test_a_declared_length_over_the_upload_limit_is_refused_before_the_body_is_parsed(
        self, auth_client, source_run, settings
    ):
        settings.AGENT_FIX_MAX_UPLOAD_BYTES = 1024 * 1024
        tree = _tree({**FIXED, "big.bin": os.urandom(5 * 1024 * 1024 // 2)})
        assert len(tree) > 2 * settings.AGENT_FIX_MAX_UPLOAD_BYTES

        with patch.object(
            MultiPartParser, "parse", autospec=True, side_effect=MultiPartParser.parse
        ) as parsed:
            response = _submit(
                auth_client,
                source_run,
                tree=SimpleUploadedFile("tree.tar.gz", tree),
            )

        assert (response.status_code, response.json()["error"]) == (
            413,
            "fix_tree_too_large",
        )
        assert response.json()["message"] == (
            "The tree is too large. An attempt takes a tree of at most 1 MB."
        )
        parsed.assert_not_called()
        assert not AgentFixRun.no_workspace_objects.exists()

    @pytest.mark.parametrize("kind", [tarfile.REGTYPE, tarfile.DIRTYPE])
    def test_a_flood_of_empty_entries_is_refused_before_it_is_expanded(
        self, auth_client, source_run, settings, kind
    ):
        """A small gzip of many empty files or folders: reading stops at the limit."""
        settings.AGENT_FIX_MAX_TREE_FILES = 10
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w:gz") as archive:
            archive.addfile(tarfile.TarInfo("source/agent.py"), io.BytesIO())
            for n in range(5000):
                member = tarfile.TarInfo(f"source/e{n}")
                member.type = kind
                archive.addfile(member, io.BytesIO())
        read = tarfile.TarFile.next
        headers = []

        def counted(archive):
            headers.append(1)
            return read(archive)

        with patch.object(tarfile.TarFile, "next", counted):
            response = auth_client.post(
                f"{EPOCHS}/coding-agent-attempts/",
                data={
                    "source_run_id": str(source_run.test_execution_id),
                    "tree": SimpleUploadedFile("tree.tar.gz", out.getvalue()),
                },
                format="multipart",
            )

        assert (response.status_code, response.json()["error"]) == (
            413,
            "fix_tree_too_large",
        )
        assert len(headers) <= 2 * 10 + 2

    def test_a_tree_at_the_limit_with_its_folders_is_read(self, settings):
        settings.AGENT_FIX_MAX_TREE_FILES = 10
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w:gz") as archive:
            for n in range(10):
                folder = tarfile.TarInfo(f"source/d{n}")
                folder.type = tarfile.DIRTYPE
                archive.addfile(folder)
                archive.addfile(tarfile.TarInfo(f"source/d{n}/f.py"), io.BytesIO())

        assert len(engine.archive_files(out.getvalue())) == 10

    def test_a_file_name_that_is_not_utf8_is_refused(self, auth_client, source_run):
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w:gz", format=tarfile.GNU_FORMAT) as tar:
            # "café.py" in Latin-1: tarfile reads the name back with surrogate escapes.
            for name, data in {**FIXED, "caf\udce9.py": b"x = 1\n"}.items():
                member = tarfile.TarInfo(f"source/{name}")
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))

        response = auth_client.post(
            f"{EPOCHS}/coding-agent-attempts/",
            data={
                "source_run_id": str(source_run.test_execution_id),
                "base_commit": base_commit(source_run),
                "tree": SimpleUploadedFile("tree.tar.gz", out.getvalue()),
            },
            format="multipart",
        )

        assert (response.status_code, response.json()["error"]) == (
            400,
            "fix_tree_invalid",
        )

    def test_a_file_left_out_is_deleted(self, auth_client, source_run, storage):
        tree = {"agent.py": FIXED["agent.py"]}

        response = _submit(auth_client, source_run, tree)

        assert response.status_code == 201, response.content
        attempt = _running(
            AgentFixRun.no_workspace_objects.get(id=response.json()["id"])
        )
        candidate = _add(attempt, tree)
        patch_body = storage.objects[candidate.patch_object_key]
        assert b"deleted file mode" in patch_body
        assert b"prompts/system.md" in patch_body

    def test_a_candidate_that_deletes_a_locked_file_is_refused(self):
        with pytest.raises(HostedHarnessError) as refused:
            engine.candidate_patch(BASE, {"agent.py": FIXED["agent.py"]}, ["prompts/*"])

        assert refused.value.code == "fix_locked_path_changed"
        assert "prompts/system.md" in refused.value.message

    def test_new_files_are_allowed(self, auth_client, source_run):
        tree = {
            **FIXED,
            "refunds.py": b"x = 1\n",
            # Binary files go in the diff as they are; unsetting an attribute rewrites none.
            "logo.png": b"\x89PNG\0\xff",
            ".gitattributes": b"*.png -text binary\n",
        }

        response = _submit(auth_client, source_run, tree)

        assert response.status_code == 201, response.content

    def test_the_agent_s_own_attributes_left_as_they_are_are_accepted(
        self, auth_client, source_run, base_source
    ):
        attributes = {".gitattributes": b"* text=auto eol=lf\n*.bin filter=lfs\n"}
        base_source.return_value.acquire.return_value = (
            _tree({**BASE, **attributes}),
            "",
        )

        response = _submit(auth_client, source_run, {**FIXED, **attributes})

        assert response.status_code == 201, response.content

    def test_an_attempt_keeps_the_locks_before_it_and_may_add_more(
        self, auth_client, source_run
    ):
        first = _submit(auth_client, source_run, locked_paths=["prompts/*"])
        close_fix_run(first.json()["id"], State.NO_IMPROVEMENT)

        # Sent without the first attempt's lock, the second keeps it.
        unlocked = _submit(
            auth_client,
            source_run,
            {**FIXED, "prompts/system.md": b"never refund\n"},
            locked_paths=["tools.py"],
        )
        second = _submit(
            auth_client,
            source_run,
            {**FIXED, "agent.py": b"PROMPT = 'refund, then close'\n"},
            locked_paths=["tools.py"],
        )

        assert (unlocked.status_code, unlocked.json()["error"]) == (
            422,
            "fix_locked_path_changed",
        )
        assert second.status_code == 201, second.content
        assert second.json()["request"]["locked_paths"] == ["prompts/*", "tools.py"]
        close_fix_run(second.json()["id"], State.NO_IMPROVEMENT)
        brief = auth_client.get(
            f"{EPOCHS}/coding-agent-brief/",
            {"source_run_id": str(source_run.test_execution_id)},
        ).json()
        assert brief["locked_paths"] == ["prompts/*", "tools.py"]
        assert "`prompts/*`, `tools.py`" in brief["instructions"]

    @pytest.mark.parametrize("sent", ["b" * 40, ""], ids=["other-commit", "none"])
    def test_a_github_agent_s_moved_commit_is_refused(
        self, auth_client, source_run, sent
    ):
        payload = dict(source_run.payload)
        payload["source"] = {**(payload.get("source") or {}), "commit_sha": "a" * 40}
        HostedHarnessJob.no_workspace_objects.filter(id=source_run.id).update(
            payload=payload
        )

        # The run now names a commit: its tree's listing is not asked of GitHub here.
        with patch(
            "simulate.services.agent_fix_tree.listed_tree_size", return_value=None
        ):
            response = _submit(auth_client, source_run, base_commit=sent)
            started = AgentFixRun.no_workspace_objects.exists()
            accepted = _submit(auth_client, source_run, base_commit="a" * 40)

        assert (response.status_code, response.json()["error"]) == (
            409,
            "fix_base_commit_moved",
        )
        assert not started
        assert accepted.status_code == 201

    def test_a_run_takes_four_attempts(self, auth_client, source_run, temporal):
        previous = None
        for number in range(1, 5):
            previous = _attempt(source_run, number, previous=previous)

        response = _submit(auth_client, source_run)

        assert (response.status_code, response.json()["error"]) == (
            409,
            "fix_attempts_used",
        )
        temporal.start.assert_not_called()

    @pytest.mark.parametrize("verdict", [False, True], ids=["no-verdict", "verdict"])
    def test_a_failed_attempt_counts_only_once_its_change_got_a_verdict(
        self, auth_client, source_run, verdict
    ):
        previous = None
        for number in range(1, 4):
            previous = _attempt(source_run, number, previous=previous)
        failed = _attempt(source_run, 4, previous=previous, state=State.FAILED)
        if verdict:
            AgentFixCandidate.no_workspace_objects.create(
                fix_run=failed,
                attempt=1,
                agent_version_id=failed.base_agent_version_id,
                patch_object_key="k",
                verdict={"accepted": False, "reason": "", "must_pass_regressions": []},
            )

        response = _submit(auth_client, source_run)

        if verdict:
            assert response.json()["error"] == "fix_attempts_used"
            return
        # The platform's failure told the coding agent nothing: the attempt is free again.
        assert response.status_code == 201, response.content
        body = response.json()
        assert (
            body["request"]["outside_candidate"]["number"],
            body["attempt_of_id"],
        ) == (
            4,
            str(failed.id),
        )

    def test_a_submission_numbers_its_attempt_under_the_run_s_lock(
        self, auth_client, source_run
    ):
        with CaptureQueriesContext(connection) as queries:
            response = _submit(auth_client, source_run)

        assert response.status_code == 201, response.content
        assert any(
            'FROM "simulate_hosted_harness_job"' in one["sql"]
            and "FOR UPDATE" in one["sql"]
            and str(source_run.id).replace("-", "") in one["sql"].replace("-", "")
            for one in queries.captured_queries
        )

    def test_an_engine_epoch_on_the_run_is_not_an_attempt(
        self, auth_client, source_run
    ):
        previous = None
        for number in range(1, 4):
            previous = _attempt(source_run, number, previous=previous)
        # An engine's fix stores no outside candidate, as null since the field exists.
        engine_made = _fix_run(source_run, state=State.NO_IMPROVEMENT)
        AgentFixRun.no_workspace_objects.filter(id=engine_made.id).update(
            request={**engine_made.request, "outside_candidate": None}
        )

        response = _submit(auth_client, source_run)

        assert response.status_code == 201, response.content
        assert response.json()["request"]["outside_candidate"]["number"] == 4
        assert response.json()["attempt_of_id"] == str(previous.id)

    def test_an_outside_attempt_is_not_retried(self, auth_client, source_run):
        failed = _attempt(source_run, 1, state=State.FAILED)

        read = auth_client.get(f"{EPOCHS}/{failed.id}/").json()
        retry = auth_client.post(f"{EPOCHS}/{failed.id}/retry/", format="json")

        assert read["retryable"] is False
        assert (retry.status_code, retry.json()["error"]) == (409, "fix_not_retryable")


class TestLineage:
    def test_the_next_attempt_follows_the_last_and_reuses_only_its_baseline(
        self, auth_client, source_run
    ):
        first = _running(
            AgentFixRun.no_workspace_objects.get(
                id=_submit(auth_client, source_run).json()["id"]
            )
        )
        first_candidate = _add(first)
        baseline = _check(first, label="baseline-r1")
        mine = _check(
            first, label="c1-target", version_id=first_candidate.agent_version_id
        )
        _complete_check(baseline, mine)
        close_fix_run(first.id, State.NO_IMPROVEMENT)

        second = _submit(
            auth_client, source_run, {**FIXED, "agent.py": b"PROMPT = 'x'\n"}
        )

        assert second.status_code == 201, second.content
        second = _running(AgentFixRun.no_workspace_objects.get(id=second.json()["id"]))
        assert (second.attempt_of_id, fix_lineage(second)) == (
            first.id,
            [second.id, first.id],
        )
        assert second.suite_version_id == first.suite_version_id
        kept = {"outside_candidate", "budget_usd"}
        assert {
            key: value for key, value in second.request.items() if key not in kept
        } == {key: value for key, value in first.request.items() if key not in kept}
        second_candidate = _add(second, {**FIXED, "agent.py": b"PROMPT = 'x'\n"})
        assert _check(second, label="baseline-r1").id == baseline.id
        # Every attempt names its candidate's runs alike; another version is another run.
        again = _check(
            second, label="c1-target", version_id=second_candidate.agent_version_id
        )
        assert again.id != mine.id

    @pytest.mark.parametrize(
        ("first_won", "evals", "graded"),
        [(True, ("relevance",), True), (True, (), False), (False, (), False)],
        ids=["first-graded", "first-won-without-evals", "no-winner"],
    )
    def test_a_baseline_a_winner_graded_keeps_its_grading(
        self, auth_client, source_run, first_won, evals, graded
    ):
        first = _running(
            AgentFixRun.no_workspace_objects.get(
                id=_submit(auth_client, source_run).json()["id"]
            )
        )
        won = _add(first)
        baseline = _check(first, label="baseline-r1")
        _complete_check(baseline)
        if first_won:
            AgentFixCandidate.no_workspace_objects.filter(id=won.id).update(
                outcome="winner"
            )
            # Its grading queues evals only when the environment has some.
            _grade(first, won.id, evals=evals)
        baseline.refresh_from_db()
        assert (baseline.graded_at is not None) is graded
        if graded:
            # Its verdicts landed: nothing is left for a later winner to top up.
            self._calls(baseline).update(
                status=CallExecution.CallStatus.COMPLETED,
                eval_outputs={"relevance": {"output": True}},
            )
        close_fix_run(first.id, State.READY if first_won else State.NO_IMPROVEMENT)
        other = {**FIXED, "agent.py": b"PROMPT = 'x'\n"}
        second = _running(
            AgentFixRun.no_workspace_objects.get(
                id=_submit(auth_client, source_run, other).json()["id"]
            )
        )
        winner = _add(second, other)
        AgentFixCandidate.no_workspace_objects.filter(id=winner.id).update(
            outcome="winner"
        )

        assert _check(second, label="baseline-r1").id == baseline.id

        baseline.refresh_from_db()
        # A graded baseline stays the first attempt's, in its read and its bill. One
        # nothing graded, even under a winner, is the second's to grade, as a retry's is.
        assert baseline.graded_for_id == (None if graded else second.id)
        first = AgentFixRun.no_workspace_objects.get(id=first.id)
        assert graded_check_runs(first, won)[0] == [baseline]
        second = AgentFixRun.no_workspace_objects.get(id=second.id)
        assert graded_check_runs(second, winner)[0] == [baseline]
        assert _grade(second, winner.id) == (
            [] if graded else [baseline.test_execution_id]
        )
        baseline.refresh_from_db()
        assert baseline.graded_at is not None

    @pytest.mark.parametrize(
        ("queued", "lands", "graded"),
        [(1, True, True), (0, True, False), (1, False, False)],
        ids=["queued", "nothing-queued", "dispatch-failed"],
    )
    def test_a_baseline_reads_graded_only_once_its_evals_were_sent(
        self, auth_client, source_run, queued, lands, graded
    ):
        attempt = _running(
            AgentFixRun.no_workspace_objects.get(
                id=_submit(auth_client, source_run).json()["id"]
            )
        )
        winner = _add(attempt)
        baseline = _check(attempt, label="baseline-r1")
        HostedHarnessJob.no_workspace_objects.filter(id=baseline.id).update(
            state="completed"
        )
        AgentFixCandidate.no_workspace_objects.filter(id=winner.id).update(
            outcome="winner"
        )

        _grade(attempt, winner.id, queued=queued, lands=lands)

        baseline.refresh_from_db()
        assert (baseline.graded_at is not None) is graded

    @staticmethod
    def _calls(run):
        return CallExecution.objects.filter(
            test_execution_id=run.test_execution_id
        ).order_by("id")

    def _graded_first(self, auth_client, source_run):
        """Attempt 1 with a winner and a baseline that finished both cases, its calls'
        own evals done, on an environment with one eval."""
        config = _mapped_eval(source_run)
        first = _running(
            AgentFixRun.no_workspace_objects.get(
                id=_submit(auth_client, source_run).json()["id"]
            )
        )
        won = _add(first)
        baseline = _check(first, label="baseline-r1", keys=KEYS)
        HostedHarnessJob.no_workspace_objects.filter(id=baseline.id).update(
            state="completed"
        )
        _finished_and_sealed(baseline)
        assert self._calls(baseline).count() == 2
        return first, won, baseline, str(config.id)

    @staticmethod
    def _jobs(fix_run, candidate, dispatch=None):
        """The winner's grading through the real queue, to its commit: only the hand-off
        to the broker is faked, with ``dispatch`` as its side effect. Returns each job
        handed off, as the call it was handed off with."""
        with (
            patch(
                "simulate.services.harness_run_evals._dispatch_one",
                side_effect=dispatch,
            ) as dispatched,
            TestCase.captureOnCommitCallbacks(execute=True),
        ):
            engine.apply_report(
                fix_run,
                EngineReport(stage="Select", winner_candidate_id=str(candidate.id)),
            )
        return dispatched.call_args_list

    @classmethod
    def _won(cls, fix_run, candidate, dispatch=None):
        """The configs each call's job carried, by call (``_jobs``)."""
        return {
            one.args[0]: sorted(one.args[1])
            for one in cls._jobs(fix_run, candidate, dispatch)
        }

    @staticmethod
    def _payers(jobs):
        """The configs each call's job carried and the fix its pending rows bill, by call."""
        payers = {}
        for one in jobs:
            call_id, configs = one.args[0], sorted(one.args[1])
            outputs = CallExecution.objects.get(id=call_id).eval_outputs
            (payer,) = {top_up_payer(outputs.get(config)) for config in configs}
            payers[call_id] = (configs, payer)
        return payers

    @classmethod
    def _sealed(cls, run, *config_ids):
        """Every finished call of ``run`` holds a verdict of each of ``config_ids``."""
        for call in cls._calls(run):
            call.eval_outputs = {
                one: {"status": "completed", "output": True} for one in config_ids
            }
            call.call_metadata = {**call.call_metadata, "eval_completed": True}
            call.save(update_fields=["eval_outputs", "call_metadata"])

    @staticmethod
    def _spend(*fix_runs):
        """Each fix's spent and committed, by fix."""
        rows = with_spend(
            AgentFixRun.no_workspace_objects.filter(id__in=[one.id for one in fix_runs])
        ).values_list("id", "fix_spent_usd", "committed_usd")
        return {fix_id: (spent, committed) for fix_id, spent, committed in rows}

    @classmethod
    def _billed(cls, fix_runs, run, credits, **payer):
        """What one eval billing ``credits`` on ``run`` moves of each fix's spent and
        committed."""
        before = cls._spend(*fix_runs)
        accrue_run_eval_cost(run.test_execution_id, credits, **payer)
        after = cls._spend(*fix_runs)
        return [
            tuple(
                now - was
                for now, was in zip(after[one.id], before[one.id], strict=True)
            )
            for one in fix_runs
        ]

    def _second(self, auth_client, source_run, first, baseline):
        """Attempt 2 on the run, with a winner, after attempt 1 closed: it reads the
        baseline again."""
        close_fix_run(first.id, State.READY)
        other = {**FIXED, "agent.py": b"PROMPT = 'x'\n"}
        second = _running(
            AgentFixRun.no_workspace_objects.get(
                id=_submit(auth_client, source_run, other).json()["id"]
            )
        )
        winner = _add(second, other)
        assert _check(second, label="baseline-r1", keys=KEYS).id == baseline.id
        return second, winner

    @staticmethod
    def _graded_failed(calls, config_id):
        """What the eval worker leaves on a grading that failed: a `Failed` row, the
        call's eval side closed, and the job's stamp older than the queue's window."""
        old = timezone.now() - EVAL_QUEUE_STAMP_WINDOW - timedelta(minutes=1)
        for call in calls:
            call.eval_outputs = {config_id: {"status": "Failed", "error": "error"}}
            call.call_metadata = {
                **call.call_metadata,
                "eval_completed": True,
                "eval_queued": {config_id: old.isoformat()},
            }
            call.save(update_fields=["eval_outputs", "call_metadata"])

    def test_a_claimed_baseline_whose_dispatch_failed_is_graded_by_the_next_winner(
        self, auth_client, source_run, temporal
    ):
        first, won, baseline, config_id = self._graded_first(auth_client, source_run)
        failed = {config_id: {"status": "Failed", "error": "error"}}
        self._calls(baseline).update(eval_outputs=failed)

        def broker_down(*_args):
            raise RuntimeError("broker unreachable")

        self._won(first, won, dispatch=broker_down)
        baseline.refresh_from_db()
        # Its grading reached the run, so attempt 1 claimed it; the failed hand-off put
        # each call back as it was, `Failed`.
        assert baseline.graded_at is not None
        assert [call.eval_outputs for call in self._calls(baseline)] == [failed] * 2
        second, winner = self._second(auth_client, source_run, first, baseline)

        dispatched = self._won(second, winner)

        assert dispatched == {
            str(call.id): [config_id] for call in self._calls(baseline)
        }
        baseline.refresh_from_db()
        assert baseline.graded_for_id is None

    def test_a_claimed_baseline_whose_grading_failed_is_graded_by_the_next_winner(
        self, auth_client, source_run, temporal
    ):
        first, won, baseline, config_id = self._graded_first(auth_client, source_run)
        assert len(self._won(first, won)) == 2
        self._graded_failed(self._calls(baseline), config_id)
        second, winner = self._second(auth_client, source_run, first, baseline)

        dispatched = self._won(second, winner)

        assert dispatched == {
            str(call.id): [config_id] for call in self._calls(baseline)
        }
        baseline.refresh_from_db()
        # Attempt 1 keeps its claim; attempt 2 pays for the top-up.
        assert baseline.graded_for_id is None
        assert AgentFixEvalTopUp.no_workspace_objects.filter(
            fix_run=second, run=baseline
        ).exists()

    def test_a_claimed_baseline_still_being_graded_is_not_graded_twice(
        self, auth_client, source_run, temporal
    ):
        first, won, baseline, config_id = self._graded_first(auth_client, source_run)
        assert len(self._won(first, won)) == 2
        # Its jobs were handed off just now and no verdict landed yet.
        assert all(
            call.eval_outputs == {config_id: {"status": "pending"}}
            for call in self._calls(baseline)
        )
        second, winner = self._second(auth_client, source_run, first, baseline)

        assert self._won(second, winner) == {}
        baseline.refresh_from_db()
        assert baseline.graded_for_id is None
        # Nothing queued, so attempt 2 has no top-up to pay or hold.
        assert not AgentFixEvalTopUp.no_workspace_objects.filter(run=baseline).exists()

    def test_an_eval_added_after_a_claimed_baseline_is_graded_on_it_alone(
        self, auth_client, source_run, temporal
    ):
        first, won, baseline, first_id = self._graded_first(auth_client, source_run)
        self._won(first, won)
        sealed = {first_id: {"status": "completed", "output": True}}
        for call in self._calls(baseline):
            call.eval_outputs = sealed
            call.call_metadata = {**call.call_metadata, "eval_completed": True}
            call.save(update_fields=["eval_outputs", "call_metadata"])
        added = str(
            _mapped_eval(
                source_run, name="Accuracy", template_name="accuracy_regrade"
            ).id
        )
        second, winner = self._second(auth_client, source_run, first, baseline)

        dispatched = self._won(second, winner)

        # One job per call, carrying only the eval its verdicts lack.
        assert dispatched == {str(call.id): [added] for call in self._calls(baseline)}
        # The calls the queue graded are the calls the read reads: once the added
        # eval's verdicts land on them, the run lacks nothing.
        both = [first_id, added]
        assert len(fix_selectors._graded_calls([baseline])) == len(dispatched)
        assert fix_selectors.runs_lacking_verdicts([baseline], both) == {baseline.id}
        CallExecution.objects.filter(id__in=list(dispatched)).update(
            eval_outputs={**sealed, added: {"status": "completed", "output": False}}
        )
        assert fix_selectors.runs_lacking_verdicts([baseline], both) == set()

    def test_a_dispatch_that_reached_some_calls_claims_and_the_next_winner_tops_up(
        self, auth_client, source_run, temporal
    ):
        """A dispatch that failed partway put back the call it did not reach. The run is
        claimed, so attempt 1 keeps it; the next winner grades only the call left."""
        first, won, baseline, config_id = self._graded_first(auth_client, source_run)
        handed = []

        def second_hand_off_fails(call_id, _config_ids):
            handed.append(call_id)
            if len(handed) > 1:
                raise RuntimeError("broker unreachable")

        self._won(first, won, dispatch=second_hand_off_fails)
        _reached, unreached = handed
        second, winner = self._second(auth_client, source_run, first, baseline)
        # Read again, it is not adopted: attempt 1 claimed it, its grading reached a call.
        baseline.refresh_from_db()
        assert baseline.graded_for_id is None
        assert baseline.graded_at is not None

        assert self._won(second, winner) == {unreached: [config_id]}
        baseline.refresh_from_db()
        assert baseline.graded_for_id is None

    def test_a_claimed_baseline_keeps_its_bill_and_its_top_up_bills_the_next_winner(
        self, auth_client, source_run, temporal
    ):
        """The next winner grades again what attempt 1's grading failed: that top-up is
        attempt 2's to pay, and attempt 1, closed, keeps only what its own grading billed."""
        first, won, baseline, config_id = self._graded_first(auth_client, source_run)
        self._won(first, won)
        # What its grading billed attempt 1, and a verdict that failed.
        accrue_run_eval_cost(baseline.test_execution_id, 4)
        self._graded_failed(self._calls(baseline), config_id)
        second, winner = self._second(auth_client, source_run, first, baseline)
        hold = outside_attempt_hold_usd(
            source_run, FixRequest.model_validate(second.request), first
        )
        spent = self._spend(first)[first.id][0]

        jobs = self._jobs(second, winner)

        assert self._payers(jobs) == {
            str(call.id): ([config_id], str(second.id))
            for call in self._calls(baseline)
        }
        baseline.refresh_from_db()
        assert baseline.graded_for_id is None
        assert engine.committed_usd(second) <= hold
        assert self._billed(
            [first, second], baseline, 100, top_up_for=str(second.id)
        ) == [(0, 0), (Decimal("1.00"), Decimal("1.00"))]
        assert self._spend(first)[first.id][0] == spent
        # The run's own cost still counts every eval billed on it.
        baseline.refresh_from_db()
        assert baseline.fix_eval_cost_usd == Decimal("1.04")

    def test_each_later_winner_pays_for_its_own_top_up_of_a_claimed_baseline(
        self, auth_client, source_run, temporal
    ):
        """An eval added after attempt 1 graded its baseline is topped up by attempt 2's
        winner, and one added after that by attempt 3's. Each pays for its own top-up, a
        bill of attempt 2's that lands after attempt 3 queued included, and no closed
        attempt's spend moves."""
        first, won, baseline, first_eval = self._graded_first(auth_client, source_run)
        self._won(first, won)
        self._sealed(baseline, first_eval)
        added = str(
            _mapped_eval(
                source_run, name="Accuracy", template_name="accuracy_regrade"
            ).id
        )
        second, winner = self._second(auth_client, source_run, first, baseline)
        assert second.attempt_of_id == first.id

        assert self._payers(self._jobs(second, winner)) == {
            str(call.id): ([added], str(second.id)) for call in self._calls(baseline)
        }
        assert self._billed(
            [first, second], baseline, 100, top_up_for=str(second.id)
        ) == [(0, 0), (Decimal("1.00"), Decimal("1.00"))]

        self._sealed(baseline, first_eval, added)
        later = str(
            _mapped_eval(source_run, name="Tone", template_name="tone_regrade").id
        )
        close_fix_run(second.id, State.READY)
        other = {**FIXED, "agent.py": b"PROMPT = 'y'\n"}
        third = _running(
            AgentFixRun.no_workspace_objects.get(
                id=_submit(auth_client, source_run, other).json()["id"]
            )
        )
        assert third.attempt_of_id == second.id
        last = _add(third, other)
        assert _check(third, label="baseline-r1", keys=KEYS).id == baseline.id

        assert self._payers(self._jobs(third, last)) == {
            str(call.id): ([later], str(third.id)) for call in self._calls(baseline)
        }
        # Attempt 2's late bill stays attempt 2's; attempt 3's is attempt 3's alone.
        assert [
            spent
            for spent, _ in self._billed(
                [first, second, third], baseline, 50, top_up_for=str(second.id)
            )
        ] == [0, Decimal("0.50"), 0]
        assert [
            spent
            for spent, _ in self._billed(
                [first, second, third], baseline, 200, top_up_for=str(third.id)
            )
        ] == [0, 0, Decimal("2.00")]
        assert dict(
            AgentFixEvalTopUp.no_workspace_objects.filter(run=baseline).values_list(
                "fix_run_id", "eval_cost_usd"
            )
        ) == {second.id: Decimal("1.50"), third.id: Decimal("2.00")}

    def test_a_top_up_eval_the_executor_bills_is_charged_to_the_job_s_payer(
        self, auth_client, source_run, temporal
    ):
        """The eval task bills a top-up job's evals to the fix the job names. Attempt 1,
        with another check run of its own, spends exactly what its own runs billed."""
        first, won, baseline, first_eval = self._graded_first(auth_client, source_run)
        self._won(first, won)
        self._sealed(baseline, first_eval)
        added = _mapped_eval(
            source_run, name="Accuracy", template_name="accuracy_regrade"
        )
        second, winner = self._second(auth_client, source_run, first, baseline)
        # A second check run of attempt 1's, so a join that fans out shows in its spend.
        other = _finished(first, "c1-target-r1")
        HostedHarnessJob.no_workspace_objects.filter(id=other.id).update(
            fix_cost_usd=Decimal("0.30"), fix_eval_cost_usd=Decimal("0.07")
        )
        payers = self._payers(self._jobs(second, winner))
        call_id, (_configs, payer) = next(iter(payers.items()))
        assert payer == str(second.id)
        call = CallExecution.objects.select_related(
            "test_execution", "test_execution__run_test"
        ).get(id=call_id)
        executor = TestExecutor(initialize_voice_service=False)
        billed = []

        def grade(**kwargs):
            billed.append(kwargs["on_billed"])
            kwargs["on_billed"](100)

        with (
            patch("simulate.services.test_executor.close_old_connections"),
            patch("simulate.services.test_executor.run_eval_func", side_effect=grade),
        ):
            executor._run_single_simulate_evaluation(
                added, call, executor._get_call_transcript_data(call)
            )

        assert len(billed) == 1
        assert AgentFixEvalTopUp.no_workspace_objects.get(
            fix_run=second, run=baseline
        ).eval_cost_usd == Decimal("1.00")
        own = [
            run
            for run in HostedHarnessJob.no_workspace_objects.filter(fix_run=first)
            if run.graded_for_id is None
        ]
        topped = sum(
            AgentFixEvalTopUp.no_workspace_objects.filter(run__in=own).values_list(
                "eval_cost_usd", flat=True
            ),
            Decimal(0),
        )
        first.refresh_from_db()
        assert self._spend(first)[first.id][0] == (
            Decimal(first.spent_usd or 0)
            + sum(
                (run.fix_cost_usd or Decimal(0)) + run.fix_eval_cost_usd for run in own
            )
            - topped
        )

    def test_a_top_up_with_no_record_of_its_payer_bills_the_run_s_owner(
        self, auth_client, source_run, temporal
    ):
        """A payer the run has no top-up of is a bill nothing can place: the run's owner
        pays it, as before top-ups were tracked."""
        first, won, baseline, _config_id = self._graded_first(auth_client, source_run)
        self._won(first, won)

        assert [
            spent
            for spent, _ in self._billed(
                [first], baseline, 100, top_up_for=str(uuid4())
            )
        ] == [Decimal("1.00")]
        assert not AgentFixEvalTopUp.no_workspace_objects.filter(run=baseline).exists()

    @pytest.mark.parametrize(
        ("verdicts", "holds_evals"),
        [("sealed", False), ("failed", True), ("pending", True), ("new-eval", True)],
    )
    def test_a_claimed_baseline_holds_its_evals_only_while_it_lacks_a_verdict(
        self, source_run, temporal, verdicts, holds_evals
    ):
        config_id = str(_mapped_eval(source_run).id)
        first = _attempt(source_run, 1, state=State.RUNNING)
        baseline = _check(first, label="baseline-r1", keys=KEYS)
        HostedHarnessJob.no_workspace_objects.filter(id=baseline.id).update(
            state="completed", graded_at=timezone.now()
        )
        _finished_and_sealed(baseline)
        row = {
            "sealed": {"status": "completed", "output": True},
            "failed": {"status": "Failed", "error": "error"},
            "pending": {"status": "pending"},
            "new-eval": {"status": "completed", "output": True},
        }[verdicts]
        self._calls(baseline).update(eval_outputs={config_id: row})
        evals = 1
        if verdicts == "new-eval":
            _mapped_eval(source_run, name="Accuracy", template_name="accuracy_regrade")
            evals = 2
        request = FixRequest.model_validate(first.request)
        every = fix_selectors.inventory_size(source_run)
        ungraded = Decimal("0.05")
        graded = ungraded + evals * Decimal("0.02")

        # Read again, the repeat holds no simulation; its evals only when it lacks one.
        assert outside_attempt_hold_usd(
            source_run, request, first
        ) == outside_attempt_hold_usd(source_run, request, None) - every * (
            ungraded if holds_evals else graded
        )

    def test_the_hold_reuses_only_the_baselines_the_next_attempt_reads_again(
        self, source_run, settings, temporal
    ):
        """The hold and start_check_run agree on what is read again: the same scenarios
        and trials, at the parallelism the next attempt runs at."""
        settings.AGENT_FIX_CHECK_RUN_PARALLELISM = 2
        _mapped_eval(source_run)
        first = _attempt(source_run, 1, state=State.RUNNING)
        repeats = [
            _check(first, label=f"baseline-r{n}", keys=KEYS, repeat=n)
            for n in (1, 2, 3)
        ]
        _complete_check(*repeats)
        request = FixRequest.model_validate(first.request)
        nothing = outside_attempt_hold_usd(source_run, request, None)
        # Each repeat read again holds its evals only, not its simulation.
        saved = fix_selectors.inventory_size(source_run) * Decimal("0.05")
        assert (
            outside_attempt_hold_usd(source_run, request, first) == nothing - 3 * saved
        )
        # The newest repeat ran at 1, so the next attempt runs at 1: only it is read
        # again, and the others run again at their full hold.
        _degraded(repeats[2], to=1)

        assert outside_attempt_hold_usd(source_run, request, first) == nothing - saved
        AgentFixRun.no_workspace_objects.filter(id=first.id).update(
            state=State.NO_IMPROVEMENT
        )
        second = _attempt(source_run, 2, previous=first, state=State.RUNNING)
        read_again = [
            _check(second, label=f"baseline-r{n}", keys=KEYS, repeat=n).id == run.id
            for n, run in enumerate(repeats, start=1)
        ]
        assert read_again == [False, False, True]

    def test_a_baseline_asked_in_another_order_is_read_again_as_the_hold_counted(
        self, source_run, temporal
    ):
        """The next attempt can ask for the same baseline in another order, as when its
        held-back cases change places with the others. The scenarios are the same, so
        the run is read again, as the hold counted it, and not run and billed again."""
        _mapped_eval(source_run)
        first = _attempt(source_run, 1, state=State.RUNNING)
        baseline = _check(first, label="baseline-r1", keys=KEYS, repeat=1)
        _complete_check(baseline)
        AgentFixRun.no_workspace_objects.filter(id=first.id).update(
            state=State.NO_IMPROVEMENT
        )
        second = _attempt(source_run, 2, previous=first, state=State.RUNNING)
        request = FixRequest.model_validate(second.request)
        saved = fix_selectors.inventory_size(source_run) * Decimal("0.05")
        assert (
            outside_attempt_hold_usd(source_run, request, first)
            == outside_attempt_hold_usd(source_run, request, None) - saved
        )

        again = _check(second, label="baseline-r1", keys=KEYS[::-1], repeat=1)

        assert again.id == baseline.id

    def test_the_hold_and_next_attempt_do_not_reuse_an_errored_baseline(
        self, source_run, temporal
    ):
        _mapped_eval(source_run)
        first = _attempt(source_run, 1, state=State.RUNNING)
        baseline = _check(first, label="baseline-r1", keys=KEYS, repeat=1)
        for execution in _executions(baseline):
            call = execution.call_execution
            call.call_metadata = {
                **(call.call_metadata or {}),
                "hosted_harness_receipt": {
                    "scenario_key": execution.source_scenario.scenario_key,
                    "status": "errored",
                    "failure": {"domain": "harness", "code": "sealed_without_door"},
                    "sub_goals": [],
                },
            }
            call.save(update_fields=["call_metadata"])
        HostedHarnessJob.no_workspace_objects.filter(id=baseline.id).update(
            state="completed"
        )
        AgentFixRun.no_workspace_objects.filter(id=first.id).update(
            state=State.NO_IMPROVEMENT
        )
        second = _attempt(source_run, 2, previous=first, state=State.RUNNING)
        request = FixRequest.model_validate(second.request)

        assert outside_attempt_hold_usd(
            source_run, request, first
        ) == outside_attempt_hold_usd(source_run, request, None)
        assert (
            _check(second, label="baseline-r1", keys=KEYS, repeat=1).id != baseline.id
        )

    def test_a_claimed_repeat_is_graded_as_the_attempt_read_it_again(
        self, source_run, settings, temporal
    ):
        """Grading reads the claimed repeat the attempt compared: the newest at its
        parallelism, not the first an earlier winner claimed."""
        settings.AGENT_FIX_CHECK_RUN_PARALLELISM = 2
        first = _attempt(source_run, 1, state=State.RUNNING)
        repeats = [
            _check(first, label=f"baseline-r{n}", keys=KEYS, repeat=n)
            for n in (1, 2, 3)
        ]
        _complete_check(*repeats)
        HostedHarnessJob.no_workspace_objects.filter(
            id__in=[run.id for run in repeats]
        ).update(graded_at=timezone.now())
        # The first repeat ran at 2, the later ones at 1; its winner claimed all three.
        _degraded(repeats[1], to=1)
        _degraded(repeats[2], to=1)
        AgentFixRun.no_workspace_objects.filter(id=first.id).update(
            state=State.NO_IMPROVEMENT
        )
        second = _attempt(source_run, 2, previous=first, state=State.RUNNING)
        # Asked at 1, the first repeat runs again; its winner claims it.
        own = _check(second, label="baseline-r1", keys=KEYS, repeat=1)
        assert own.id != repeats[0].id
        _complete_check(own)
        HostedHarnessJob.no_workspace_objects.filter(id=own.id).update(
            graded_at=timezone.now()
        )
        AgentFixRun.no_workspace_objects.filter(id=second.id).update(
            state=State.NO_IMPROVEMENT
        )
        third = _attempt(source_run, 3, previous=second, state=State.RUNNING)
        assert _check(third, label="baseline-r1", keys=KEYS, repeat=1).id == own.id

        # Only the base repeats are read: a winner with no final check.
        base, _final = graded_check_runs(third, SimpleNamespace(agent_version_id=None))

        assert [run.id for run in base] == [own.id, repeats[1].id, repeats[2].id]

    def test_hold_and_next_attempt_unlock_after_snapshot_digest_upgrade(
        self, source_run, settings, temporal
    ):
        """After a snapshot digest upgrade, the hold does not assume reuse of clamped
        pre-upgrade baselines, matching start_check_run running fresh at configured
        parallelism."""
        settings.HOSTED_SANDBOX_PROVIDER = "e2b"
        settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted:build-old"
        settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-old"
        settings.ALK_E2B_TEMPLATE_CPU_UNITS = 8
        settings.ALK_E2B_TEMPLATE_MEMORY_MB = 16384
        settings.ALK_E2B_MAX_TTL_SECONDS = 36000
        settings.HARNESS_PARALLELISM_ENABLED = True
        settings.HARNESS_PARALLEL_SNAPSHOT_DIGESTS = ["build-new"]
        _mapped_eval(source_run)
        first = _attempt(source_run, 1, state=State.RUNNING)
        repeats = [
            _check(first, label=f"baseline-r{n}", keys=KEYS, trials=3, repeat=n)
            for n in (1, 2, 3)
        ]
        for run in repeats:
            _degraded(run, to=1, snapshot_digest="build-old")

        # Upgrade active snapshot digest to certified build-new.
        settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted:build-new"
        settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-new"
        request = FixRequest.model_validate(first.request)
        nothing = outside_attempt_hold_usd(source_run, request, None)
        assert outside_attempt_hold_usd(source_run, request, first) == nothing

        AgentFixRun.no_workspace_objects.filter(id=first.id).update(
            state=State.NO_IMPROVEMENT
        )
        second = _attempt(source_run, 2, previous=first, state=State.RUNNING)
        fresh = _check(second, label="baseline-r1", keys=KEYS, trials=3, repeat=1)
        assert fresh.id != repeats[0].id
        assert fresh.payload["runtime"]["parallelism"] == 6

    def test_outside_attempt_latches_already_graded_reused_baseline_across_mid_run_upgrade(
        self, auth_client, source_run, settings, temporal
    ):
        """An outside attempt that already reused graded baselines on an old digest stays
        at that parallelism across a mid-run deploy, while the next attempt still unlocks."""
        settings.HOSTED_SANDBOX_PROVIDER = "e2b"
        settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted:build-old"
        settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-old"
        settings.ALK_E2B_TEMPLATE_CPU_UNITS = 8
        settings.ALK_E2B_TEMPLATE_MEMORY_MB = 16384
        settings.ALK_E2B_MAX_TTL_SECONDS = 36000
        settings.HARNESS_PARALLELISM_ENABLED = True
        settings.HARNESS_PARALLEL_SNAPSHOT_DIGESTS = ["build-new"]
        _mapped_eval(source_run)
        first = _running(
            AgentFixRun.no_workspace_objects.get(
                id=_submit(auth_client, source_run).json()["id"]
            )
        )
        repeats = [
            _check(first, label=f"baseline-r{n}", keys=KEYS, trials=3, repeat=n)
            for n in (1, 2, 3)
        ]
        for run in repeats:
            _degraded(run, to=1, snapshot_digest="build-old")
        # Already graded by first's winner: second never writes graded_for on reuse.
        HostedHarnessJob.no_workspace_objects.filter(
            id__in=[run.id for run in repeats]
        ).update(graded_at=timezone.now())
        close_fix_run(first.id, State.NO_IMPROVEMENT)

        # Second attempt starts on build-old and reuses baseline-r1 at parallelism 1.
        other = {**FIXED, "agent.py": b"PROMPT = 'second'\n"}
        second = _running(
            AgentFixRun.no_workspace_objects.get(
                id=_submit(auth_client, source_run, other).json()["id"]
            )
        )
        assert (
            _check(second, label="baseline-r1", keys=KEYS, trials=3, repeat=1).id
            == repeats[0].id
        )

        # Mid-run deploy upgrades active digest to certified build-new.
        settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted:build-new"
        settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-new"

        # Second stays anchored at 1 for remaining repeats and its candidate.
        assert (
            _check(second, label="baseline-r2", keys=KEYS, trials=3, repeat=2).id
            == repeats[1].id
        )
        candidate = _add(second, other)
        cand_run = _check(
            second,
            label="c1-target-r1",
            version_id=candidate.agent_version_id,
            keys=KEYS,
            trials=3,
        )
        assert cand_run.payload["runtime"]["parallelism"] == 1

        # Next attempt (third) ignores second's latch: hold reserves full simulation and third runs at 6.
        request = FixRequest.model_validate(second.request)
        nothing = outside_attempt_hold_usd(source_run, request, None)
        assert outside_attempt_hold_usd(source_run, request, second) == nothing
        close_fix_run(second.id, State.NO_IMPROVEMENT)
        third_tree = {**FIXED, "agent.py": b"PROMPT = 'third'\n"}
        third = _running(
            AgentFixRun.no_workspace_objects.get(
                id=_submit(auth_client, source_run, third_tree).json()["id"]
            )
        )
        fresh = _check(third, label="baseline-r1", keys=KEYS, trials=3, repeat=1)
        assert fresh.id != repeats[0].id
        assert fresh.payload["runtime"]["parallelism"] == 6

    def test_a_later_winner_prices_only_the_runs_it_grades(
        self, auth_client, source_run
    ):
        """A baseline an earlier winner graded, every verdict landed, is read, not graded
        again, so the later winner's evals are priced on its own runs only: its limit,
        which holds nothing for that baseline, still grades them."""
        first = _running(
            AgentFixRun.no_workspace_objects.get(
                id=_submit(auth_client, source_run).json()["id"]
            )
        )
        won = _add(first)
        baseline = _check(first, label="baseline-r1")
        _complete_check(baseline)
        AgentFixCandidate.no_workspace_objects.filter(id=won.id).update(
            outcome="winner"
        )
        _grade(first, won.id)
        self._calls(baseline).update(
            status=CallExecution.CallStatus.COMPLETED,
            eval_outputs={"relevance": {"output": True}},
        )
        close_fix_run(first.id, State.READY)
        other = {**FIXED, "agent.py": b"PROMPT = 'x'\n"}
        second = _running(
            AgentFixRun.no_workspace_objects.get(
                id=_submit(auth_client, source_run, other).json()["id"]
            )
        )
        winner = _add(second, other)
        AgentFixCandidate.no_workspace_objects.filter(id=winner.id).update(
            outcome="winner"
        )
        assert _check(second, label="baseline-r1").id == baseline.id
        final = _check(
            second, label="c1-finalist-r1", version_id=winner.agent_version_id
        )
        HostedHarnessJob.no_workspace_objects.filter(id=final.id).update(
            state="completed"
        )
        # Room for one eval on the final check's one conversation ($0.02), not on two.
        second.refresh_from_db()
        room = engine.committed_usd(second, eval_count=0) + Decimal("0.03")
        AgentFixRun.no_workspace_objects.filter(id=second.id).update(
            request={**second.request, "budget_usd": float(room)}
        )
        second.refresh_from_db()

        assert _grade(second, winner.id) == [final.test_execution_id]

    def test_the_hold_holds_each_check_at_its_worst(self, source_run):
        request = FixRequest(
            target_scenario_keys=[f"case-{n}" for n in range(12)],
            held_back_scenario_keys=[f"case-{n}" for n in range(4)],
            failing_sub_goals=["refunded"],
            surfaces=[Surface.PROMPT],
            budget_usd=1,
            max_minutes=30,
        )
        first = _attempt(source_run, 1)
        second = _attempt(source_run, 2, previous=first)
        selectors = "simulate.selectors.agent_fix"

        def hold(previous):
            with (
                patch(f"{selectors}.inventory_size", return_value=30),
                patch(f"{selectors}.runnable_eval_config_ids", return_value=["a", "b"]),
            ):
                return outside_attempt_hold_usd(source_run, request, previous)

        # 30 scenarios, 8 searched, 4 held back, 2 evals: a $1.00 screen, $8.10 for
        # the final check, $4.50 for its must-pass re-runs and $8.10 for the baseline.
        assert hold(None) == Decimal("21.70")
        _finished(first, "baseline-r1")
        _finished(first, "baseline-r2", state="failed")
        # One repeat read again holds its evals only: $0.04 a conversation.
        assert hold(second) == Decimal("20.20")
        _finished(first, "baseline-r2-again", key="r2-again")
        _finished(first, "baseline-r3")
        assert hold(second) == Decimal("17.20")
        # A repeat a winner claimed keeps its claim (start_check_run): with no finished
        # call that lacks a verdict, read again, it holds nothing more. Each holds $1.20
        # of evals until then.
        HostedHarnessJob.no_workspace_objects.filter(
            fix_run=first, fix_label__in=["baseline-r1", "baseline-r2-again"]
        ).update(graded_at=timezone.now())
        assert hold(second) == Decimal("14.80")


class TestBrief:
    def test_a_run_with_no_agent_version_says_why_and_names_no_agent(
        self, auth_client, environment, source_run
    ):
        HostedHarnessJob.no_workspace_objects.filter(
            id__in=[environment.id, source_run.id]
        ).update(agent_version=None)
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            payload={**environment.payload, "source": {"kind": "github"}}
        )

        response = _source_route(auth_client, "brief", source_run.test_execution_id)

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["agent"] is None
        # The launch's own refusal, as launch options give it.
        assert body["blocked"]["code"] == "environment_agent_unversioned"
        # A brief with no cases above says nothing of cases held back.
        assert "Held-back cases" not in body["instructions"]

    def test_never_names_a_held_back_case_and_says_how_to_submit(
        self, coding_client, both_failing
    ):
        _attempt(both_failing, 1, held=[HELD])

        response = coding_client.get(
            f"{EPOCHS}/coding-agent-brief/",
            {"source_run_id": str(both_failing.test_execution_id)},
        )

        assert response.status_code == 200, response.content
        body = response.json()
        text = json.dumps(body)
        assert HELD not in text
        # An unnamed scenario reads by its key.
        name = _scenario_name(both_failing, HELD)
        assert not name or name not in text
        assert [one["key"] for one in body["targets"]] == [SEEN]
        assert [one["scenario_key"] for one in body["failures"]] == [SEEN]
        assert body["files"] == sorted(BASE)
        assert body["attempts"] == {"used": 1, "max": 4}
        assert body["blocked"] is None
        instructions = body["instructions"]
        for line in (
            HELD_BACK_RULE,
            f"fagi epoch submit --run {both_failing.test_execution_id}",
            "fagi epoch verdict <attempt-id> --wait",
            "at most 4 attempts",
            "greeted",
        ):
            assert line in instructions

    def test_never_names_a_case_held_back_by_another_epoch_on_the_run(
        self, coding_client, auth_client, both_failing
    ):
        other_epoch = _fix_run(both_failing, state=State.NO_IMPROVEMENT)
        AgentFixRun.no_workspace_objects.filter(id=other_epoch.id).update(
            request={
                **other_epoch.request,
                "target_scenario_keys": KEYS,
                "held_back_scenario_keys": [SEEN],
            }
        )

        coding_resp = coding_client.get(
            f"{EPOCHS}/coding-agent-brief/",
            {"source_run_id": str(both_failing.test_execution_id)},
        )
        assert coding_resp.status_code == 200, coding_resp.content
        coding_body = coding_resp.json()
        coding_text = json.dumps(coding_body)
        assert HELD not in coding_text
        assert SEEN not in coding_text
        assert coding_body["targets"] == []
        assert coding_body["failures"] == []

        full_resp = auth_client.get(
            f"{EPOCHS}/coding-agent-brief/",
            {"source_run_id": str(both_failing.test_execution_id)},
        )
        assert full_resp.status_code == 200, full_resp.content
        full_body = full_resp.json()
        assert {one["key"] for one in full_body["targets"]} == set(KEYS)

    def test_a_run_with_no_case_held_back_promises_no_unseen_check(
        self, auth_client, both_failing
    ):
        """A run with too few failing cases holds none back: the brief says every check
        runs on the cases it names, never that some were kept from the coding agent."""
        body = auth_client.get(
            f"{EPOCHS}/coding-agent-brief/",
            {"source_run_id": str(both_failing.test_execution_id)},
        ).json()

        assert {one["key"] for one in body["targets"]} == set(KEYS)
        instructions = body["instructions"]
        assert HELD_BACK_RULE not in instructions
        assert "not given" not in instructions
        assert "This run holds no case back." in instructions
        assert "too few failing cases" not in instructions

    def test_a_run_still_going_names_no_case(self, auth_client, source_run):
        """Its split changes as more cases fail: a case it names now may be held back."""
        HostedHarnessJob.no_workspace_objects.filter(id=source_run.id).update(
            state="running"
        )

        body = _source_route(auth_client, "brief", source_run.test_execution_id).json()

        assert body["blocked"]["code"] == "fix_source_running"
        assert (body["targets"], body["failures"]) == ([], [])
        assert KEYS[0] not in json.dumps(body)
        assert "Held-back cases" not in body["instructions"]

    def test_says_when_the_run_s_attempts_are_used(self, auth_client, source_run):
        previous = None
        for number in range(1, 5):
            previous = _attempt(source_run, number, previous=previous)

        body = auth_client.get(
            f"{EPOCHS}/coding-agent-brief/",
            {"source_run_id": str(source_run.test_execution_id)},
        ).json()

        assert body["blocked"]["code"] == "fix_attempts_used"

    def test_populates_the_brief_while_an_epoch_is_active_and_keeps_submit_locked(
        self, auth_client, coding_client, environment, both_failing
    ):
        previous = _attempt(both_failing, 1, held=[HELD], state=State.NO_IMPROVEMENT)
        AgentFixRun.no_workspace_objects.filter(id=previous.id).update(
            request={**previous.request, "locked_paths": ["prompts/system.md"]}
        )
        active = _fix_run(both_failing, state=State.RUNNING)

        response = coding_client.get(
            f"{EPOCHS}/coding-agent-brief/",
            {"source_run_id": str(both_failing.test_execution_id)},
        )
        submitted = _submit(auth_client, both_failing)

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["blocked"]["code"] == "fix_run_active"
        assert body["files"] == sorted(BASE)
        assert body["locked_paths"] == ["prompts/system.md"]
        assert [one["key"] for one in body["targets"]] == [SEEN]
        assert [one["scenario_key"] for one in body["failures"]] == [SEEN]
        assert HELD not in json.dumps(body)
        assert "greeted" in body["instructions"]
        assert (
            f"fagi epoch submit --run {both_failing.test_execution_id}"
            in body["instructions"]
        )
        assert (submitted.status_code, submitted.json()["error"]) == (
            409,
            "fix_run_active",
        )
        assert submitted.json()["fix_run_id"] == str(active.id)
        assert submitted.json()["environment_id"] == str(environment.id)

    def test_populates_the_brief_while_an_issue_epoch_baseline_is_measuring(
        self, auth_client, user, environment, source_run
    ):
        _receipts(
            source_run,
            {
                KEYS[0]: {"refunded": False, "greeted": True},
                KEYS[1]: {"refunded": True},
            },
        )
        made = create_transcript_import(
            environment=environment,
            transcripts=[
                TranscriptInput("issue case", "text", "User: hello\nAgent: bye")
            ],
            production=True,
            user=user,
        )
        AgentFixIssueJob.no_workspace_objects.create(
            organization_id=environment.organization_id,
            workspace_id=environment.workspace_id,
            environment=environment,
            evidence_import=made,
            baseline_run=_run(environment, key="issue-base"),
        )

        response = auth_client.get(
            f"{EPOCHS}/coding-agent-brief/",
            {"source_run_id": str(source_run.test_execution_id)},
        )
        submitted = _submit(auth_client, source_run)

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["blocked"]["code"] == "issue_epoch_measuring"
        assert body["files"] == sorted(BASE)
        assert [one["key"] for one in body["targets"]] == [KEYS[0]]
        assert [one["scenario_key"] for one in body["failures"]] == [KEYS[0]]
        assert "refunded" in body["instructions"]
        assert (submitted.status_code, submitted.json()["error"]) == (
            409,
            "issue_epoch_measuring",
        )

    def test_prefers_attempts_used_over_active_epoch_when_no_attempts_remain(
        self, auth_client, source_run
    ):
        previous = None
        for number in range(1, 5):
            previous = _attempt(source_run, number, previous=previous)
        _fix_run(source_run, state=State.RUNNING)

        body = auth_client.get(
            f"{EPOCHS}/coding-agent-brief/",
            {"source_run_id": str(source_run.test_execution_id)},
        ).json()

        assert body["blocked"]["code"] == "fix_attempts_used"

    def test_usage_limit_overrides_active_epoch_blocker(self, auth_client, source_run):
        _fix_run(source_run, state=State.RUNNING)
        with (
            patch(
                "simulate.selectors.agent_fix.check_harness_action",
                return_value={"allowed": False, "reason": "AI credits are used up"},
            ),
            patch("simulate.selectors.agent_fix_outside.run_source_archive") as archive,
        ):
            body = auth_client.get(
                f"{EPOCHS}/coding-agent-brief/",
                {"source_run_id": str(source_run.test_execution_id)},
            ).json()

        assert body["blocked"] == {
            "code": "usage_limit",
            "message": "AI credits are used up",
        }
        assert (body["files"], body["targets"], body["failures"]) == ([], [], [])
        archive.assert_not_called()

    def test_tree_blocker_overrides_active_epoch_blocker(self, auth_client, source_run):
        _fix_run(source_run, state=State.RUNNING)
        with (
            patch(
                "simulate.selectors.agent_fix_outside.tree_blocker",
                return_value=HostedHarnessError(
                    "fix_tree_too_large", "Too many files", status_code=422
                ),
            ),
            patch("simulate.selectors.agent_fix_outside.run_source_archive") as archive,
        ):
            body = auth_client.get(
                f"{EPOCHS}/coding-agent-brief/",
                {"source_run_id": str(source_run.test_execution_id)},
            ).json()

        assert body["blocked"] == {
            "code": "fix_tree_too_large",
            "message": "Too many files",
        }
        assert (body["files"], body["targets"], body["failures"]) == ([], [], [])
        archive.assert_not_called()

    def test_brief_preserves_issue_epoch_cluster_id_and_skips_quota_when_blocked_early(
        self, auth_client, user, environment, source_run
    ):
        _receipts(
            source_run,
            {
                KEYS[0]: {"refunded": False, "greeted": True},
                KEYS[1]: {"refunded": True},
            },
        )
        project = Project.objects.create(
            name="brief-issue-proj",
            organization=environment.organization,
            workspace=environment.workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        issue = TraceErrorGroup.objects.create(
            cluster_id="ISS-4242",
            project=project,
            error_type="investigation_finding",
            title="Refund flow drops handoff",
        )
        made = EvidenceImport.no_workspace_objects.create(
            organization=environment.organization,
            workspace=environment.workspace,
            environment=environment,
            source_kind=EvidenceImport.SourceKind.SESSION,
            project=project,
            source_issue=issue,
            created_by=user,
        )
        AgentFixIssueJob.no_workspace_objects.create(
            organization_id=environment.organization_id,
            workspace_id=environment.workspace_id,
            environment=environment,
            evidence_import=made,
            baseline_run=_run(environment, key="issue-base-cluster"),
        )

        expected_blocked = launch_options(source_run).blocked
        assert expected_blocked is not None
        assert expected_blocked.code == "issue_epoch_measuring"
        assert expected_blocked.cluster_id == "ISS-4242"

        with patch(
            "simulate.selectors.agent_fix_outside._org_epoch_quota_usage_fast",
            side_effect=AssertionError("quota SQL must not run when blocked early"),
        ):
            selector_brief = coding_agent_brief(source_run, reader=None)
            response = auth_client.get(
                f"{EPOCHS}/coding-agent-brief/",
                {"source_run_id": str(source_run.test_execution_id)},
            )

        assert selector_brief.blocked == expected_blocked
        assert selector_brief.blocked is not None
        assert selector_brief.blocked.cluster_id == "ISS-4242"
        assert response.status_code == 200, response.content
        assert response.json()["blocked"] == {
            "code": expected_blocked.code,
            "message": expected_blocked.message,
        }

        # Also verify fix_run_active skips quota SQL and matches launch_options().blocked.
        _fix_run(source_run, state=State.RUNNING)
        expected_active = launch_options(source_run).blocked
        assert expected_active is not None
        assert expected_active.code == "fix_run_active"
        with patch(
            "simulate.selectors.agent_fix_outside._org_epoch_quota_usage_fast",
            side_effect=AssertionError("quota SQL must not run when fix_run_active"),
        ):
            active_brief = coding_agent_brief(source_run, reader=None)
            active_resp = auth_client.get(
                f"{EPOCHS}/coding-agent-brief/",
                {"source_run_id": str(source_run.test_execution_id)},
            )
        assert active_brief.blocked == expected_active
        assert active_resp.status_code == 200, active_resp.content
        assert active_resp.json()["blocked"] == {
            "code": expected_active.code,
            "message": expected_active.message,
        }

    def test_fast_org_epoch_quota_usage_matches_reference_across_closed_chains_and_active_runs(
        self, user, workspace, storage, source_run
    ):
        closed = _fix_run(source_run, state=State.RUNNING)
        c1 = _check(closed, label="c1")
        c2 = _check(closed, label="c2")
        AgentFixRun.no_workspace_objects.filter(id=closed.id).update(
            state=State.NO_IMPROVEMENT, spent_usd=Decimal("1.2500")
        )
        HostedHarnessJob.no_workspace_objects.filter(id=c1.id).update(
            state="completed",
            fix_cost_usd=Decimal("0.4000"),
            fix_eval_cost_usd=Decimal("0.1500"),
        )
        retry = _fix_run(source_run, state=State.FAILED)
        AgentFixRun.no_workspace_objects.filter(id=retry.id).update(
            retried_from=closed,
            spent_usd=Decimal("0.5000"),
            failure={"code": "fix_engine_died", "message": "died"},
        )
        HostedHarnessJob.no_workspace_objects.filter(id=c2.id).update(
            state="completed",
            fix_cost_usd=Decimal("0.3000"),
            fix_eval_cost_usd=Decimal("0.2000"),
            graded_for=retry,
        )
        prior = _fix_run(source_run, state=State.NO_IMPROVEMENT)
        prev_month = timezone.now().astimezone(UTC).replace(day=1) - timedelta(days=2)
        AgentFixRun.no_workspace_objects.filter(id=prior.id).update(
            created_at=prev_month, spent_usd=Decimal("99.0000")
        )

        expected_closed = org_epoch_quota_usage(source_run.organization_id)
        with patch(
            "simulate.selectors.agent_fix_outside.with_spend",
            side_effect=AssertionError("with_spend must not run for closed-only orgs"),
        ):
            actual_closed = _org_epoch_quota_usage_fast(source_run.organization_id)
        assert actual_closed == expected_closed
        assert actual_closed.monthly_spend_usd == Decimal("2.8000")

        # Build a 3-attempt chain (a1 -> a2 -> a3) where a1 had an expensive check
        # rate ($20 / 2 = $10/exec) and a2 had $0.20 / 2 = $0.10/exec, plus a
        # retry of a2. _sql_per_execution looks 1 step back (pk | retried_from |
        # attempt_of), so a3 must NOT inherit a1's $10/exec rate.
        a1 = _fix_run(source_run, state=State.RUNNING)
        a1_chk = _check(a1, label="a1-chk")
        HostedHarnessJob.no_workspace_objects.filter(id=a1_chk.id).update(
            state="completed",
            fix_cost_usd=Decimal("20.0000"),
            scenario_count=2,
        )
        AgentFixRun.no_workspace_objects.filter(id=a1.id).update(
            state=State.NO_IMPROVEMENT
        )

        a2 = _fix_run(source_run, state=State.RUNNING)
        a2_chk = _check(a2, label="a2-chk")
        HostedHarnessJob.no_workspace_objects.filter(id=a2_chk.id).update(
            state="completed",
            fix_cost_usd=Decimal("0.2000"),
            scenario_count=2,
        )
        AgentFixRun.no_workspace_objects.filter(id=a2.id).update(
            attempt_of=a1, state=State.NO_IMPROVEMENT
        )

        a3 = _fix_run(source_run, state=State.RUNNING, budget_usd=25.0)
        AgentFixRun.no_workspace_objects.filter(id=a3.id).update(attempt_of=a2)
        _check(a3, label="a3-live")
        AgentFixRun.no_workspace_objects.filter(id=a3.id).update(
            request={**a3.request, "budget_usd": 0.05}
        )

        env2 = _environment(user, workspace, "fix-env-2", storage)
        _proved_on(env2, env2.environment_version)
        run2 = _run(env2, key="source-2")
        a2_retry = _fix_run(run2, state=State.RUNNING, budget_usd=25.0)
        AgentFixRun.no_workspace_objects.filter(id=a2_retry.id).update(retried_from=a2)
        _check(a2_retry, label="a2-retry-live")
        AgentFixRun.no_workspace_objects.filter(id=a2_retry.id).update(
            request={**a2_retry.request, "budget_usd": 0.05}
        )

        expected_active = org_epoch_quota_usage(source_run.organization_id)
        with CaptureQueriesContext(connection) as q_fast:
            actual_active = _org_epoch_quota_usage_fast(source_run.organization_id)
        assert actual_active == expected_active
        # O(1) batched queries for active runs (not N+1 per active run).
        assert len(q_fast) <= 12

    def test_brief_avoids_duplicate_reads_and_warm_archive_fetches(
        self, auth_client, source_run, base_source
    ):
        cache.clear()
        commit = "c" * 40
        source = {
            **((source_run.payload or {}).get("source") or {}),
            "kind": "github",
            "repository": "acme/agent",
            "commit_sha": commit,
            "visibility": "public",
        }
        HostedHarnessJob.no_workspace_objects.filter(id=source_run.id).update(
            payload={**(source_run.payload or {}), "source": source}
        )
        source_run.refresh_from_db()
        CodeArchive.no_workspace_objects.create(
            organization_id=source_run.organization_id,
            workspace_id=source_run.workspace_id,
            repository="acme/agent",
            commit_sha=commit,
            object_key="code-archives/test/public.tar.gz",
            sha256="b" * 64,
            size_bytes=123,
        )

        with (
            patch(
                "simulate.selectors.agent_fix.org_epoch_quota_usage",
                side_effect=AssertionError(
                    "brief must not call slow org_epoch_quota_usage"
                ),
            ),
            patch(
                "simulate.selectors.agent_fix_outside.scenario_results",
                wraps=fix_selectors.scenario_results,
            ) as scenario_spy,
            patch(
                "simulate.selectors.agent_fix_outside.source_run_usage",
                wraps=fix_selectors.source_run_usage,
            ) as usage_spy,
        ):
            with CaptureQueriesContext(connection) as q_cold:
                cold = auth_client.get(
                    f"{EPOCHS}/coding-agent-brief/",
                    {"source_run_id": str(source_run.test_execution_id)},
                )
            assert cold.status_code == 200, cold.content
            assert scenario_spy.call_count == 1
            assert usage_spy.call_count == 1
            assert base_source.return_value.acquire.call_count == 1
            assert len(q_cold) <= 65

            with CaptureQueriesContext(connection) as q_warm:
                warm = auth_client.get(
                    f"{EPOCHS}/coding-agent-brief/",
                    {"source_run_id": str(source_run.test_execution_id)},
                )
            assert warm.status_code == 200, warm.content
            assert warm.json() == cold.json()
            assert scenario_spy.call_count == 2
            assert usage_spy.call_count == 2
            assert base_source.return_value.acquire.call_count == 1
            assert len(q_warm) <= len(q_cold)

    def test_archive_file_paths_matches_archive_files_and_validates_limits(
        self, settings
    ):
        nested = {
            "./agent.py": b"PROMPT = ''\n",
            "source/prompts/system.md": b"be kind\n",
            "tools/billing.py": b"def ok(): return True\n",
        }
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name, content in nested.items():
                info = tarfile.TarInfo(name)
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
        body = buf.getvalue()
        assert _archive_file_paths(body) == sorted(archive_files(body))

        with pytest.raises(HostedHarnessError) as truncated_exc:
            _archive_file_paths(body[: len(body) // 2])
        assert truncated_exc.value.code == "fix_tree_invalid"

        bad_buf = io.BytesIO()
        with tarfile.open(fileobj=bad_buf, mode="w:gz") as tar:
            info = tarfile.TarInfo("source/../escape.py")
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
        with pytest.raises(HostedHarnessError) as bad_path_exc:
            _archive_file_paths(bad_buf.getvalue())
        assert bad_path_exc.value.code == "fix_tree_invalid"

        empty_buf = io.BytesIO()
        with tarfile.open(fileobj=empty_buf, mode="w:gz"):
            pass
        with pytest.raises(HostedHarnessError) as empty_exc:
            _archive_file_paths(empty_buf.getvalue())
        assert empty_exc.value.code == "fix_tree_empty"

        settings.AGENT_FIX_MAX_TREE_FILES = 1
        with pytest.raises(HostedHarnessError) as limit_exc:
            _archive_file_paths(body)
        assert limit_exc.value.code == "fix_tree_too_large"

    def test_source_archive_cache_is_tenant_scoped_and_enforces_private_github_disconnect_e2e(
        self, auth_client, source_run, base_source
    ):
        cache.clear()
        sha = "a" * 64
        commit = "1" * 40
        CodeArchive.no_workspace_objects.create(
            organization_id=source_run.organization_id,
            workspace_id=source_run.workspace_id,
            repository="org/private-agent",
            commit_sha=commit,
            object_key="code-archives/test/private.tar.gz",
            sha256=sha,
            size_bytes=123,
        )
        private_source = {
            **((source_run.payload or {}).get("source") or {}),
            "kind": "github",
            "repository": "org/private-agent",
            "commit_sha": commit,
            "visibility": "private",
            "installation_id": "inst-999",
        }
        HostedHarnessJob.no_workspace_objects.filter(id=source_run.id).update(
            payload={**(source_run.payload or {}), "source": private_source}
        )
        source_run.refresh_from_db()

        with patch(
            "simulate.selectors.agent_fix_outside.installation_connected",
            return_value=True,
        ):
            key_a = _source_archive_cache_key(source_run)
            assert key_a is not None
            source_run.payload = {
                **(source_run.payload or {}),
                "source": {**private_source, "installation_id": "inst-888"},
            }
            key_b = _source_archive_cache_key(source_run)
            assert key_b is not None and key_b != key_a
            source_run.payload = {
                **(source_run.payload or {}),
                "source": private_source,
            }

            r1 = auth_client.get(
                f"{EPOCHS}/coding-agent-brief/",
                {"source_run_id": str(source_run.test_execution_id)},
            )
            assert r1.status_code == 200, r1.content
            assert base_source.return_value.acquire.call_count == 1
            r2 = auth_client.get(
                f"{EPOCHS}/coding-agent-brief/",
                {"source_run_id": str(source_run.test_execution_id)},
            )
            assert r2.status_code == 200, r2.content
            assert base_source.return_value.acquire.call_count == 1

        with patch(
            "simulate.selectors.agent_fix_outside.installation_connected",
            return_value=False,
        ):
            assert _source_archive_cache_key(source_run) is None
            base_source.return_value.acquire.side_effect = HostedHarnessError(
                "github_disconnected", "Reconnect GitHub", status_code=409
            )
            r3 = auth_client.get(
                f"{EPOCHS}/coding-agent-brief/",
                {"source_run_id": str(source_run.test_execution_id)},
            )
            assert r3.status_code == 200, r3.content
            body = r3.json()
            assert body["files"] == []
            assert body["blocked"] is not None
            assert body["blocked"]["code"] == "github_installation_not_connected"

    def test_uploaded_archive_source_hits_tenant_scoped_warm_cache(
        self, auth_client, source_run, base_source
    ):
        cache.clear()
        artifact_id = f"src-{uuid4().hex[:12]}"
        archive_source = {
            **((source_run.payload or {}).get("source") or {}),
            "kind": "archive",
            "archive_artifact_id": artifact_id,
        }
        HostedHarnessJob.no_workspace_objects.filter(id=source_run.id).update(
            payload={**(source_run.payload or {}), "source": archive_source}
        )
        source_run.refresh_from_db()

        key_a = _source_archive_cache_key(source_run)
        assert key_a is not None and ":up:" in key_a
        # Tenant scoping: changing organization_id or workspace_id changes the key.
        orig_org = source_run.organization_id
        source_run.organization_id = uuid4()
        key_other_org = _source_archive_cache_key(source_run)
        source_run.organization_id = orig_org
        assert key_other_org is not None and key_other_org != key_a

        cold = auth_client.get(
            f"{EPOCHS}/coding-agent-brief/",
            {"source_run_id": str(source_run.test_execution_id)},
        )
        assert cold.status_code == 200, cold.content
        assert cold.json()["files"] == sorted(BASE)
        assert base_source.return_value.acquire.call_count == 1

        warm = auth_client.get(
            f"{EPOCHS}/coding-agent-brief/",
            {"source_run_id": str(source_run.test_execution_id)},
        )
        assert warm.status_code == 200, warm.content
        assert warm.json() == cold.json()
        assert base_source.return_value.acquire.call_count == 1


SHOWN_TIERS = ("static", "target")


def _detail(name, held):
    """A tier's detail: the static and target tiers run on what the coder was given, every
    other tier on the held-back cases too, so the engine names them there."""
    return f"{name}: 3 of 4" if name in SHOWN_TIERS else f"{name} on {held}"


def _verdict(held):
    """A rejected final check that names ``held`` wherever an engine's verdict can."""
    return {
        "accepted": False,
        "reason": f"must-pass: {held} refunded went down",
        "target_pass_rate": [0.1, 0.9],
        "held_back_pass_rate": [0.2, 0.4],
        "must_pass_regressions": [f"{held}: refunded", f"{SEEN}: greeted"],
        "must_pass_within_noise": [f"{held}: greeted"],
        "tiers": [
            {
                "name": name,
                "status": "failed" if name == "must-pass" else "passed",
                "detail": _detail(name, held),
                "parts": [
                    {"name": "one", "status": "passed", "detail": _detail(name, held)}
                ],
            }
            for name in VERDICT_TIERS
        ],
    }


class TestVerdict:
    def test_the_held_back_tiers_read_as_a_status_only(self, auth_client, source_run):
        attempt = AgentFixRun.no_workspace_objects.get(
            id=_submit(auth_client, source_run).json()["id"]
        )
        candidate = _add(_running(attempt))
        AgentFixCandidate.no_workspace_objects.filter(id=candidate.id).update(
            outcome="rejected", verdict=_verdict(HELD)
        )
        AgentFixRun.no_workspace_objects.filter(id=attempt.id).update(
            request={
                **attempt.request,
                "target_scenario_keys": KEYS,
                "held_back_scenario_keys": [HELD],
            },
            report={
                "ending": "no_improvement",
                "summary": f"no_improvement: {HELD} did not hold",
                "winner_candidate_id": None,
            },
        )
        close_fix_run(attempt.id, State.NO_IMPROVEMENT)

        response = auth_client.get(f"{EPOCHS}/{attempt.id}/verdict/")

        assert response.status_code == 200, response.content
        body = response.json()
        assert HELD not in json.dumps(body)
        assert {tier["name"]: tier["detail"] for tier in body["tiers"]} == {
            name: _detail(name, HELD) if name in SHOWN_TIERS else ""
            for name in VERDICT_TIERS
        }
        # The closing summary joins every failed tier's detail: a candidate's is not served.
        assert body["summary"] == ""
        assert body["must_pass_regressions"] == [f"{SEEN}: greeted"]
        assert (
            body["number"],
            body["state"],
            body["step"],
            body["ending"],
            body["patch_available"],
        ) == (1, "no_improvement", "done", "no_improvement", True)

    def test_a_static_refusal_reads_from_the_report_alone(
        self, auth_client, source_run
    ):
        # The engine's static checks refuse before any candidate is uploaded.
        attempt = AgentFixRun.no_workspace_objects.get(
            id=_submit(auth_client, source_run).json()["id"]
        )
        AgentFixRun.no_workspace_objects.filter(id=attempt.id).update(
            report={
                "ending": "no_improvement",
                "summary": "no_improvement: rejected at the static tier: agent.py does"
                " not parse",
                "winner_candidate_id": None,
            }
        )
        close_fix_run(attempt.id, State.NO_IMPROVEMENT)

        body = auth_client.get(f"{EPOCHS}/{attempt.id}/verdict/").json()

        assert body["summary"].endswith("agent.py does not parse")
        # The static check's refusal is said as its own tier, so a reader never takes
        # another unchecked ending for one; and it is a verdict, so it counts.
        assert (
            body["tiers"],
            body["counted"],
            body["must_pass_regressions"],
            body["patch_available"],
        ) == (
            [{"name": "static", "status": "failed", "detail": body["summary"]}],
            True,
            [],
            False,
        )
        assert body["pull_request_url"] == ""
        read = auth_client.get(f"{EPOCHS}/{attempt.id}/").json()
        assert read["report"]["summary"] == body["summary"]

    @pytest.mark.parametrize(
        ("state", "candidate"),
        [
            (State.FAILED, False),
            (State.FAILED, True),
            (State.OUT_OF_BUDGET, False),
            (State.OUT_OF_TIME, False),
            (State.NOT_REPRODUCED, False),
            (State.STOPPED, True),
        ],
        ids=[
            "failed-on-our-side",
            "failed-with-a-candidate",
            "out-of-budget",
            "out-of-time",
            "not-reproduced",
            "stopped",
        ],
    )
    def test_only_the_static_check_s_refusal_reads_as_one(
        self, auth_client, source_run, state, candidate
    ):
        """An attempt that ended unchecked, a candidate upload that failed on our side
        included, never reads as a refusal of the change."""
        attempt = AgentFixRun.no_workspace_objects.get(
            id=_submit(auth_client, source_run).json()["id"]
        )
        if candidate:
            AgentFixCandidate.no_workspace_objects.create(
                fix_run=attempt,
                attempt=1,
                agent_version_id=attempt.base_agent_version_id,
                patch_object_key="k",
            )
        AgentFixRun.no_workspace_objects.filter(id=attempt.id).update(
            # A Stop is the platform's: the engine reports no ending for it.
            report={
                "ending": None if state == State.STOPPED else state,
                "summary": "",
                "winner_candidate_id": None,
            }
        )
        close_fix_run(
            attempt.id,
            state,
            failure={"code": "fix_engine_failed", "message": "x"}
            if state == State.FAILED
            else None,
        )

        body = auth_client.get(f"{EPOCHS}/{attempt.id}/verdict/").json()

        assert body["tiers"] == []
        assert body["counted"] is False

    def test_an_engine_epoch_has_no_attempt_verdict(self, auth_client, source_run):
        fix_run = _fix_run(source_run, state=State.NO_IMPROVEMENT)

        response = auth_client.get(f"{EPOCHS}/{fix_run.id}/verdict/")

        assert response.status_code == 404


class TestOldEngineTemplate:
    """An engine template from before verify mode ignores the outside candidate: it
    proposes its own and calls a model. Both are refused, so it stops."""

    @pytest.fixture
    def attempt(self, auth_client, source_run):
        fix_run = AgentFixRun.no_workspace_objects.get(
            id=_submit(auth_client, source_run).json()["id"]
        )
        return _armed(_running(fix_run))

    @pytest.mark.parametrize(
        ("files", "number", "code"),
        [
            (
                {**FIXED, "agent.py": b"PROMPT = 'mine'\n"},
                "1",
                "fix_outside_tree_mismatch",
            ),
            (FIXED, "2", "fix_outside_attempt_invalid"),
        ],
        ids=["another-tree", "another-attempt"],
    )
    def test_a_candidate_other_than_the_submitted_tree_is_refused(
        self, api_client, attempt, files, number, code
    ):
        response = _engine(
            api_client,
            "post",
            attempt,
            "candidates/",
            data={
                "attempt": number,
                "tree": SimpleUploadedFile("t.tar.gz", _tree(files)),
            },
            format="multipart",
        )

        assert (response.status_code, response.json()["error"]) == (422, code)
        assert not attempt.candidates.exists()

    def test_a_relaunch_gets_the_candidate_and_check_runs_it_made(
        self, api_client, attempt
    ):
        def upload():
            with ExitStack() as stack:
                for one in _passing():
                    stack.enter_context(one)
                return _engine(
                    api_client,
                    "post",
                    attempt,
                    "candidates/",
                    data={
                        "attempt": "1",
                        "tree": SimpleUploadedFile("t.tar.gz", _tree(FIXED)),
                    },
                    format="multipart",
                )

        first, again = upload(), upload()

        assert (first.status_code, again.status_code) == (201, 201), again.content
        assert first.json()["candidate_id"] == again.json()["candidate_id"]
        assert attempt.candidates.count() == 1
        assert _check(attempt, label="baseline-r1").id == (
            _check(attempt, label="baseline-r1").id
        )

    @pytest.mark.django_db(transaction=True)
    def test_a_model_call_is_refused_without_reaching_the_gateway(
        self, api_client, attempt
    ):
        with patch.object(httpx.AsyncClient, "post", new_callable=AsyncMock) as gateway:
            response = _engine(
                api_client,
                "post",
                attempt,
                "v1/chat/completions",
                data={"model": ENGINE_MODEL, "messages": []},
                format="json",
            )

        assert (response.status_code, response.json()["error"]) == (
            422,
            "fix_verify_only_no_models",
        )
        gateway.assert_not_called()

    def test_the_engine_reads_the_submitted_tree(self, api_client, attempt):
        response = _engine(api_client, "get", attempt, "submitted/")

        assert response.status_code == 200
        assert response["Content-Type"] == "application/gzip"
        assert engine.archive_files(response.content) == FIXED

    def test_an_engine_epoch_has_no_submitted_tree(self, api_client, source_run):
        fix_run = _armed(_fix_run(source_run))

        response = _engine(api_client, "get", fix_run, "submitted/")

        assert (response.status_code, response.json()["error"]) == (404, "not_found")


@pytest.fixture
def planted(source_run):
    """An Epoch the engine made, with its held-back case named in every field a read of it
    can carry: the request, the report, and its candidate's verdict and override."""
    fix_run = _fix_run(source_run)
    candidate = _candidate(fix_run)
    AgentFixCandidate.no_workspace_objects.filter(id=candidate.id).update(
        outcome="rejected", verdict=_verdict(HELD)
    )
    AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
        state=State.NO_IMPROVEMENT,
        request={
            **fix_run.request,
            "target_scenario_keys": KEYS,
            "held_back_scenario_keys": [HELD],
            "variation_parents": {f"{HELD}-v1": HELD},
        },
        plan={
            "target": 1,
            "held_back": 1,
            "must_pass": 1,
            "max_candidates": 1,
            "repeats": 3,
            "baseline_spread_pts": 0,
        },
        report={
            "ending": "no_improvement",
            "summary": f"no_improvement: repeats: {HELD} at 33%, 67%; baseline 17%",
            "winner_candidate_id": None,
        },
    )
    return fix_run


class TestHeldBackOnlyInASession:
    @pytest.mark.parametrize(
        "client", ["auth_client", "key_client"], ids=["mcp", "key"]
    )
    def test_a_read_that_is_not_a_session_names_no_held_back_case(
        self, request, planted, client
    ):
        client = request.getfixturevalue(client)

        one = client.get(f"{EPOCHS}/{planted.id}/")
        page = client.get(f"{EPOCHS}/", {"environment_id": str(planted.environment_id)})

        for response in (one, page):
            assert response.status_code == 200, response.content
            text = json.dumps(response.json())
            assert HELD not in text
            assert "33%" not in text
        body = one.json()
        assert body["request"]["target_scenario_keys"] == [SEEN]
        verdict = body["candidates"][0]["verdict"]
        assert verdict["must_pass_regressions"] == [f"{SEEN}: greeted"]
        assert verdict["held_back_pass_rate"] is None
        assert verdict["reason"] == "must-pass: failed"
        assert body["candidates"][0]["override"]["regressions"] == [f"{SEEN}: greeted"]

    def test_an_mcp_tool_call_names_no_held_back_case(self, auth_client, planted):
        response = auth_client.post(
            "/mcp/internal/tool-call/",
            {"tool_name": "get_epoch", "params": {"id": str(planted.id)}},
            format="json",
        )

        assert response.status_code == 200, response.content
        text = json.dumps(response.json())
        assert SEEN in text
        assert HELD not in text

    def test_a_signed_in_session_still_marks_the_held_back_cases(
        self, browser_client, planted
    ):
        response = browser_client.get(f"{EPOCHS}/{planted.id}/")

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["request"]["held_back_scenario_keys"] == [HELD]
        assert body["request"]["target_scenario_keys"] == KEYS
        verdict = body["candidates"][0]["verdict"]
        assert verdict["must_pass_regressions"] == [
            f"{HELD}: refunded",
            f"{SEEN}: greeted",
        ]
        assert verdict["held_back_pass_rate"] == [0.2, 0.4]
        assert "33%" in body["report"]["summary"]
        assert (
            body["candidates"][0]["override"]["regressions"]
            == verdict["must_pass_regressions"]
        )

    @staticmethod
    def _name_scenarios_and_checks(fix_run, held_name, seen_name, held_what, seen_what):
        suite_version_id = (
            fix_run.suite_version_id or fix_run.source_run.suite_version_id
        )
        for key, label in ((HELD, held_name), (SEEN, seen_name)):
            member = HarnessSuiteMember.no_workspace_objects.get(
                suite_version_id=suite_version_id,
                scenario_key=key,
            )
            HarnessSuiteMember.no_workspace_objects.filter(id=member.id).update(
                content={**(member.content or {}), "name": label}
            )
            HostedHarnessScenario.no_workspace_objects.filter(
                id=member.scenario_id
            ).update(name=label)
        HostedHarnessStageOutput.no_workspace_objects.filter(
            job=fix_run.environment, kind="sub_goals"
        ).delete()
        HostedHarnessStageOutput.no_workspace_objects.create(
            job=fix_run.environment,
            title="Sub-goals",
            kind="sub_goals",
            data={
                "sub_goals": [
                    {"name": "refunded", "what": held_what},
                    {"name": "greeted", "what": seen_what},
                ]
            },
        )
        names = FixNames(fix_run)
        assert names.scenarios[HELD] == held_name
        assert names.scenarios[SEEN] == seen_name
        assert names.checks["refunded"] == held_what
        assert names.checks["greeted"] == seen_what

    @staticmethod
    def _describe_and_commit_message(candidate):
        patch_bytes = (
            b"diff --git a/agent.py b/agent.py\n"
            b"--- a/agent.py\n+++ a/agent.py\n"
            b"@@ -1 +1 @@\n-x\n+y\n"
        )
        done = EvalReview(grading=EvalGrading.DONE, compared=1)
        tree_sha = "a" * 40
        commit_sha = "b" * 40
        created = []

        def fake_create(repository, kind, token, **payload):
            created.append((kind, payload))
            if kind == "trees":
                return {"sha": tree_sha}
            return {"sha": commit_sha, "verification": {"verified": True}}

        with (
            patch.object(agent_fix_github, "eval_review", return_value=done),
            patch.object(agent_fix_github, "github_checkout", return_value={}),
            patch.object(
                agent_fix_github.subprocess,
                "run",
                return_value=SimpleNamespace(
                    returncode=0, stdout=f"{tree_sha}\n".encode(), stderr=b""
                ),
            ),
            patch.object(agent_fix_github, "_branch_holds", return_value=False),
            patch.object(agent_fix_github, "_tree_entries", return_value=[]),
            patch.object(agent_fix_github, "_create", side_effect=fake_create),
            patch.object(
                agent_fix_github,
                "_api",
                return_value=SimpleNamespace(status_code=201),
            ),
        ):
            title, body = agent_fix_github._description(candidate, patch_bytes)
            agent_fix_github._push(
                "org/repo",
                "c" * 40,
                "epoch/fix-1",
                patch_bytes,
                candidate,
                title,
                body,
                "tok",
            )
        [commit_payload] = [payload for kind, payload in created if kind == "commits"]
        return title, body, commit_payload["message"]

    @pytest.mark.parametrize("mode", ["winner", "overridden"])
    def test_pull_request_and_commit_name_no_held_back_case(self, planted, mode):
        held_name = "Secret billing escalation scenario"
        seen_name = "Visible greeting check scenario"
        held_what = "Issues the secret refund token"
        seen_what = "Greets the caller by name"
        self._name_scenarios_and_checks(
            planted, held_name, seen_name, held_what, seen_what
        )
        candidate = planted.candidates.get()
        verdict = _verdict(HELD)
        if mode == "winner":
            tiers = [
                {**tier, "status": "passed"} if tier["name"] == "must-pass" else tier
                for tier in verdict["tiers"]
            ]
            AgentFixRun.no_workspace_objects.filter(id=planted.id).update(
                state=State.READY,
                report={
                    **(planted.report or {}),
                    "flaky_protected": [
                        {
                            "key": HELD,
                            "name": held_name,
                            "sub_goal": "refunded",
                            "passed": 1,
                            "runs": 3,
                        },
                        {
                            "key": SEEN,
                            "name": seen_name,
                            "sub_goal": "greeted",
                            "passed": 2,
                            "runs": 3,
                        },
                    ],
                },
            )
            AgentFixCandidate.no_workspace_objects.filter(id=candidate.id).update(
                outcome=AgentFixCandidate.Outcome.WINNER,
                override_reason="",
                verdict={
                    **verdict,
                    "accepted": True,
                    "must_pass_regressions": [],
                    "must_pass_within_noise": [
                        f"{HELD}: refunded",
                        f"{SEEN}: greeted",
                    ],
                    "tiers": tiers,
                },
            )
        else:
            AgentFixRun.no_workspace_objects.filter(id=planted.id).update(
                report={
                    **(planted.report or {}),
                    "flaky_protected": [
                        {
                            "key": HELD,
                            "name": held_name,
                            "sub_goal": "refunded",
                            "passed": 1,
                            "runs": 3,
                        },
                        {
                            "key": SEEN,
                            "name": seen_name,
                            "sub_goal": "greeted",
                            "passed": 2,
                            "runs": 3,
                        },
                    ],
                },
            )
            AgentFixCandidate.no_workspace_objects.filter(id=candidate.id).update(
                outcome=AgentFixCandidate.Outcome.REJECTED,
                override_reason="Shipping despite known check",
                verdict={
                    **verdict,
                    "must_pass_within_noise": [f"{HELD}: refunded"],
                },
            )
        candidate = AgentFixCandidate.no_workspace_objects.select_related(
            "fix_run__environment", "fix_run__source_run"
        ).get(id=candidate.id)

        title, body, commit_message = self._describe_and_commit_message(candidate)

        for secret in (
            HELD,
            held_name,
            held_what,
            "20%",
            "40%",
            f"on {HELD}",
            "Held-back pass rate",
        ):
            assert secret not in title
            assert secret not in body
            assert secret not in commit_message
        assert "Target pass rate 10% → 90%." in body
        assert "static: 3 of 4" in body
        assert "target: 3 of 4" in body
        assert seen_name in body
        assert seen_what in body
        if mode == "overridden":
            assert "**Known regression.**" in body
            assert "- 1 other must-pass scenario" in body
            assert "> Shipping despite known check" in body

    def test_pull_request_hides_environment_held_back_cases_on_outside_attempt(
        self, both_failing
    ):
        held_name = "Vault holdout scenario"
        seen_name = "Public greeting scenario"
        held_what = "Confirms vault refund receipt"
        seen_what = "Opens with a warm welcome"
        _key_holds_back(both_failing.environment, [HELD])
        both_failing.environment.refresh_from_db()
        attempt = _attempt(both_failing, 1, state=State.RUNNING, held=())
        self._name_scenarios_and_checks(
            attempt, held_name, seen_name, held_what, seen_what
        )
        submitted_tree = _tree(FIXED)
        with patch.object(engine, "submitted_archive", return_value=submitted_tree):
            candidate = _candidate(attempt, tree=submitted_tree)
        AgentFixRun.no_workspace_objects.filter(id=attempt.id).update(
            state=State.NO_IMPROVEMENT,
            request={
                **attempt.request,
                "variation_parents": {f"{HELD}-v1": HELD},
            },
            plan={
                "target": 1,
                "held_back": 1,
                "must_pass": 1,
                "max_candidates": 1,
                "repeats": 3,
                "baseline_spread_pts": 0,
            },
            report={
                "ending": "no_improvement",
                "summary": f"no_improvement: {HELD} regressed",
                "flaky_protected": [
                    {
                        "key": f"{HELD}-v1",
                        "name": held_name,
                        "sub_goal": "refunded",
                        "passed": 1,
                        "runs": 3,
                    },
                    {
                        "key": SEEN,
                        "name": seen_name,
                        "sub_goal": "greeted",
                        "passed": 2,
                        "runs": 3,
                    },
                ],
            },
        )
        AgentFixCandidate.no_workspace_objects.filter(id=candidate.id).update(
            outcome=AgentFixCandidate.Outcome.REJECTED,
            override_reason="Checked offline by reviewer",
            verdict={
                **_verdict(HELD),
                "must_pass_regressions": [f"{HELD}: refunded"],
                "must_pass_within_noise": [f"{HELD}: refunded", f"{SEEN}: greeted"],
            },
        )
        candidate = AgentFixCandidate.no_workspace_objects.select_related(
            "fix_run__environment", "fix_run__source_run"
        ).get(id=candidate.id)

        title, body, commit_message = self._describe_and_commit_message(candidate)

        for secret in (
            HELD,
            held_name,
            held_what,
            "20%",
            "40%",
            f"on {HELD}",
            "Held-back pass rate",
        ):
            assert secret not in title
            assert secret not in body
            assert secret not in commit_message
        assert "Target pass rate 10% → 90%. A must-pass scenario broke." in body
        assert "- A must-pass scenario\n" in body
        assert seen_name in body
        assert seen_what in body


def _source_route(client, route, test_execution_id):
    """One of the routes that start from a run, asked for ``test_execution_id``."""
    run = {"source_run_id": str(test_execution_id)}
    if route == "brief":
        return client.get(f"{EPOCHS}/coding-agent-brief/", run)
    if route == "launch-options":
        return client.get(f"{EPOCHS}/launch-options/", run)
    if route == "submit":
        return client.post(
            f"{EPOCHS}/coding-agent-attempts/",
            {**run, "tree": SimpleUploadedFile("tree.tar.gz", _tree(FIXED))},
            format="multipart",
        )
    return client.post(
        f"{EPOCHS}/",
        {
            **run,
            "target_scenario_keys": [KEYS[0]],
            "surfaces": ["prompt"],
            "budget_credits": 500,
            "max_minutes": 30,
        },
        format="json",
    )


class TestOnlyAPersonsRuns:
    """An Epoch's own check runs and a verify run are not runs to fix: an attempt on a
    held-back check run would show its coding agent the cases the Epoch held back."""

    @pytest.mark.parametrize("route", ["brief", "submit", "launch-options", "launch"])
    @pytest.mark.parametrize("kind", ["check", "verify"])
    def test_a_run_no_person_started_is_not_found(
        self, auth_client, source_run, environment, route, kind
    ):
        if kind == "check":
            epoch = _fix_run(source_run)
            run = _check(epoch, label="c1-held-back")
        else:
            run = _run(environment, key="verify-run")
            HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
                verify_of=environment
            )
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
            state="completed"
        )
        run.refresh_from_db()

        response = _source_route(auth_client, route, run.test_execution_id)

        assert (response.status_code, response.json()["error"]) == (404, "not_found")
        # The person's own run answers on the same route.
        if route in ("brief", "launch-options"):
            ok = _source_route(auth_client, route, source_run.test_execution_id)
            assert ok.status_code == 200, ok.content


class TestOnlyAPersonShipsOverARefusal:
    @pytest.mark.parametrize(
        "client", ["auth_client", "key_client"], ids=["mcp", "key"]
    )
    @pytest.mark.parametrize("ship", ["make-default", "pull-request"])
    def test_an_override_reason_needs_a_signed_in_person(
        self, request, browser_client, client, ship
    ):
        client = request.getfixturevalue(client)
        url = f"{EPOCHS}/{uuid4()}/candidates/{uuid4()}/{ship}/"
        reason = {"override_reason": "reviewed by hand"}

        refused = client.post(url, reason, format="json")
        plain = client.post(url, {}, format="json")
        person = browser_client.post(url, reason, format="json")

        assert (refused.status_code, refused.json()["error"]) == (
            403,
            "fix_override_needs_person",
        )
        assert refused.json()["message"].startswith("A person decides")
        # Without a reason, and for a person, the route goes on: these ids are unknown.
        assert (plain.status_code, person.status_code) == (404, 404)

    def test_an_mcp_tool_call_cannot_ship_over_a_refusal(self, auth_client):
        response = auth_client.post(
            "/mcp/internal/tool-call/",
            {
                "tool_name": "make_epoch_candidate_default",
                "params": {
                    "id": str(uuid4()),
                    "candidate_id": str(uuid4()),
                    "override_reason": "reviewed by hand",
                },
            },
            format="json",
        )

        # The view refuses a reason; a tool that no longer takes one refuses it first.
        said = json.dumps(response.json())
        assert (
            "fix_override_needs_person" in said
            or "has no input override_reason" in said
        )

    def test_an_override_only_over_held_back_cases_reads_as_not_allowed(
        self, auth_client, browser_client, planted
    ):
        AgentFixCandidate.no_workspace_objects.filter(fix_run=planted).update(
            verdict={**_verdict(HELD), "must_pass_regressions": [f"{HELD}: refunded"]}
        )

        [hidden] = auth_client.get(f"{EPOCHS}/{planted.id}/").json()["candidates"]
        [shown] = browser_client.get(f"{EPOCHS}/{planted.id}/").json()["candidates"]

        assert (hidden["override"]["allowed"], hidden["override"]["regressions"]) == (
            False,
            [],
        )
        assert (shown["override"]["allowed"], shown["override"]["regressions"]) == (
            True,
            [f"{HELD}: refunded"],
        )


class TestScope:
    def test_a_big_run_is_capped_to_what_an_attempt_checks_the_same_each_time(
        self, both_failing
    ):
        def scope():
            return outside_attempt_request(
                both_failing,
                None,
                number=1,
                summary="",
                locked_paths=None,
                budget_credits=100,
                reader=None,
            ).target_scenario_keys

        with patch("simulate.selectors.agent_fix_outside.SCENARIOS_MAX", 1):
            first, again = scope(), scope()

        assert len(first) == 1
        assert first == again
        assert first[0] in KEYS

    def test_a_run_an_attempt_cannot_hold_is_refused_in_plain_words(
        self, auth_client, source_run
    ):
        models = [f"model-{n}" for n in range(51)]
        with patch(
            "simulate.selectors.agent_fix_outside.models_called", return_value=models
        ):
            brief = auth_client.get(
                f"{EPOCHS}/coding-agent-brief/",
                {"source_run_id": str(source_run.test_execution_id)},
            )
            submitted = _submit(auth_client, source_run)

        assert brief.status_code == 200, brief.content
        assert brief.json()["blocked"]["code"] == "fix_attempt_scope_invalid"
        assert (submitted.status_code, submitted.json()["error"]) == (
            422,
            "fix_attempt_scope_invalid",
        )


class TestEndingWords:
    def test_a_failed_engine_s_own_words_are_not_served(self, auth_client, source_run):
        attempt = AgentFixRun.no_workspace_objects.get(
            id=_submit(auth_client, source_run).json()["id"]
        )
        AgentFixRun.no_workspace_objects.filter(id=attempt.id).update(
            report={
                "ending": "failed",
                "summary": "failed: TypeError at /opt/agent-improvement/improve.mjs:12",
                "winner_candidate_id": None,
            }
        )
        words = "the engine hit an error it could not recover from"
        close_fix_run(
            attempt.id,
            State.FAILED,
            failure={"code": "fix_engine_failed", "message": words},
        )

        verdict = auth_client.get(f"{EPOCHS}/{attempt.id}/verdict/").json()
        read = auth_client.get(f"{EPOCHS}/{attempt.id}/").json()

        assert verdict["summary"] == read["report"]["summary"] == words


# Only the held-back case failed this sub-goal: naming it shows what that case tests.
HELD_ONLY_SUB_GOAL = "refunded"


@pytest.fixture
def held_everywhere(both_failing):
    """An outside attempt with its held-back case stored in every place an Epoch keeps
    one: its request (targets, split, variations, evidence, failing sub-goals), its frozen
    plan and noise, its report and flaky rows, and its candidate's verdict and override."""
    attempt = _attempt(both_failing, 1, held=[HELD])
    AgentFixCandidate.no_workspace_objects.create(
        fix_run=attempt,
        attempt=1,
        agent_version_id=attempt.base_agent_version_id,
        patch_object_key="k",
        outcome="rejected",
        verdict=_verdict(HELD),
    )
    AgentFixRun.no_workspace_objects.filter(id=attempt.id).update(
        request={
            **attempt.request,
            "failing_sub_goals": [HELD_ONLY_SUB_GOAL, "greeted"],
            "variation_parents": {f"{HELD}-v1": HELD},
            "evidence": [
                {
                    "import_id": str(uuid4()),
                    "source_kind": "session",
                    "source_ids": [f"trace-of-{HELD}", "trace-of-seen"],
                    "scenario_keys": [HELD, SEEN],
                }
            ],
        },
        plan={
            "target": 1,
            "held_back": 1,
            "must_pass": 1,
            "max_candidates": 1,
            "repeats": 3,
            "baseline_spread_pts": 17,
        },
        diagnosis={"causes": ["It greets after the order, not before"]},
        report={
            "ending": "no_improvement",
            "summary": f"no_improvement: repeats: {HELD} at 33%, 67%",
            "winner_candidate_id": None,
            "flaky_protected": [
                {
                    "key": SEEN,
                    "name": None,
                    "sub_goal": "greeted",
                    "passed": 2,
                    "runs": 3,
                }
            ],
        },
    )
    # The run that checked the candidate on the held-back case: its calls are that case's.
    # A check run starts only while its Epoch runs; the attempt then ends as it was.
    _check(_running(attempt), label="c1-held-back", keys=(HELD,))
    AgentFixRun.no_workspace_objects.filter(id=attempt.id).update(
        state=State.NO_IMPROVEMENT, finished_at=timezone.now()
    )
    attempt.refresh_from_db()
    return attempt


def _held_back_check_run(attempt):
    run = HostedHarnessJob.no_workspace_objects.get(
        fix_run=attempt, fix_label="c1-held-back"
    )
    # Without its execution the reads below prove nothing.
    assert run.test_execution_id
    return run


class TestNoHeldBackCaseInAnyRead:
    """Every read a coding agent can make, serialized whole: the guard for the next
    field that carries a held-back case."""

    def _reads(self, client, attempt):
        source = str(attempt.source_run.test_execution_id)
        return {
            "detail": client.get(f"{EPOCHS}/{attempt.id}/"),
            "list": client.get(
                f"{EPOCHS}/", {"environment_id": attempt.environment_id}
            ),
            "verdict": client.get(f"{EPOCHS}/{attempt.id}/verdict/"),
            # The brief holds back only what its caller cannot read: nothing from these
            # (TestACallerThatReadsEveryCase); a coding agent's key reads it below.
            "launch-options": client.get(
                f"{EPOCHS}/launch-options/", {"source_run_id": source}
            ),
        }

    @pytest.mark.parametrize(
        ("tool", "params"),
        [
            ("get_epoch_launch_options", {"source_run_id": "source"}),
            ("get_epoch", {"id": "attempt"}),
            ("get_epoch_attempt_verdict", {"id": "attempt"}),
        ],
    )
    def test_an_mcp_tool_call_carries_no_held_back_case(
        self, auth_client, held_everywhere, tool, params
    ):
        ids = {
            "source": str(held_everywhere.source_run.test_execution_id),
            "attempt": str(held_everywhere.id),
        }
        response = auth_client.post(
            "/mcp/internal/tool-call/",
            {
                "tool_name": tool,
                "params": {name: ids[one] for name, one in params.items()},
            },
            format="json",
        )

        assert response.status_code == 200, response.content
        text = json.dumps(response.json())
        assert HELD not in text
        assert HELD_ONLY_SUB_GOAL not in text
        name = _read_name(held_everywhere, HELD)
        assert name
        assert name not in text
        assert response.json()["result"]["is_error"] is False

    @pytest.mark.parametrize(
        "client", ["auth_client", "key_client"], ids=["mcp", "key"]
    )
    def test_a_read_that_is_not_a_session_carries_no_held_back_case(
        self, request, held_everywhere, client
    ):
        reads = self._reads(request.getfixturevalue(client), held_everywhere)

        # The name the reads would give it; a blank one would prove nothing below.
        name = _read_name(held_everywhere, HELD)
        assert name
        held_run = _held_back_check_run(held_everywhere)
        for read, response in reads.items():
            assert response.status_code == 200, (read, response.content)
            text = json.dumps(response.json())
            assert HELD not in text, read
            assert f"trace-of-{HELD}" not in text, read
            assert HELD_ONLY_SUB_GOAL not in text, read
            assert name not in text, read
            # Nor a way to the calls of the run that checked it.
            assert str(held_run.test_execution_id) not in text, read
        # The reads still carry the case the coding agent was given, by key and name.
        detail = reads["detail"].json()
        assert SEEN in json.dumps(detail)
        assert detail["scenario_names"] == {SEEN: _read_name(held_everywhere, SEEN)}
        # Its candidate's words are made without the held-back case's result.
        [wording] = [one["wording"] for one in detail["candidates"]]
        assert wording["headline"].startswith("Target pass rate")
        options = reads["launch-options"].json()
        assert [one["key"] for one in options["scenarios"]] == [SEEN]
        assert options["suggested"]["target_scenario_keys"] == [SEEN]

    def test_hidden_launch_options_recomputes_excluded_without_sub_goal_count(self):
        options = LaunchOptions(
            source_run=LaunchSourceRun(
                id="run-1", number=1, state="completed", finished_at=None
            ),
            environment=LaunchEnvironment(id="env-1", name="Support", version=1),
            agent=None,
            scenarios=[
                LaunchScenario(
                    key="seen-eval-fail",
                    name="Seen eval fail",
                    passed=False,
                    failing_sub_goals=[],
                ),
                LaunchScenario(
                    key="held-eval-fail",
                    name="Held eval fail",
                    passed=False,
                    failing_sub_goals=[],
                ),
                LaunchScenario(
                    key="seen-subgoal-fail",
                    name="Seen subgoal fail",
                    passed=False,
                    failing_sub_goals=["refunded"],
                ),
            ],
            suggested=LaunchSuggested(
                target_scenario_keys=["seen-subgoal-fail"],
                protected_scenario_keys=[],
            ),
            surfaces=[],
            defaults=LaunchDefaults(
                surfaces=["prompt"],
                budget_credits=100,
                max_minutes=30,
                allowed_models=[],
                agent_cost_metered=False,
                agent_calls_unmeasured=False,
                reply_latency_margin_pct=0,
                cost_margin_pct=0,
            ),
            limits=LaunchLimits(
                budget_credits_max=1000,
                max_minutes_max=120,
                scenarios_min=1,
                cases_min=1,
                variations_per_case=3,
                verified_cases_min=1,
                scenarios_max=50,
            ),
            held_back_scenario_keys=["held-eval-fail"],
            ship=None,
            excluded_without_sub_goal_count=2,
        )

        hidden = hidden_launch_options(options, {"held-eval-fail"})

        assert [one.key for one in hidden.scenarios] == [
            "seen-eval-fail",
            "seen-subgoal-fail",
        ]
        assert hidden.excluded_without_sub_goal_count == 1

    def test_a_coding_agent_key_reads_its_loop_without_a_held_back_case(
        self, coding_client, held_everywhere
    ):
        _sent_by_key(held_everywhere)
        reads = {
            "brief": _brief(coding_client, held_everywhere.source_run),
            "verdict": coding_client.get(f"{EPOCHS}/{held_everywhere.id}/verdict/"),
        }

        name = _read_name(held_everywhere, HELD)
        assert name
        held_run = _held_back_check_run(held_everywhere)
        for read, response in reads.items():
            assert response.status_code == 200, (read, response.content)
            text = json.dumps(response.json())
            assert HELD not in text, read
            assert HELD_ONLY_SUB_GOAL not in text, read
            assert name not in text, read
            assert str(held_run.test_execution_id) not in text, read

    def test_a_coding_agent_key_is_refused_the_epoch_read(
        self, api_client, user, held_everywhere
    ):
        """The Epoch read is off CODING_AGENT_ROUTES, so the key that runs beside the
        agent being fixed never reads it, held back or not."""
        key = OrgApiKey.no_workspace_objects.create(
            name="coding agent",
            organization=held_everywhere.organization,
            workspace=held_everywhere.workspace,
            type="coding_agent",
            minted_by=user,
            simulation_environment_id=held_everywhere.environment_id,
        )
        path = f"{EPOCHS}/{held_everywhere.id}/"

        response = api_client.get(
            path, HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key
        )

        assert (resolve(path).view_name, "GET") not in CODING_AGENT_ROUTES
        assert response.status_code == 403, response.content
        assert response.json()["code"] == "coding_agent_route_refused"
        assert HELD not in json.dumps(response.json())

    def test_a_signed_in_session_still_sees_them(self, browser_client, held_everywhere):
        detail = browser_client.get(f"{EPOCHS}/{held_everywhere.id}/").json()
        options = browser_client.get(
            f"{EPOCHS}/launch-options/",
            {"source_run_id": str(held_everywhere.source_run.test_execution_id)},
        ).json()

        assert detail["request"]["held_back_scenario_keys"] == [HELD]
        assert str(_held_back_check_run(held_everywhere).test_execution_id) in (
            json.dumps(detail)
        )
        assert HELD_ONLY_SUB_GOAL in detail["request"]["failing_sub_goals"]
        assert detail["scenario_names"][HELD] == _read_name(held_everywhere, HELD)
        # Its candidate's words name it too, and give the held-back pass rate.
        [wording] = [one["wording"] for one in detail["candidates"]]
        assert any(
            _read_name(held_everywhere, HELD) in one for one in wording["caveats"]
        )
        assert wording["headline"].startswith("Held-back pass rate")
        assert {one["key"] for one in options["scenarios"]} == set(KEYS)
        assert set(options["suggested"]["target_scenario_keys"]) == set(KEYS)


def _key_holds_back(environment, keys):
    """The environment's held-back cases, as a coding agent key's first read chooses them:
    ``keys`` of its default suite."""
    environment.refresh_from_db()
    assert environment.suite_version_id
    metadata = dict(environment.payload.get("metadata") or {})
    metadata[HELD_BACK_METADATA_KEY] = {
        "suite_version_id": str(environment.suite_version_id),
        "scenario_keys": list(keys),
        "seen_keys": [key for key in KEYS if key not in keys],
    }
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        payload={**environment.payload, "metadata": metadata}
    )


def _coding_key(user, environment):
    return OrgApiKey.no_workspace_objects.create(
        name=f"coding agent {uuid4().hex[:6]}",
        organization=environment.organization,
        workspace=environment.workspace,
        type="coding_agent",
        minted_by=user,
        simulation_environment_id=environment.id,
    )


def _key_client(key):
    """The key as `fagi` sends it beside the agent being fixed."""
    client = APIClient()
    client.defaults.update(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


@pytest.fixture
def coding_key(user, environment):
    """A coding agent's key on the environment, which holds back HELD from it."""
    _key_holds_back(environment, [HELD])
    return _coding_key(user, environment)


@pytest.fixture
def coding_client(coding_key):
    return _key_client(coding_key)


def _sent_by_key(attempt):
    """``attempt`` as a coding agent key submits it."""
    AgentFixRun.no_workspace_objects.filter(id=attempt.id).update(
        request={
            **attempt.request,
            "outside_candidate": {
                **attempt.request["outside_candidate"],
                "reader": "coding_agent_key",
            },
        }
    )
    attempt.refresh_from_db()
    return attempt


def _brief(client, source_run):
    return client.get(
        f"{EPOCHS}/coding-agent-brief/",
        {"source_run_id": str(source_run.test_execution_id)},
    )


class TestCodingAgentKey:
    """The fix loop on a coding agent's key: the only caller an attempt holds cases back
    from, since it alone cannot read them."""

    def test_the_loop_routes_take_the_key_and_no_other_epoch_read(self):
        attempt = uuid4()
        loop = {
            (resolve(f"{EPOCHS}/coding-agent-brief/").view_name, "GET"),
            (resolve(f"{EPOCHS}/coding-agent-attempts/").view_name, "POST"),
            (resolve(f"{EPOCHS}/{attempt}/verdict/").view_name, "GET"),
        }
        reads = {
            (resolve(f"{EPOCHS}/{attempt}/").view_name, "GET"),
            (resolve(f"{EPOCHS}/").view_name, "GET"),
            (resolve(f"{EPOCHS}/launch-options/").view_name, "GET"),
        }

        assert loop <= set(CODING_AGENT_ROUTES)
        assert not reads & set(CODING_AGENT_ROUTES)

    def test_brief_submit_and_verdict_hold_back_what_the_key_cannot_read(
        self, coding_client, both_failing, storage
    ):
        brief = _brief(coding_client, both_failing)

        assert brief.status_code == 200, brief.content
        body = brief.json()
        assert [one["key"] for one in body["targets"]] == [SEEN]
        assert HELD not in json.dumps(body)
        assert HELD_BACK_RULE in body["instructions"]

        submitted = _submit(coding_client, both_failing)

        assert submitted.status_code == 201, submitted.content
        assert HELD not in json.dumps(submitted.json())
        fix_run = AgentFixRun.no_workspace_objects.get(id=submitted.json()["id"])
        request = FixRequest.model_validate(fix_run.request)
        assert request.held_back_scenario_keys == [HELD]
        assert request.outside_candidate.reader == "coding_agent_key"
        assert HELD not in request.protected_scenario_keys

        verdict = coding_client.get(f"{EPOCHS}/{fix_run.id}/verdict/")

        assert verdict.status_code == 200, verdict.content
        assert HELD not in json.dumps(verdict.json())

    def test_an_attempt_holds_back_only_cases_the_key_cannot_read(
        self, user, environment, both_failing, storage
    ):
        """Both cases failed, and the key reads both: holding one back would check the
        fix on a case its coding agent was given."""
        _key_holds_back(environment, [])
        client = _key_client(_coding_key(user, environment))

        body = _brief(client, both_failing).json()
        submitted = _submit(client, both_failing)

        assert {one["key"] for one in body["targets"]} == set(KEYS)
        assert HELD_BACK_RULE not in body["instructions"]
        assert "This run holds no case back." in body["instructions"]
        assert submitted.status_code == 201, submitted.content
        fix_run = AgentFixRun.no_workspace_objects.get(id=submitted.json()["id"])
        assert fix_run.request["held_back_scenario_keys"] == []

    def test_a_run_whose_every_failing_case_the_key_cannot_read_is_refused(
        self, user, environment, both_failing, storage
    ):
        _key_holds_back(environment, KEYS)
        client = _key_client(_coding_key(user, environment))

        body = _brief(client, both_failing).json()
        submitted = _submit(client, both_failing)

        assert body["blocked"]["code"] == "fix_targets_held_back"
        assert body["targets"] == body["failures"] == []
        assert not any(key in json.dumps(body) for key in KEYS)
        assert submitted.status_code == 422, submitted.content
        assert submitted.json()["error"] == "fix_targets_held_back"
        assert not AgentFixRun.no_workspace_objects.exists()
        # A run the key starts is one its routes cannot read: a person starts it.
        for message in (body["blocked"]["message"], submitted.json()["message"]):
            assert "Ask a person to run the environment again" in message

    def test_a_key_whose_run_had_its_attempts_is_told_a_person_runs_it_again(
        self, coding_client, both_failing
    ):
        previous = None
        for number in range(1, 5):
            previous = _attempt(both_failing, number, previous=previous)

        response = _submit(coding_client, both_failing)

        assert (response.status_code, response.json()["error"]) == (
            409,
            "fix_attempts_used",
        )
        assert "Ask a person to run the environment again" in response.json()["message"]

    @pytest.mark.parametrize("reader", ["coding_agent_key", "coding_agent_mcp", None])
    def test_only_a_coding_agent_is_told_a_person_runs_it_again(self, reader):
        message = attempts_used(4, reader=reader).message

        if reader is None:
            assert message == (
                "This run has had its 4 attempts. Run the environment again, then fix"
                " the new run."
            )
        else:
            assert "Ask a person to run the environment again" in message

    def test_the_key_never_reads_another_callers_verdict(
        self, coding_client, both_failing
    ):
        """Another caller's attempt holds nothing back, so its verdict can name a case
        the key may not read: it reads as not found."""
        attempt = _attempt(both_failing, 1, held=[])
        AgentFixCandidate.no_workspace_objects.create(
            fix_run=attempt,
            attempt=1,
            agent_version_id=attempt.base_agent_version_id,
            patch_object_key="k",
            outcome="rejected",
            verdict=_verdict(HELD),
        )

        response = coding_client.get(f"{EPOCHS}/{attempt.id}/verdict/")

        assert response.status_code == 404, response.content
        assert HELD not in response.content.decode()
        assert (
            coding_client.get(
                f"{EPOCHS}/{_sent_by_key(attempt).id}/verdict/"
            ).status_code
            == 200
        )

    def test_a_passing_case_the_key_cannot_read_stays_out_of_the_loop(
        self, user, environment, source_run, storage
    ):
        """The run's passing case is not one the key reads: it is neither named nor
        protected, and nothing is held back, since the failing one is readable."""
        hidden = KEYS[1]
        _key_holds_back(environment, [hidden])
        client = _key_client(_coding_key(user, environment))

        brief = _brief(client, source_run)
        submitted = _submit(client, source_run)

        assert brief.status_code == 200, brief.content
        assert "This run holds no case back." in brief.json()["instructions"]
        assert submitted.status_code == 201, submitted.content
        fix_run = AgentFixRun.no_workspace_objects.get(id=submitted.json()["id"])
        request = FixRequest.model_validate(fix_run.request)
        assert (request.held_back_scenario_keys, request.protected_scenario_keys) == (
            [],
            [],
        )
        verdict = client.get(f"{EPOCHS}/{fix_run.id}/verdict/")
        assert verdict.status_code == 200, verdict.content
        for read in (brief, submitted, verdict):
            assert hidden not in json.dumps(read.json())

    def test_a_verdict_never_names_a_passing_case_the_key_cannot_read(
        self, user, environment, source_run, storage
    ):
        """The engine's must-pass check guards every case of the run, so a candidate that
        breaks a passing case the key cannot read is named for it, though the attempt
        holds none back: the verdict keeps only checks on cases the key reads."""
        hidden, failing = KEYS[1], KEYS[0]
        _key_holds_back(environment, [hidden])
        client = _key_client(_coding_key(user, environment))
        submitted = _submit(client, source_run)
        assert submitted.status_code == 201, submitted.content
        attempt = AgentFixRun.no_workspace_objects.get(id=submitted.json()["id"])
        assert attempt.request["held_back_scenario_keys"] == []
        candidate = _add(_running(attempt))
        AgentFixCandidate.no_workspace_objects.filter(id=candidate.id).update(
            outcome="rejected",
            verdict={
                "accepted": False,
                "must_pass_regressions": [f"{hidden}: refunded", f"{failing}: greeted"],
                "tiers": [
                    {"name": "static", "status": "passed", "detail": "3 checks"},
                    {
                        "name": "target",
                        "status": "passed",
                        "detail": f"held on {hidden} too",
                    },
                    {"name": "must-pass", "status": "failed", "detail": hidden},
                ],
            },
        )

        verdict = client.get(f"{EPOCHS}/{attempt.id}/verdict/")

        assert verdict.status_code == 200, verdict.content
        body = verdict.json()
        assert hidden not in json.dumps(body)
        assert body["must_pass_regressions"] == [f"{failing}: greeted"]
        assert {tier["name"]: tier["detail"] for tier in body["tiers"]} == {
            "static": "3 checks",
            "target": "",
            "must-pass": "",
        }

    def test_the_case_the_environment_holds_back_is_the_one_the_attempt_does(
        self, user, environment, both_failing, storage
    ):
        """Nothing planted: the key's first call chooses the environment's held-back set
        from its suite, and the attempt holds back exactly those of the run's failing
        cases, so run keys and suite keys name the same cases."""
        client = _key_client(_coding_key(user, environment))

        body = _brief(client, both_failing).json()

        chosen = held_back(HostedHarnessJob.no_workspace_objects.get(id=environment.id))
        assert chosen is not None and chosen.scenario_keys
        shown = {one["key"] for one in body["targets"]}
        assert shown == set(KEYS) - set(chosen.scenario_keys)
        assert shown and not shown & set(chosen.scenario_keys)
        assert HELD_BACK_RULE in body["instructions"]

    def test_an_attempt_another_caller_started_still_hides_the_case_from_the_key(
        self, coding_client, both_failing
    ):
        """A first attempt from a caller that reads every case holds none back; the
        key's next attempt on the same targets still holds back what it cannot read."""
        _attempt(both_failing, 1, held=[])

        body = _brief(coding_client, both_failing).json()

        assert [one["key"] for one in body["targets"]] == [SEEN]
        assert HELD not in json.dumps(body)
        assert HELD_BACK_RULE in body["instructions"]

    def test_a_held_back_case_call_or_transcript_never_reads(
        self, coding_client, held_everywhere
    ):
        """The source run is a person's, and the run that checked the held-back case is
        the Epoch's: neither is a run the key started, so their calls read as not found,
        and the transcript routes are not the key's at all."""
        source = held_everywhere.source_run
        [held_call] = [
            one.call_execution_id
            for one in _executions(source)
            if one.source_scenario.scenario_key == HELD
        ]
        checked = _held_back_check_run(held_everywhere).test_execution_id
        missing = [
            f"/simulate/v3/test-executions/{source.test_execution_id}/calls/",
            f"/simulate/v3/call-executions/{held_call}/",
            f"/simulate/v3/test-executions/{checked}/calls/",
            f"/simulate/test-executions/{source.test_execution_id}/",
        ]
        refused = [
            f"/simulate/call-executions/{held_call}/transcripts/",
            f"/simulate/test-executions/{source.test_execution_id}/transcripts/",
        ]

        for path in missing:
            response = coding_client.get(path)
            assert response.status_code == 404, (path, response.content)
            assert HELD not in response.content.decode(), path
        for path in refused:
            response = coding_client.get(path)
            assert response.status_code == 403, (path, response.content)
            assert response.json()["code"] == "coding_agent_route_refused", path

    def test_a_run_the_key_started_is_no_source(
        self, coding_client, coding_key, both_failing, storage
    ):
        """The key read every call of a run it started: none of its cases is held back."""
        HostedHarnessJob.no_workspace_objects.filter(id=both_failing.id).update(
            payload={
                **both_failing.payload,
                "metadata": {
                    **(both_failing.payload.get("metadata") or {}),
                    "coding_agent_key_id": str(coding_key.id),
                },
            }
        )

        assert _brief(coding_client, both_failing).status_code == 404
        assert _submit(coding_client, both_failing).status_code == 404
        assert not AgentFixRun.no_workspace_objects.exists()

    def test_another_environment_reads_as_not_found(
        self, user, workspace, both_failing, storage
    ):
        attempt = _attempt(both_failing, 1, held=[HELD])
        client = _key_client(_coding_key(user, _versioned(_key_job(workspace))))

        assert _brief(client, both_failing).status_code == 404
        assert _submit(client, both_failing).status_code == 404
        assert client.get(f"{EPOCHS}/{attempt.id}/verdict/").status_code == 404
        assert AgentFixRun.no_workspace_objects.count() == 1


MCP = DjangoAPIExecutor()
EPOCH_ONLY = frozenset({"epoch"})


def _tool(user, workspace, name, scopes, **arguments):
    return MCP.execute_sync(
        registry.get(name),
        arguments,
        MCPRequestContext(user, user.organization, workspace, oauth_scopes=scopes),
    )


class TestAnEpochOnlySignIn:
    """An MCP sign-in granted only a coding agent's tools reads the cases of its
    environment a coding agent's key reads, and every read it has hides the others: an
    outside attempt from it holds back the environment's set. A full-scope sign-in holds
    none back."""

    @pytest.fixture(autouse=True)
    def held(self, environment):
        _key_holds_back(environment, [HELD])

    def test_its_brief_holds_back_the_environment_s_set_and_a_full_sign_in_none(
        self, user, workspace, environment, both_failing
    ):
        source = str(both_failing.test_execution_id)

        epoch_only = _tool(
            user,
            workspace,
            "get_epoch_coding_agent_brief",
            EPOCH_ONLY,
            source_run_id=source,
        )
        environment.refresh_from_db()
        stored = environment.payload["metadata"][HELD_BACK_METADATA_KEY]
        assert FULL_SCOPE_READ_AT not in environment.payload["metadata"]
        assert stored["read_keys"] == [SEEN]
        full = _tool(
            user,
            workspace,
            "get_epoch_coding_agent_brief",
            frozenset({"epoch", "context", "simulation"}),
            source_run_id=source,
        )
        environment.refresh_from_db()
        assert environment.payload["metadata"][FULL_SCOPE_READ_AT]
        stored = environment.payload["metadata"][HELD_BACK_METADATA_KEY]
        assert stored["read_keys"] == [SEEN]

        assert [one["key"] for one in epoch_only["targets"]] == [SEEN]
        assert HELD not in json.dumps(epoch_only, default=str)
        assert HELD_BACK_RULE in epoch_only["instructions"]
        assert {one["key"] for one in full["targets"]} == set(KEYS)
        assert "This run holds no case back." in full["instructions"]

    def test_its_attempt_holds_back_only_the_environment_s_set(self, both_failing):
        """An earlier attempt held SEEN back; the environment shows SEEN to a coding
        agent, so this attempt holds back the environment's set alone."""
        previous = _attempt(both_failing, 1, held=[SEEN])

        request = outside_attempt_request(
            both_failing,
            previous,
            number=2,
            summary="",
            locked_paths=None,
            budget_credits=None,
            reader="coding_agent_mcp",
        )

        assert request.held_back_scenario_keys == [HELD]
        assert request.outside_candidate.reader == "coding_agent_mcp"

    def test_it_reads_its_own_kind_of_verdict_and_no_other(
        self, user, workspace, both_failing
    ):
        other = _attempt(both_failing, 1, held=[])
        AgentFixCandidate.no_workspace_objects.create(
            fix_run=other,
            attempt=1,
            agent_version_id=other.base_agent_version_id,
            patch_object_key="k",
            outcome="rejected",
            verdict=_verdict(HELD),
        )

        with pytest.raises(APIExecutionError) as refused:
            _tool(
                user,
                workspace,
                "get_epoch_attempt_verdict",
                EPOCH_ONLY,
                id=str(other.id),
            )
        AgentFixRun.no_workspace_objects.filter(id=other.id).update(
            request={
                **other.request,
                "held_back_scenario_keys": [HELD],
                "outside_candidate": {
                    **other.request["outside_candidate"],
                    "reader": "coding_agent_mcp",
                },
            }
        )
        own = _tool(
            user, workspace, "get_epoch_attempt_verdict", EPOCH_ONLY, id=str(other.id)
        )

        assert refused.value.status_code == 404
        assert HELD not in json.dumps(own, default=str)

    def test_its_epoch_reads_hide_the_set_even_on_another_callers_attempt(
        self, user, workspace, both_failing
    ):
        """Another caller's attempt holds nothing back, so its own read would name
        HELD; this sign-in's reads hide every case its environment holds back."""
        attempt = _attempt(both_failing, 1, held=[])
        AgentFixCandidate.no_workspace_objects.create(
            fix_run=attempt,
            attempt=1,
            agent_version_id=attempt.base_agent_version_id,
            patch_object_key="k",
            outcome="rejected",
            verdict=_verdict(HELD),
        )

        def reads(scopes):
            return {
                "get": _tool(user, workspace, "get_epoch", scopes, id=str(attempt.id)),
                "list": _tool(
                    user,
                    workspace,
                    "list_epochs",
                    scopes,
                    environment_id=str(attempt.environment_id),
                ),
            }

        for read, body in reads(EPOCH_ONLY).items():
            assert HELD not in json.dumps(body, default=str), read
        # A full sign-in reads the attempt as its own read gives it: HELD is there.
        assert HELD in json.dumps(reads(None)["get"], default=str)


def _send(client, source_run, files, deleted=(), **fields):
    """An attempt sent as its changed files, as the MCP tool sends it."""
    return client.post(
        f"{EPOCHS}/coding-agent-attempts/changes/",
        {
            "source_run_id": str(source_run.test_execution_id),
            "summary": "refund before closing",
            "base_commit": base_commit(source_run),
            "files": [{"path": path, "content": text} for path, text in files.items()],
            "deleted_paths": list(deleted),
            **fields,
        },
        format="json",
    )


REFUND_FIRST = {"agent.py": FIXED["agent.py"].decode()}


class TestSubmitChanges:
    """An outside attempt sent as its changed text files, for a coding agent that can't
    upload a tree: checked as a submitted tree is, with what it changed counted."""

    def test_changed_files_submit_as_the_tree_would(
        self, key_client, both_failing, storage
    ):
        response = _send(key_client, both_failing, REFUND_FIRST)

        assert response.status_code == 201, response.content
        fix_run = AgentFixRun.no_workspace_objects.get(id=response.json()["id"])
        request = FixRequest.model_validate(fix_run.request)
        changed = [one.model_dump() for one in request.outside_candidate.changed_files]
        assert changed == [{"path": "agent.py", "added": 1, "removed": 1}]
        assert (
            response.json()["request"]["outside_candidate"]["changed_files"] == changed
        )
        assert request.outside_candidate.reader is None
        assert request.held_back_scenario_keys == []

    def test_changed_files_keep_the_pinned_link_in_the_submitted_tree(
        self, key_client, both_failing, base_source
    ):
        base_source.return_value.acquire.return_value = (
            _tree(BASE, links={"pkg/alias": "../agent.py"}),
            "",
        )
        response = _send(key_client, both_failing, REFUND_FIRST)

        assert response.status_code == 201, response.content
        fix_run = AgentFixRun.no_workspace_objects.get(id=response.json()["id"])
        body = engine.submitted_archive(fix_run)
        with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as archive:
            alias = archive.getmember("source/pkg/alias")
            assert alias.issym()
            assert alias.linkname == "../agent.py"
        assert _add(_running(fix_run)).changed_files == [["agent.py", 1, 1]]

    def test_a_deleted_file_is_gone_from_the_change(
        self, key_client, both_failing, storage
    ):
        response = _send(key_client, both_failing, {}, deleted=["prompts/system.md"])

        assert response.status_code == 201, response.content
        fix_run = AgentFixRun.no_workspace_objects.get(id=response.json()["id"])
        assert fix_run.request["outside_candidate"]["changed_files"] == [
            {"path": "prompts/system.md", "added": 0, "removed": 1}
        ]

    @pytest.mark.parametrize(
        "files",
        [{"../escape.py": "x"}, {"/etc/agent.py": "x"}, {"a//b.py": "x"}],
        ids=["parent", "absolute", "empty-part"],
    )
    def test_a_path_a_tree_could_not_hold_is_refused(
        self, key_client, both_failing, storage, files
    ):
        response = _send(key_client, both_failing, files)

        assert (response.status_code, response.json()["error"]) == (
            400,
            "fix_tree_invalid",
        ), response.content
        assert not AgentFixRun.no_workspace_objects.exists()

    def test_a_deleted_path_that_is_no_file_of_the_agent_is_refused(
        self, key_client, both_failing, storage
    ):
        """A typo would delete nothing, so the coding agent would read a verdict on a
        change it did not make."""
        response = _send(
            key_client, both_failing, REFUND_FIRST, deleted=["prompts/sytem.md"]
        )

        assert response.status_code == 422, response.content
        assert response.json()["error"] == "fix_deleted_path_unknown"
        assert "prompts/sytem.md" in response.json()["message"]
        assert not AgentFixRun.no_workspace_objects.exists()

    def test_an_unchanged_file_changes_nothing(self, key_client, both_failing, storage):
        response = _send(
            key_client, both_failing, {"agent.py": BASE["agent.py"].decode()}
        )

        assert response.status_code == 422, response.content
        assert response.json()["error"] == "fix_outside_tree_unchanged"

    def test_too_much_is_refused_before_it_is_read(
        self, settings, key_client, both_failing
    ):
        settings.AGENT_FIX_MAX_CHANGES_BYTES = 64

        response = _send(key_client, both_failing, REFUND_FIRST)

        assert response.status_code == 413, response.content
        body = response.json()
        assert body["error"] == "fix_changes_too_large"
        assert "fagi epoch submit" in body["message"]

    def test_the_route_is_off_with_the_deployment_setting(
        self, settings, key_client, both_failing
    ):
        settings.AGENT_FIX_OUTSIDE_ATTEMPTS_ENABLED = False

        response = _send(key_client, both_failing, REFUND_FIRST)

        assert (response.status_code, response.json()["error"]) == (404, "not_found")

    def test_a_coding_agent_key_sends_its_changes_and_holds_back_what_it_cannot_read(
        self, coding_client, both_failing, storage
    ):
        response = _send(coding_client, both_failing, REFUND_FIRST)

        assert response.status_code == 201, response.content
        assert HELD not in json.dumps(response.json())
        fix_run = AgentFixRun.no_workspace_objects.get(id=response.json()["id"])
        assert fix_run.request["held_back_scenario_keys"] == [HELD]


class TestAnEpochOnlySignInSubmits:
    """Through the generated MCP tool, an epoch-only sign-in submits its changed files;
    the attempt holds back the environment's cases it can't read, and its verdict counts
    what it changed. A full sign-in's attempt holds nothing back."""

    @pytest.fixture(autouse=True)
    def held(self, environment):
        _key_holds_back(environment, [HELD])

    def _submit(self, user, workspace, source_run, scopes):
        return _tool(
            user,
            workspace,
            "submit_epoch_attempt",
            scopes,
            source_run_id=str(source_run.test_execution_id),
            summary="refund first",
            base_commit=base_commit(source_run),
            files=[
                {"path": path, "content": text} for path, text in REFUND_FIRST.items()
            ],
        )

    def test_its_attempt_holds_back_the_set_and_its_verdict_counts_the_change(
        self, user, workspace, both_failing, storage
    ):
        submitted = self._submit(user, workspace, both_failing, EPOCH_ONLY)

        fix_run = AgentFixRun.no_workspace_objects.get(id=submitted["id"])
        request = FixRequest.model_validate(fix_run.request)
        assert request.held_back_scenario_keys == [HELD]
        assert request.outside_candidate.reader == "coding_agent_mcp"
        assert HELD not in json.dumps(submitted, default=str)
        verdict = _tool(
            user, workspace, "get_epoch_attempt_verdict", EPOCH_ONLY, id=str(fix_run.id)
        )
        assert verdict["changed_files"] == [
            {"path": "agent.py", "added": 1, "removed": 1}
        ]
        assert HELD not in json.dumps(verdict, default=str)

    def test_a_full_sign_in_holds_nothing_back(
        self, user, workspace, both_failing, storage
    ):
        submitted = self._submit(user, workspace, both_failing, None)

        fix_run = AgentFixRun.no_workspace_objects.get(id=submitted["id"])
        assert fix_run.request["held_back_scenario_keys"] == []

    @pytest.mark.parametrize("scopes", [EPOCH_ONLY, None], ids=["epoch-only", "full"])
    def test_its_brief_names_the_mcp_tools_and_no_cli(
        self, user, workspace, key_client, both_failing, scopes
    ):
        source = str(both_failing.test_execution_id)

        mcp = _tool(
            user,
            workspace,
            "get_epoch_coding_agent_brief",
            scopes,
            source_run_id=source,
        )["instructions"]
        cli = _brief(key_client, both_failing).json()["instructions"]

        assert "submit_epoch_attempt" in mcp and "get_epoch_attempt_verdict" in mcp
        assert "Send the exact files you tested." in mcp
        assert "fagi epoch brief --run" not in mcp
        assert "fagi epoch verdict" not in mcp
        assert "fagi epoch submit --run" in cli


def _grant():
    """The tool groups a coding agent's access token grants, read as MCP reads its claim."""
    from mcp_server.mcp_app import _parse_oauth_scopes

    return _parse_oauth_scopes(["epoch", "context"])


def _added_transcripts(user, environment, label):
    """A transcript import whose first two conversations were added to the suite as
    HELD and SEEN, and whose last waits: each one's name and text name its case."""
    made = create_transcript_import(
        environment=environment,
        transcripts=[
            TranscriptInput(
                f"{label} about {key}", "text", f"User: {label} {key}\nAgent: on it."
            )
            for key in [*KEYS, "waiting"]
        ],
        production=True,
        user=user,
    )
    for case, key in zip(made.cases.order_by("position"), KEYS, strict=False):
        EvidenceImportCase.no_workspace_objects.filter(id=case.id).update(
            status=EvidenceImportCase.Status.ADDED,
            scenario_key=key,
            scenario_name=f"named {key}",
        )
    return made


@pytest.fixture
def coding_agent_world(user, environment, both_failing, storage):
    """Every place a read of a coding agent's sign-in can name a case, each naming HELD,
    which the environment holds back: a failing case of the run, another caller's
    attempt that held none back with a verdict naming it, an evidence import and an
    Error Feed issue's job with it added."""
    _key_holds_back(environment, [HELD])
    attempt = _attempt(both_failing, 1, held=[])
    AgentFixRun.no_workspace_objects.filter(id=attempt.id).update(
        request={
            **attempt.request,
            "outside_candidate": {
                **attempt.request["outside_candidate"],
                "reader": "coding_agent_mcp",
            },
        }
    )
    AgentFixCandidate.no_workspace_objects.create(
        fix_run=attempt,
        attempt=1,
        agent_version_id=attempt.base_agent_version_id,
        patch_object_key="k",
        outcome="rejected",
        verdict=_verdict(HELD),
    )
    made = _added_transcripts(user, environment, "chat")
    job = AgentFixIssueJob.no_workspace_objects.create(
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        environment=environment,
        evidence_import=_added_transcripts(user, environment, "issue chat"),
    )
    with patch("simulate.views.agent_fix_issue.check_ee_feature"):
        yield SimpleNamespace(
            source=str(both_failing.test_execution_id),
            environment=str(environment.id),
            attempt=str(attempt.id),
            evidence_import=str(made.id),
            job=str(job.id),
        )


# Each read tool of a coding agent's sign-in, with its arguments on coding_agent_world.
CHECKED_READS = {
    "get_epoch_launch_options": lambda world: {"source_run_id": world.source},
    "list_epochs": lambda world: {"environment_id": world.environment},
    "get_epoch": lambda world: {"id": world.attempt},
    "get_epoch_coding_agent_brief": lambda world: {"source_run_id": world.source},
    "get_epoch_attempt_verdict": lambda world: {"id": world.attempt},
    "list_evidence_imports": lambda world: {"id": world.environment},
    "get_evidence_import": lambda world: {
        "id": world.environment,
        "import_id": world.evidence_import,
    },
    "get_issue_epoch": lambda world: {"id": world.job},
}
# The other read tools, and why none reads a case.
READS_OF_NO_CASE = {
    "whoami": "the caller's own profile",
    "list_workspaces": "workspaces",
    "get_workspace": "one workspace",
    "get_epoch_candidate_patch": "a candidate's change to the agent's own files",
    # A sample pick is an Observe trace or session by id (SamplePick); importing one a
    # held-back case came from makes a case holding its evidence, under the kind the
    # plan names or another (one trace of a held-back session, imported as a trace),
    # which the import reads leave out, linked or not
    # (TestATraceOfAHeldBackSession).
    "get_issue_epoch_plan": "the issue's sampled traces by id and a count of its cases",
    "list_issue_epochs": "each job's phase, counts and Epoch state",
    "get_debug_failures": "checked in tracer/tests/test_debug_failures_held_back.py",
    "get_evidence_import_case": "checked in simulate/tests/test_epoch_agent_answers.py",
}


class TestACodingAgentSignInHoldsBackItsEnvironmentsSet:
    """An MCP sign-in granted only a coding agent's tools holds back what its key would:
    one set per environment, so every run of it and every read the sign-in has hide the
    same cases."""

    def test_the_real_grant_reads_as_a_coding_agent(
        self, user, workspace, environment, both_failing
    ):
        _key_holds_back(environment, [HELD])

        brief = _tool(
            user,
            workspace,
            "get_epoch_coding_agent_brief",
            _grant(),
            source_run_id=str(both_failing.test_execution_id),
        )

        assert [one["key"] for one in brief["targets"]] == [SEEN]
        assert HELD not in json.dumps(brief, default=str)
        assert HELD_BACK_RULE in brief["instructions"]

    def test_two_runs_of_one_environment_hold_back_the_same_case(
        self, user, workspace, environment, both_failing
    ):
        """Nothing planted: the first read chooses the environment's set, and the next
        run's reads and attempt hold back the same case."""
        first = outside_attempt_request(
            both_failing,
            None,
            number=1,
            summary="",
            locked_paths=None,
            budget_credits=None,
            reader="coding_agent_mcp",
        )
        second_run = _run(environment, key="second")
        _receipts(second_run, {HELD: {"refunded": False}, SEEN: {"greeted": False}})
        source = str(second_run.test_execution_id)

        chosen = held_back(HostedHarnessJob.no_workspace_objects.get(id=environment.id))
        assert chosen is not None and len(chosen.scenario_keys) == 1
        assert first.held_back_scenario_keys == list(chosen.scenario_keys)
        [held] = chosen.scenario_keys
        for tool in ("get_epoch_coding_agent_brief", "get_epoch_launch_options"):
            body = _tool(user, workspace, tool, _grant(), source_run_id=source)
            assert held not in json.dumps(body, default=str), tool
        second = outside_attempt_request(
            second_run,
            None,
            number=1,
            summary="",
            locked_paths=None,
            budget_credits=None,
            reader="coding_agent_mcp",
        )
        assert second.held_back_scenario_keys == [held]

    @pytest.mark.parametrize("tool", sorted(CHECKED_READS))
    def test_no_read_tool_names_a_case_held_back(
        self, user, workspace, coding_agent_world, tool
    ):
        body = _tool(
            user, workspace, tool, _grant(), **CHECKED_READS[tool](coding_agent_world)
        )

        assert HELD not in json.dumps(body, default=str)

    def test_a_passing_case_held_back_is_in_no_epoch_read(
        self, user, workspace, environment, source_run
    ):
        """The environment's set holds passing cases too. Another caller's Epoch
        protects one, varies it, cites its evidence and found it flaky, and holds
        nothing back itself: every read of the sign-in still leaves it out."""
        hidden = KEYS[1]
        _key_holds_back(environment, [hidden])
        epoch = _attempt(source_run, 1, held=[])
        AgentFixRun.no_workspace_objects.filter(id=epoch.id).update(
            request={
                **epoch.request,
                "target_scenario_keys": [KEYS[0]],
                "protected_scenario_keys": [hidden],
                "variation_parents": {f"{hidden}-v1": hidden},
                "evidence": [
                    {
                        "import_id": str(uuid4()),
                        "source_kind": "session",
                        "source_ids": [f"trace-of-{hidden}"],
                        "scenario_keys": [hidden],
                    }
                ],
            },
            report={
                "ending": "no_improvement",
                "summary": "",
                "winner_candidate_id": None,
                "flaky_protected": [
                    {
                        "key": hidden,
                        "name": None,
                        "sub_goal": "refunded",
                        "passed": 2,
                        "runs": 3,
                    }
                ],
            },
        )
        name = _read_name(epoch, hidden)
        assert name

        def reads(scopes):
            return {
                "get": _tool(user, workspace, "get_epoch", scopes, id=str(epoch.id)),
                "list": _tool(
                    user,
                    workspace,
                    "list_epochs",
                    scopes,
                    environment_id=str(environment.id),
                ),
                "launch-options": _tool(
                    user,
                    workspace,
                    "get_epoch_launch_options",
                    scopes,
                    source_run_id=str(source_run.test_execution_id),
                ),
            }

        for read, body in reads(_grant()).items():
            text = json.dumps(body, default=str)
            assert hidden not in text, read
            assert name not in text, read
        full = reads(None)
        assert hidden in json.dumps(full["get"], default=str)
        assert name in json.dumps(full["get"]["flaky_protected_text"])

    def test_every_read_tool_is_checked(self):
        reads = {
            tool.name
            for tool in registry.list_by_groups(CODING_AGENT_TOOL_GROUPS)
            if tool.annotations.get("readOnlyHint")
        }

        assert reads == set(CHECKED_READS) | set(READS_OF_NO_CASE)
        assert not set(CHECKED_READS) & set(READS_OF_NO_CASE)

    @pytest.mark.parametrize(
        "tool", ["get_evidence_import", "list_evidence_imports", "get_issue_epoch"]
    )
    def test_an_import_read_leaves_out_only_the_case_held_back(
        self, user, workspace, coding_agent_world, tool
    ):
        arguments = CHECKED_READS[tool](coding_agent_world)

        full = json.dumps(_tool(user, workspace, tool, None, **arguments), default=str)
        shown = json.dumps(
            _tool(user, workspace, tool, _grant(), **arguments), default=str
        )

        # The full read names it: the case is really there to leave out.
        assert HELD in full
        assert HELD not in shown
        assert SEEN in shown

    def test_a_case_added_and_held_back_leaves_its_counts(
        self, user, workspace, coding_agent_world
    ):
        def listed(scopes):
            [chat] = [
                one
                for one in _tool(
                    user,
                    workspace,
                    "list_evidence_imports",
                    scopes,
                    id=coding_agent_world.environment,
                )
                if one["id"] == coding_agent_world.evidence_import
            ]
            return (chat["case_count"], chat["added_count"], chat["source_name"])

        assert listed(None) == (3, 2, f"chat about {HELD}")
        assert listed(_grant()) == (2, 1, f"chat about {SEEN}")


TRANSCRIPT = {
    "name": "refund call",
    "format": "text",
    "text": "User: refund\nAgent: ok",
}


def _imported_by(user, workspace, environment, scopes):
    """The one case of a transcript import made over MCP with ``scopes``."""
    made = _tool(
        user,
        workspace,
        "create_evidence_import",
        scopes,
        id=str(environment.id),
        source_kind="transcript",
        transcripts=[TRANSCRIPT],
    )
    return EvidenceImportCase.no_workspace_objects.get(evidence_import_id=made["id"])


def _added(user, environment, case):
    """``case`` drafted and added as add_to_suite leaves it: a new default suite with
    its scenario, keyed as the builder is told to key it, and the case added."""
    key = scenario_key_for(case)
    record_authoring(
        environment, _authoring(names=[*NAMES[:2], key]), origin="manual", user=user
    )
    EvidenceImportCase.no_workspace_objects.filter(id=case.id).update(
        status=EvidenceImportCase.Status.ADDED, scenario_key=key, scenario_name=key
    )
    environment.refresh_from_db()
    return key


class TestACaseACodingAgentReadsBeforeItIsAdded:
    """An evidence import's case a coding agent's sign-in made or read was read before
    any suite held it: it joins the cases its environment shows it, so the suite it is
    added to never holds it back and no attempt's verdict claims a check on it. A
    person's own import marks nothing, and the same carry can hold its case back."""

    @pytest.fixture(autouse=True)
    def every_case_seen(self, environment):
        # None held and both cases seen: the next suite's one new case fills the
        # share of a third, unless it is seen too.
        _key_holds_back(environment, [])

    def test_the_suite_it_is_added_to_does_not_hold_it_back(
        self, user, workspace, environment
    ):
        key = _added(
            user, environment, _imported_by(user, workspace, environment, _grant())
        )

        chosen = ensure_held_back(environment)

        assert chosen.suite_version_id == environment.suite_version_id
        assert key not in chosen.scenario_keys
        assert key in chosen.seen_keys

    def test_no_attempt_or_verdict_holds_it_back(
        self, user, workspace, environment, source_run
    ):
        key = _added(
            user, environment, _imported_by(user, workspace, environment, _grant())
        )

        # What an attempt holds back (_held_from) and its verdict leaves out
        # (attempt_verdict) are the cases outside this set.
        readable = readable_cases(source_run, reader="coding_agent_mcp")

        assert key in readable

    def test_a_persons_import_it_reads_stays_shown(
        self, auth_client, user, workspace, environment
    ):
        made = auth_client.post(
            f"/simulate/api/harness-environments/{environment.id}/evidence-imports/",
            {"source_kind": "transcript", "transcripts": [TRANSCRIPT]},
            format="json",
        )
        assert made.status_code == 201, made.content
        _tool(
            user,
            workspace,
            "get_evidence_import",
            _grant(),
            id=str(environment.id),
            import_id=made.json()["id"],
        )
        case = EvidenceImportCase.no_workspace_objects.get(
            evidence_import_id=made.json()["id"]
        )

        key = _added(user, environment, case)

        assert key not in ensure_held_back(environment).scenario_keys

    def test_a_persons_import_marks_nothing(self, auth_client, user, environment):
        environment.refresh_from_db()
        before = held_back(environment)

        made = auth_client.post(
            f"/simulate/api/harness-environments/{environment.id}/evidence-imports/",
            {"source_kind": "transcript", "transcripts": [TRANSCRIPT]},
            format="json",
        )

        assert made.status_code == 201, made.content
        environment.refresh_from_db()
        assert held_back(environment) == before
        case = EvidenceImportCase.no_workspace_objects.get(
            evidence_import_id=made.json()["id"]
        )
        # The same carry as the coding agent's case: nobody but the person read it.
        key = _added(user, environment, case)
        assert ensure_held_back(environment).scenario_keys == (key,)

    def test_the_case_its_import_repeats_stays_shown(
        self, auth_client, user, workspace, environment
    ):
        """The sign-in imports a conversation a person's pending case holds: its own
        case repeats theirs, and the person's case, the one added, is the one read."""
        made = auth_client.post(
            f"/simulate/api/harness-environments/{environment.id}/evidence-imports/",
            {"source_kind": "transcript", "transcripts": [TRANSCRIPT]},
            format="json",
        )
        assert made.status_code == 201, made.content
        persons = EvidenceImportCase.no_workspace_objects.get(
            evidence_import_id=made.json()["id"]
        )

        repeat = _imported_by(user, workspace, environment, _grant())

        assert repeat.duplicate_of_id == persons.id
        key = _added(user, environment, persons)
        assert key not in ensure_held_back(environment).scenario_keys

    def test_a_repeat_of_a_case_it_read_stays_shown_once_it_takes_its_place(
        self, auth_client, user, workspace, environment
    ):
        """It reads a person's import, and another import of theirs repeats that case.
        The first import is discarded, so the repeat waits in its place: once added, it
        is not held back, as the sign-in already read its conversation. The repeat is
        stored before the read: one stored after it is not marked (import_readable)."""
        imports = (
            f"/simulate/api/harness-environments/{environment.id}/evidence-imports/"
        )
        made = []
        for _ in range(2):
            response = auth_client.post(
                imports,
                {"source_kind": "transcript", "transcripts": [TRANSCRIPT]},
                format="json",
            )
            assert response.status_code == 201, response.content
            made.append(response.json()["id"])
        read, repeating = made
        repeat = EvidenceImportCase.no_workspace_objects.get(
            evidence_import_id=repeating
        )
        assert repeat.status == EvidenceImportCase.Status.DUPLICATE

        _tool(
            user,
            workspace,
            "get_evidence_import",
            _grant(),
            id=str(environment.id),
            import_id=read,
        )
        discard_evidence_import(EvidenceImport.no_workspace_objects.get(id=read))
        repeat.refresh_from_db()
        assert (repeat.status, repeat.duplicate_of_id) == (
            EvidenceImportCase.Status.PENDING,
            None,
        )
        key = _added(user, environment, repeat)

        chosen = ensure_held_back(environment)
        assert key in chosen.seen_keys
        assert key not in chosen.scenario_keys

    def test_its_verdict_keeps_a_check_on_it(
        self, user, workspace, environment, source_run
    ):
        key = _added(
            user, environment, _imported_by(user, workspace, environment, _grant())
        )
        attempt = _attempt(source_run, 1, held=[])
        AgentFixRun.no_workspace_objects.filter(id=attempt.id).update(
            request={
                **attempt.request,
                "outside_candidate": {
                    **attempt.request["outside_candidate"],
                    "reader": "coding_agent_mcp",
                },
            }
        )
        AgentFixCandidate.no_workspace_objects.create(
            fix_run=attempt,
            attempt=1,
            agent_version_id=attempt.base_agent_version_id,
            patch_object_key="k",
            outcome="rejected",
            verdict=_verdict(key),
        )

        verdict = _tool(
            user, workspace, "get_epoch_attempt_verdict", _grant(), id=str(attempt.id)
        )

        # A check on a case it reads is feedback; one on a held-back case is cut.
        assert f"{key}: refunded" in verdict["must_pass_regressions"]

    def test_an_issue_epoch_read_marks_its_pending_case(
        self, user, workspace, environment, coding_agent_world
    ):
        job = AgentFixIssueJob.no_workspace_objects.get(id=coding_agent_world.job)
        waiting = job.evidence_import.cases.get(
            status=EvidenceImportCase.Status.PENDING
        )

        _tool(user, workspace, "get_issue_epoch", _grant(), id=coding_agent_world.job)

        environment.refresh_from_db()
        assert scenario_key_for(waiting) in held_back(environment).seen_keys

    def test_without_a_suite_version_nothing_is_imported(
        self, user, workspace, storage, settings
    ):
        from simulate.tests.test_harness_versioning_backfill import _legacy

        settings.HARNESS_VERSIONING_ENABLED = False
        legacy = _legacy(user, workspace, "no-suite", storage)
        assert legacy.suite_version_id is None

        with pytest.raises(APIExecutionError) as refused:
            _imported_by(user, workspace, legacy, _grant())

        assert refused.value.status_code == 409
        assert "coding_agent_needs_suite_version" in json.dumps(refused.value.data)
        assert not EvidenceImport.no_workspace_objects.filter(
            environment=legacy
        ).exists()


def _transcripts(user, environment, names, goal=EvidenceImport.Goal.REPRODUCE):
    """A person's transcript import with one case for each of ``names``, its text
    naming it too."""
    return create_transcript_import(
        environment=environment,
        transcripts=[
            TranscriptInput(name, "text", f"User: {name}\nAgent: ok.") for name in names
        ],
        production=True,
        user=user,
        settings=ImportSettings(goal=goal),
    )


def _set_case(case, **fields):
    EvidenceImportCase.no_workspace_objects.filter(id=case.id).update(**fields)


def _added_as_held(case):
    """``case`` added to the suite as HELD, which the environment holds back."""
    _set_case(
        case,
        status=EvidenceImportCase.Status.ADDED,
        scenario_key=HELD,
        scenario_name=f"named {HELD}",
    )


def _tied_cases(evidence_import, tied, shown):
    """An import to read, the ids of its cases tied to HELD and of those not (in
    review order), and the stored name of its first case not tied to it."""
    shown = list(shown)
    return SimpleNamespace(
        evidence_import=evidence_import,
        tied={str(case.id) for case in tied},
        shown={str(case.id) for case in shown},
        shown_name=shown[0].transcript["name"],
    )


def _a_repeat(user, environment):
    """Another import's case added as HELD, and a case of this import repeating it."""
    added = _transcripts(user, environment, [f"chat about {HELD}"]).cases.get()
    _added_as_held(added)
    made = _transcripts(user, environment, [f"again about {HELD}", "second waiting"])
    repeat, waiting = made.cases.order_by("position")
    _set_case(
        repeat, status=EvidenceImportCase.Status.DUPLICATE, duplicate_of_id=added.id
    )
    return _tied_cases(made, [repeat], [waiting])


def _a_merge_chain(user, environment):
    """A case added as HELD, a case merged into it and a case merged into that one."""
    made = _transcripts(
        user,
        environment,
        [
            f"chat about {HELD}",
            f"merged into {HELD}",
            f"merged twice into {HELD}",
            "first waiting",
        ],
    )
    kept, once, twice, waiting = made.cases.order_by("position")
    _added_as_held(kept)
    _set_case(once, status=EvidenceImportCase.Status.MERGED, merged_into_id=kept.id)
    _set_case(twice, status=EvidenceImportCase.Status.MERGED, merged_into_id=once.id)
    return _tied_cases(made, [kept, once, twice], [waiting])


def _variants_of(user, environment, held_variant):
    """A variants import of two sources: ``held_variant`` of the first added as HELD,
    its other cases pending, and every case of the second pending."""
    made = _transcripts(
        user,
        environment,
        [f"chat about {HELD}", "first waiting"],
        goal=EvidenceImport.Goal.VARIANTS,
    )
    _added_as_held(made.cases.get(position=0, variant=held_variant))
    return _tied_cases(
        made,
        made.cases.filter(position=0),
        made.cases.filter(position=1).order_by("variant"),
    )


def _variants_of_a_held_source(user, environment):
    return _variants_of(user, environment, held_variant=0)


def _source_of_a_held_variant(user, environment):
    return _variants_of(user, environment, held_variant=1)


def _repeated_by_a_held_variants_source(user, environment, *, read_repeated):
    """A person's waiting case, and another import's source repeating it, whose first
    variant was added as HELD. Their texts differ, so the waiting case is tied to HELD
    only through the variant's source, which repeats it. Reads the import of the case
    repeated, else the variants import."""
    first = _transcripts(user, environment, [f"repeated by {HELD}", "first waiting"])
    repeated, waiting = first.cases.order_by("position")
    variants = _transcripts(
        user,
        environment,
        [f"chat about {HELD}", "second waiting"],
        goal=EvidenceImport.Goal.VARIANTS,
    )
    _set_case(
        variants.cases.get(position=0, variant=0),
        status=EvidenceImportCase.Status.DUPLICATE,
        duplicate_of_id=repeated.id,
    )
    _added_as_held(variants.cases.get(position=0, variant=1))
    if read_repeated:
        return _tied_cases(first, [repeated], [waiting])
    return _tied_cases(
        variants,
        variants.cases.filter(position=0),
        variants.cases.filter(position=1).order_by("variant"),
    )


def _a_case_a_held_variants_source_repeats(user, environment):
    return _repeated_by_a_held_variants_source(user, environment, read_repeated=True)


def _a_held_variants_source_repeating_a_case(user, environment):
    return _repeated_by_a_held_variants_source(user, environment, read_repeated=False)


# Each import whose cases hold the same evidence as a case held back, by name.
TIED_IMPORTS = {
    "repeat": _a_repeat,
    "merge-chain": _a_merge_chain,
    "variants-of-a-held-source": _variants_of_a_held_source,
    "source-of-a-held-variant": _source_of_a_held_variant,
    "case-a-held-variants-source-repeats": _a_case_a_held_variants_source_repeats,
    "held-variants-source-repeating-a-case": _a_held_variants_source_repeating_a_case,
}


class TestADraftAnswersAsTheImportReads:
    """The answer to a draft of a person's import reads the import as its caller may:
    an epoch-only sign-in's leaves out the case added as a scenario its environment
    holds back, with every case holding the same evidence (a repeat, a case merged
    into it however many steps away, the other cases of its source), and the waiting
    cases it names join the cases shown to it before it is sent. Its import read and
    import list leave out the same cases. A person's session reads every case."""

    @pytest.fixture
    def persons_import(self, user, environment):
        """A person's transcript import: its first case added to the suite as HELD,
        which the environment holds back, and the other two waiting."""
        _key_holds_back(environment, [HELD])
        made = create_transcript_import(
            environment=environment,
            transcripts=[
                TranscriptInput(
                    f"chat about {key}", "text", f"User: about {key}\nAgent: ok."
                )
                for key in [HELD, "first waiting", "second waiting"]
            ],
            production=True,
            user=user,
        )
        held = made.cases.order_by("position").first()
        EvidenceImportCase.no_workspace_objects.filter(id=held.id).update(
            status=EvidenceImportCase.Status.ADDED,
            scenario_key=HELD,
            scenario_name=f"named {HELD}",
        )
        return made

    @pytest.fixture(autouse=True)
    def no_builder_turn(self):
        with (
            patch("simulate.services.evidence_drafts.require_harness_authoring"),
            patch("simulate.services.evidence_drafts.start_next_batch"),
        ):
            yield

    def _draft(self, user, workspace, environment, persons_import):
        return _tool(
            user,
            workspace,
            "draft_evidence_import",
            EPOCH_ONLY,
            id=str(environment.id),
            import_id=str(persons_import.id),
            all_pending=True,
        )

    def test_an_epoch_only_sign_in_reads_no_held_back_case(
        self, user, workspace, environment, persons_import
    ):
        held = persons_import.cases.get(status=EvidenceImportCase.Status.ADDED)

        body = self._draft(user, workspace, environment, persons_import)

        text = json.dumps(body, default=str)
        assert str(held.id) not in [str(one["id"]) for one in body["cases"]]
        assert str(held.id) not in text
        assert HELD not in text
        assert f"named {HELD}" not in text
        assert len(body["cases"]) == 2
        assert body["progress"]["total"] == 2
        assert body["progress"]["added"] == 0

    def test_the_waiting_cases_it_names_are_shown_to_it(
        self, user, workspace, environment, persons_import
    ):
        waiting = list(
            persons_import.cases.filter(status=EvidenceImportCase.Status.PENDING)
        )
        assert len(waiting) == 2
        environment.refresh_from_db()
        before = held_back(environment).seen_keys
        assert not {scenario_key_for(case) for case in waiting} & set(before)

        body = self._draft(user, workspace, environment, persons_import)

        assert {str(one["id"]) for one in body["cases"]} == {
            str(case.id) for case in waiting
        }
        environment.refresh_from_db()
        seen = held_back(environment).seen_keys
        for case in waiting:
            assert scenario_key_for(case) in seen

    def test_a_persons_session_still_reads_every_case(
        self, auth_client, environment, persons_import
    ):
        environment.refresh_from_db()
        before = held_back(environment)

        drafted = auth_client.post(
            f"/simulate/api/harness-environments/{environment.id}"
            f"/evidence-imports/{persons_import.id}/draft/",
            {"all_pending": True},
            format="json",
        )

        assert drafted.status_code == 202, drafted.content
        assert {one["id"] for one in drafted.json()["cases"]} == {
            str(case.id) for case in persons_import.cases.all()
        }
        assert len(drafted.json()["cases"]) == 3
        assert f"named {HELD}" in drafted.content.decode()
        environment.refresh_from_db()
        assert held_back(environment) == before

    @pytest.fixture(params=sorted(TIED_IMPORTS))
    def tied_import(self, request, user, environment):
        """A person's import with cases holding the same evidence as a case added as
        HELD, which the environment holds back, each naming HELD, beside waiting
        cases that hold none of it."""
        _key_holds_back(environment, [HELD])
        return TIED_IMPORTS[request.param](user, environment)

    def test_a_draft_leaves_out_every_case_tied_to_a_held_back_case(
        self, auth_client, user, workspace, environment, tied_import
    ):
        persons = auth_client.get(
            f"/simulate/api/harness-environments/{environment.id}"
            f"/evidence-imports/{tied_import.evidence_import.id}/review/"
        )
        # A person's review shows every case and names HELD: each is really there.
        assert persons.status_code == 200, persons.content
        assert {str(one["id"]) for one in persons.json()["cases"]} == (
            tied_import.tied | tied_import.shown
        )
        assert HELD in persons.content.decode()

        body = self._draft(user, workspace, environment, tied_import.evidence_import)

        text = json.dumps(body, default=str)
        assert {str(one["id"]) for one in body["cases"]} == tied_import.shown
        assert HELD not in text
        for case_id in tied_import.tied:
            assert case_id not in text
        assert body["source_name"] == tied_import.shown_name
        assert body["progress"]["total"] == len(tied_import.shown)
        assert body["progress"]["added"] == 0
        # A tied case is not shown, so it is not marked as shown either: once
        # added, it stays held back.
        environment.refresh_from_db()
        seen = set(held_back(environment).seen_keys)
        tied_keys = {
            scenario_key_for(case)
            for case in EvidenceImportCase.no_workspace_objects.filter(
                id__in=tied_import.tied
            ).exclude(status=EvidenceImportCase.Status.ADDED)
        }
        assert not tied_keys & seen

    def test_an_import_read_leaves_out_every_case_tied_to_a_held_back_case(
        self, user, workspace, environment, tied_import
    ):
        arguments = {
            "id": str(environment.id),
            "import_id": str(tied_import.evidence_import.id),
        }

        full = _tool(user, workspace, "get_evidence_import", None, **arguments)
        shown = _tool(user, workspace, "get_evidence_import", _grant(), **arguments)

        assert {str(one["id"]) for one in full["cases"]} == (
            tied_import.tied | tied_import.shown
        )
        assert HELD in json.dumps(full, default=str)
        text = json.dumps(shown, default=str)
        assert {str(one["id"]) for one in shown["cases"]} == tied_import.shown
        assert HELD not in text
        for case_id in tied_import.tied:
            assert case_id not in text

    def _listed(self, user, workspace, environment, scopes):
        """The environment's import list as read with ``scopes``, by import id."""
        body = _tool(
            user, workspace, "list_evidence_imports", scopes, id=str(environment.id)
        )
        return {str(one["id"]): one for one in body}

    def test_the_import_list_counts_only_the_cases_shown_and_names_none_waiting(
        self, user, workspace, environment, tied_import
    ):
        environment.refresh_from_db()
        before = set(held_back(environment).seen_keys)

        full = self._listed(user, workspace, environment, None)
        shown = self._listed(user, workspace, environment, _grant())

        # Every import listed has a case shown, so both list the same imports.
        assert list(shown) == list(full)
        one = str(tied_import.evidence_import.id)
        assert full[one]["case_count"] == len(tied_import.tied | tied_import.shown)
        assert HELD in full[one]["source_name"]
        assert HELD in json.dumps(full, default=str)
        assert shown[one]["case_count"] == len(tied_import.shown)
        assert shown[one]["added_count"] == 0
        assert shown[one]["drafted_count"] == 0
        assert shown[one]["queued_count"] == 0
        assert shown[one]["status"] == "waiting"
        # Its first case shown is waiting, and the list marks no case as shown.
        assert shown[one]["source_name"] is None
        assert tied_import.shown_name not in json.dumps(shown, default=str)
        assert HELD not in json.dumps(shown, default=str)
        environment.refresh_from_db()
        assert set(held_back(environment).seen_keys) == before

    def test_an_import_whose_open_cases_are_all_tied_is_not_listed(
        self, user, workspace, environment
    ):
        """A variants import of one source, added as HELD, with one variant drafted
        and one waiting."""
        _key_holds_back(environment, [HELD])
        made = _transcripts(
            user, environment, [f"chat about {HELD}"], goal=EvidenceImport.Goal.VARIANTS
        )
        _added_as_held(made.cases.get(variant=0))
        _set_case(made.cases.get(variant=1), status=EvidenceImportCase.Status.DRAFTED)

        full = self._listed(user, workspace, environment, None)
        shown = self._listed(user, workspace, environment, _grant())

        one = full[str(made.id)]
        assert [one["status"], one["case_count"], one["drafted_count"]] == [
            "partly_added",
            3,
            1,
        ]
        assert str(made.id) not in shown
        assert HELD not in json.dumps(shown, default=str)

    def test_the_list_counts_and_status_leave_out_tied_drafts_and_queued_cases(
        self, user, workspace, environment
    ):
        """A variants import of two sources: the first added as HELD, one of its
        variants drafted and the other queued; the second source and its variants
        waiting."""
        _key_holds_back(environment, [HELD])
        made = _transcripts(
            user,
            environment,
            [f"chat about {HELD}", "first waiting"],
            goal=EvidenceImport.Goal.VARIANTS,
        )
        _added_as_held(made.cases.get(position=0, variant=0))
        _set_case(
            made.cases.get(position=0, variant=1),
            status=EvidenceImportCase.Status.DRAFTED,
        )
        _set_case(
            made.cases.get(position=0, variant=2),
            status=EvidenceImportCase.Status.QUEUED,
        )

        full = self._listed(user, workspace, environment, None)[str(made.id)]
        shown = self._listed(user, workspace, environment, _grant())[str(made.id)]

        names = ("status", "case_count", "added_count", "drafted_count", "queued_count")
        assert [full[name] for name in names] == ["drafting", 6, 1, 1, 1]
        assert [shown[name] for name in names] == ["waiting", 3, 0, 0, 0]
        assert shown["source_name"] is None

    def test_a_persons_draft_still_reads_every_case_tied_to_a_held_back_case(
        self, auth_client, environment, tied_import
    ):
        environment.refresh_from_db()
        before = held_back(environment)

        drafted = auth_client.post(
            f"/simulate/api/harness-environments/{environment.id}"
            f"/evidence-imports/{tied_import.evidence_import.id}/draft/",
            {"all_pending": True},
            format="json",
        )

        assert drafted.status_code == 202, drafted.content
        assert {one["id"] for one in drafted.json()["cases"]} == (
            tied_import.tied | tied_import.shown
        )
        assert HELD in drafted.content.decode()
        environment.refresh_from_db()
        assert held_back(environment) == before


def _session(source_id, said):
    """What Observe holds for session ``source_id``: one user turn saying ``said``."""
    return SourceEvidence(
        source_id=source_id,
        trace_ids=("t",),
        started_at=None,
        ended_at=None,
        turns=(Turn("user", said, False, "t", None),),
        turns_truncated=False,
        turns_omitted=0,
        transcript_unreadable=False,
        tool_calls=(),
        tool_calls_truncated=False,
        labels=(),
    )


def _observe(found):
    """Observe holds ``found`` for every read."""
    return patch(
        "simulate.selectors.evidence_import.observe_evidence", return_value=found
    )


def _exchanges(source_id, *said):
    """What Observe holds for ``source_id``: one exchange for each of ``said``, each
    a trace of its own."""
    turns = tuple(
        Turn("user", text, False, f"{source_id}-{number}", None)
        for number, text in enumerate(said)
    )
    return SourceEvidence(
        source_id=source_id,
        trace_ids=tuple(turn.trace_id for turn in turns),
        started_at=None,
        ended_at=None,
        turns=turns,
        turns_truncated=False,
        turns_omitted=0,
        transcript_unreadable=False,
        tool_calls=(),
        tool_calls_truncated=False,
        labels=(),
    )


def _in_sessions(sessions):
    """Observe puts each trace of ``sessions`` (trace id: session id) in its session,
    and every other trace in none."""

    def lookup(project_id, trace_ids, session_ids):
        return {
            (trace, sessions[trace])
            for trace in trace_ids
            if sessions.get(trace) in session_ids
        }

    return patch(
        "simulate.selectors.evidence_import.traces_in_sessions", side_effect=lookup
    )


def _observe_project(user, workspace, name):
    return Project.objects.create(
        name=name,
        organization=user.organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


class TestAnImportOfTheSourceOfAHeldBackCase:
    """A case of the same Observe session as a case added as HELD, which the
    environment holds back, is left out of an epoch-only sign-in's reads even when no
    stored link ties the two: the session's own case was discarded or rejected, or
    the session changed since it was added. It is not marked as shown either. A
    case of a session whose added case the sign-in may read and reads is marked."""

    SAID = "Where is my blue parcel"

    @pytest.fixture(autouse=True)
    def held(self, environment):
        _key_holds_back(environment, [HELD])

    @pytest.fixture
    def project(self, user, workspace):
        return Project.objects.create(
            name="Support agent",
            organization=user.organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )

    def _persons(self, user, environment, project, found, **settings):
        """A person's import of the sessions in ``found``."""
        with _observe(found):
            made, _ = create_evidence_import(
                environment=environment,
                project=project,
                source_kind="session",
                source_ids=list(found),
                user=user,
                evidence=found,
                settings=ImportSettings(**settings),
            )
        return made

    def _read(self, user, workspace, environment, import_id, scopes, found):
        with _observe(found):
            return _tool(
                user,
                workspace,
                "get_evidence_import",
                scopes,
                id=str(environment.id),
                import_id=str(import_id),
            )

    def _signed_in(self, user, workspace, environment, project, found):
        """The sign-in's import of the sessions in ``found``: its reply."""
        with _observe(found):
            return _tool(
                user,
                workspace,
                "create_evidence_import",
                _grant(),
                id=str(environment.id),
                project_id=str(project.id),
                source_kind="session",
                ids=list(found),
            )

    def _imported_again_is_left_out(self, user, workspace, environment, project, found):
        """The sign-in imports the sessions in ``found`` again: the import stores a
        case with no link to any other, and neither its reply nor a later read shows
        it."""
        body = self._signed_in(user, workspace, environment, project, found)
        case = EvidenceImportCase.no_workspace_objects.get(
            evidence_import_id=body["id"]
        )
        assert case.status == EvidenceImportCase.Status.PENDING
        assert case.duplicate_of_id is None

        shown = self._read(user, workspace, environment, body["id"], _grant(), found)
        full = self._read(user, workspace, environment, body["id"], None, found)

        for read in (body, shown):
            assert read["cases"] == []
            assert self.SAID not in json.dumps(read, default=str)
        # A person's read shows it: the case is really there to leave out.
        assert [str(one["id"]) for one in full["cases"]] == [str(case.id)]
        assert self.SAID in json.dumps(full, default=str)
        environment.refresh_from_db()
        assert scenario_key_for(case) not in held_back(environment).seen_keys

    def test_after_the_import_of_its_held_variant_was_discarded(
        self, user, workspace, environment, project
    ):
        source = str(uuid4())
        found = {source: _session(source, self.SAID)}
        made = self._persons(
            user, environment, project, found, goal=EvidenceImport.Goal.VARIANTS
        )
        _added_as_held(made.cases.get(variant=1))
        discard_evidence_import(made)
        assert set(made.cases.values_list("status", flat=True)) == {
            EvidenceImportCase.Status.ADDED,
            EvidenceImportCase.Status.DISCARDED,
        }

        self._imported_again_is_left_out(user, workspace, environment, project, found)

    def test_consolidated_sessions_with_changed_text_are_not_imported(
        self, user, workspace, environment, project
    ):
        old, alias, survivor, other = (str(uuid4()) for _ in range(4))
        first = self._persons(
            user, environment, project, {old: _session(old, "Original")}
        )
        _added_as_held(first.cases.get())
        environment.refresh_from_db()
        before = held_back(environment)
        found = {
            alias: _session(alias, self.SAID),
            survivor: _session(survivor, "Updated again"),
        }
        with patch(
            "tracer.services.clickhouse.v2.span_reader.CHSpanReader.remap_groups",
            return_value={old: survivor, alias: survivor, survivor: survivor},
        ) as lookup:
            body = self._signed_in(user, workspace, environment, project, found)
            assert body["cases"] == []
            assert self.SAID not in json.dumps(body, default=str)
            assert not EvidenceImportCase.no_workspace_objects.filter(
                evidence_import_id=body["id"]
            ).exists()
            environment.refresh_from_db()
            assert held_back(environment) == before
            lookup.assert_called_once()
            elsewhere = _observe_project(user, workspace, "Billing agent")
            found[other] = _session(other, "Another conversation")
            visible = self._signed_in(user, workspace, environment, elsewhere, found)
            assert len(visible["cases"]) == 3

    @pytest.mark.parametrize("phase", ["preload", "source"])
    def test_consolidated_lookup_failure_precedes_writes(
        self, user, workspace, environment, project, phase
    ):
        source = str(uuid4())
        with (
            patch(
                "tracer.services.clickhouse.v2.span_reader.CHSpanReader.remap_groups",
                side_effect=(
                    [RuntimeError("unavailable")]
                    if phase == "preload"
                    else [{}, RuntimeError("unavailable")]
                ),
            ),
            CaptureQueriesContext(connection) as queries,
            pytest.raises(APIExecutionError) as refused,
        ):
            _tool(
                user,
                workspace,
                "create_evidence_import",
                _grant(),
                id=str(environment.id),
                project_id=str(project.id),
                source_kind="session",
                ids=[source],
            )
        assert refused.value.status_code == 503
        assert "evidence_sources_unreadable" in json.dumps(refused.value.data)
        assert not [
            q["sql"]
            for q in queries
            if q["sql"].startswith(("INSERT", "UPDATE", "DELETE"))
        ]

    def test_after_the_session_changed_since_its_case_was_added(
        self, user, workspace, environment, project
    ):
        source = str(uuid4())
        before = {source: _session(source, "Where is my red parcel")}
        _added_as_held(self._persons(user, environment, project, before).cases.get())

        self._imported_again_is_left_out(
            user,
            workspace,
            environment,
            project,
            {source: _session(source, self.SAID)},
        )

    def test_a_rejected_case_of_a_session_imported_again_and_added(
        self, user, workspace, environment, project
    ):
        source = str(uuid4())
        found = {source: _session(source, self.SAID)}
        rejected = self._persons(user, environment, project, found)
        _set_case(rejected.cases.get(), status=EvidenceImportCase.Status.REJECTED)
        added = self._persons(user, environment, project, found).cases.get()
        assert added.duplicate_of_id is None
        _added_as_held(added)

        shown = self._read(user, workspace, environment, rejected.id, _grant(), found)
        full = self._read(user, workspace, environment, rejected.id, None, found)

        [case] = rejected.cases.all()
        assert [str(one["id"]) for one in full["cases"]] == [str(case.id)]
        assert self.SAID in json.dumps(full, default=str)
        assert shown["cases"] == []
        assert self.SAID not in json.dumps(shown, default=str)

    def test_reading_an_added_case_marks_a_later_unlinked_case_of_its_session(
        self, user, workspace, environment, project
    ):
        """A person's case of a session is added as SEEN, which the sign-in may read,
        and the session is imported again after it changed, so nothing links the two.
        A read of the first import shows the added case, and marks the later case of
        the same session as shown: once added, it is not held back."""
        source = str(uuid4())
        before = {source: _session(source, "Where is my red parcel")}
        first = self._persons(user, environment, project, before)
        added = first.cases.get()
        _set_case(
            added,
            status=EvidenceImportCase.Status.ADDED,
            scenario_key=SEEN,
            scenario_name=f"named {SEEN}",
        )
        found = {source: _session(source, self.SAID)}
        later = self._persons(user, environment, project, found).cases.get()
        assert later.status == EvidenceImportCase.Status.PENDING
        assert later.duplicate_of_id is None
        environment.refresh_from_db()
        assert scenario_key_for(later) not in held_back(environment).seen_keys

        read = self._read(user, workspace, environment, first.id, _grant(), found)

        assert [str(one["id"]) for one in read["cases"]] == [str(added.id)]
        environment.refresh_from_db()
        assert scenario_key_for(later) in held_back(environment).seen_keys

    def test_a_session_merged_into_a_held_back_case_imported_again(
        self, user, workspace, environment, project
    ):
        """A person's import of two sessions: the second case merged into the first,
        which is added as HELD. A new case of the second session is tied to it one step
        past the merged case: through that case's session."""
        kept, merged = str(uuid4()), str(uuid4())
        made = self._persons(
            user,
            environment,
            project,
            {
                kept: _session(kept, "Where is my red parcel"),
                merged: _session(merged, "Where is my green parcel"),
            },
        )
        first, second = made.cases.order_by("position")
        _added_as_held(first)
        _set_case(
            second, status=EvidenceImportCase.Status.MERGED, merged_into_id=first.id
        )
        again = {merged: _session(merged, self.SAID)}

        self._imported_again_is_left_out(user, workspace, environment, project, again)

    def test_a_transcript_imported_again_after_its_held_variant_was_discarded(
        self, user, workspace, environment
    ):
        """A transcript has no source to match: a new import of the same text is tied
        to the variant added as HELD only through its source's conversation."""
        name = "chat about a late parcel"
        made = _transcripts(
            user, environment, [name], goal=EvidenceImport.Goal.VARIANTS
        )
        _added_as_held(made.cases.get(variant=1))
        discard_evidence_import(made)
        again = _transcripts(user, environment, [name])
        case = again.cases.get()
        assert case.status == EvidenceImportCase.Status.PENDING
        assert case.duplicate_of_id is None

        shown, full = (
            _tool(
                user,
                workspace,
                "get_evidence_import",
                scopes,
                id=str(environment.id),
                import_id=str(again.id),
            )
            for scopes in (_grant(), None)
        )

        assert shown["cases"] == []
        assert name not in json.dumps(shown, default=str)
        assert [str(one["id"]) for one in full["cases"]] == [str(case.id)]
        environment.refresh_from_db()
        assert scenario_key_for(case) not in held_back(environment).seen_keys

    def test_only_the_case_of_the_held_back_session_is_left_out(
        self, user, workspace, environment, project
    ):
        """The sign-in imports the held-back session again with another session of
        the project, and the same session from another project: only the case of
        the held-back session is left out, and each other case is marked as shown."""
        source, other = str(uuid4()), str(uuid4())
        before = {source: _session(source, "Where is my red parcel")}
        _added_as_held(self._persons(user, environment, project, before).cases.get())
        elsewhere = _observe_project(user, workspace, "Billing agent")
        environment.refresh_from_db()
        seen = set(held_back(environment).seen_keys)

        found = {
            source: _session(source, self.SAID),
            other: _session(other, "Can I change my address"),
        }
        again = {source: _session(source, "Where is my yellow parcel")}

        here = self._signed_in(user, workspace, environment, project, found)
        there = self._signed_in(user, workspace, environment, elsewhere, again)

        held, shown = EvidenceImportCase.no_workspace_objects.filter(
            evidence_import_id=here["id"]
        ).order_by("position")
        moved = EvidenceImportCase.no_workspace_objects.get(
            evidence_import_id=there["id"]
        )

        assert held.source_id == source
        assert [str(one["id"]) for one in here["cases"]] == [str(shown.id)]
        assert [str(one["id"]) for one in there["cases"]] == [str(moved.id)]
        assert self.SAID not in json.dumps(here, default=str)
        environment.refresh_from_db()
        assert set(held_back(environment).seen_keys) - seen == {
            scenario_key_for(shown),
            scenario_key_for(moved),
        }


class TestATraceOfAHeldBackSession:
    """One Observe conversation imported under two kinds: as a session, and one of its
    traces or calls on its own. Neither names the other's source and their
    conversations differ, so only Observe can say the trace is in the session. Either
    case is left out of an epoch-only sign-in's reads, and is not marked as shown,
    when the other is added as HELD, which the environment holds back. A trace of
    another session, of none, or of another project stays shown and is marked."""

    FIRST = "Where is my blue parcel"
    SECOND = "It was due on Monday"

    @pytest.fixture(autouse=True)
    def held(self, environment):
        _key_holds_back(environment, [HELD])

    @pytest.fixture
    def project(self, user, workspace):
        return _observe_project(user, workspace, "Support agent")

    @pytest.fixture
    def ids(self):
        return SimpleNamespace(
            session=str(uuid4()), first=str(uuid4()), second=str(uuid4())
        )

    def _persons(self, user, environment, project, kind, found):
        """A person's import of the sources in ``found``, as ``kind``."""
        with _observe(found):
            made, _ = create_evidence_import(
                environment=environment,
                project=project,
                source_kind=kind,
                source_ids=list(found),
                user=user,
                evidence=found,
            )
        return made

    def _held_session(self, user, environment, project, ids):
        """A person's case of the session with both exchanges, added as HELD."""
        found = {ids.session: _exchanges(ids.session, self.FIRST, self.SECOND)}
        made = self._persons(user, environment, project, "session", found)
        _added_as_held(made.cases.get())

    def _signed_in(self, user, workspace, environment, project, kind, found):
        """The sign-in's import of the sources in ``found``, as ``kind``: its reply."""
        with _observe(found):
            return _tool(
                user,
                workspace,
                "create_evidence_import",
                _grant(),
                id=str(environment.id),
                project_id=str(project.id),
                source_kind=kind,
                ids=list(found),
            )

    def _read(self, user, workspace, environment, import_id, scopes, found):
        with _observe(found):
            return _tool(
                user,
                workspace,
                "get_evidence_import",
                scopes,
                id=str(environment.id),
                import_id=str(import_id),
            )

    def _left_out(self, user, workspace, environment, project, kind, found):
        """The sign-in imports ``found`` as ``kind``: the import stores a case with no
        link to any other, and neither its reply nor a later read shows it or the
        exchange the held-back case holds too."""
        body = self._signed_in(user, workspace, environment, project, kind, found)
        case = EvidenceImportCase.no_workspace_objects.get(
            evidence_import_id=body["id"]
        )
        assert case.status == EvidenceImportCase.Status.PENDING
        assert case.duplicate_of_id is None

        shown = self._read(user, workspace, environment, body["id"], _grant(), found)
        full = self._read(user, workspace, environment, body["id"], None, found)

        for read in (body, shown):
            assert read["cases"] == []
            assert self.FIRST not in json.dumps(read, default=str)
        # A person's read shows it: the case is really there to leave out.
        assert [str(one["id"]) for one in full["cases"]] == [str(case.id)]
        assert self.FIRST in json.dumps(full, default=str)
        environment.refresh_from_db()
        assert scenario_key_for(case) not in held_back(environment).seen_keys

    @pytest.mark.parametrize("kind", ["trace", "call"])
    def test_a_trace_of_a_held_back_session_imported_on_its_own(
        self, user, workspace, environment, project, ids, kind
    ):
        """The session is added as HELD, and one of its traces is imported by id, as
        an issue's sample names it."""
        self._held_session(user, environment, project, ids)
        found = {ids.first: _exchanges(ids.first, self.FIRST)}

        with _in_sessions({ids.first: ids.session}):
            self._left_out(user, workspace, environment, project, kind, found)

    @pytest.mark.parametrize("kind", ["trace", "call"])
    def test_a_session_holding_a_held_back_trace(
        self, user, workspace, environment, project, ids, kind
    ):
        trace = {ids.first: _exchanges(ids.first, self.FIRST)}
        _added_as_held(
            self._persons(user, environment, project, kind, trace).cases.get()
        )
        found = {ids.session: _exchanges(ids.session, self.FIRST, self.SECOND)}

        with _in_sessions({ids.first: ids.session}):
            self._left_out(user, workspace, environment, project, "session", found)

    @pytest.mark.parametrize("stored_on", ["session", "trace"])
    def test_deleted_root_keeps_the_pair_read_at_import(
        self, user, workspace, environment, project, ids, stored_on
    ):
        session = _exchanges(ids.session, self.FIRST, self.SECOND)
        trace = _exchanges(ids.first, self.FIRST)
        if stored_on == "session":
            session = replace(session, trace_ids=(ids.first.upper(), ids.second))
        else:
            trace = replace(trace, session_id=ids.session)
        held = self._persons(
            user, environment, project, "session", {ids.session: session}
        )
        _added_as_held(held.cases.get())
        found = {ids.first: trace}
        made = self._persons(user, environment, project, "trace", found)
        with _in_sessions({}) as lookup:
            shown = self._read(user, workspace, environment, made.id, _grant(), found)
        assert shown["cases"] == []
        assert lookup.call_count <= 1
        environment.refresh_from_db()
        assert (
            scenario_key_for(made.cases.get()) not in held_back(environment).seen_keys
        )

    def test_mixed_error_feed_uses_the_new_pair_after_alias_filtering(
        self, user, environment, project, ids
    ):
        from simulate.selectors.agent_fix_outside import import_readable
        from simulate.selectors.evidence_import import SessionTraces, import_bundle
        from simulate.services.evidence_import import (
            ErrorFeedPick,
            create_error_feed_import,
        )
        from simulate.tests.test_agent_fix_issue import _issue

        issue = _issue(project)
        self._held_session(user, environment, project, ids)
        alias = str(uuid4())
        found = {
            alias: _exchanges(alias, "Changed session"),
            ids.first: replace(
                _exchanges(ids.first, "Changed trace"), session_id=alias
            ),
        }
        traces = SessionTraces(environment.id)
        environment.refresh_from_db()
        before = held_back(environment)
        with (
            patch(
                "simulate.selectors.agent_fix_outside.coding_agent_reader",
                return_value=True,
            ),
            patch(
                "tracer.services.clickhouse.v2.span_reader.CHSpanReader.remap_groups",
                return_value=dict.fromkeys([ids.session, alias], ids.session),
            ),
            _in_sessions({}) as pairs,
            _observe(found),
        ):
            traces.preload(project_id=project.id, sessions=[alias], traces=[ids.first])
            made, evidence = create_error_feed_import(
                environment=environment,
                project=project,
                user=user,
                traces=traces,
                picks=[
                    ErrorFeedPick(issue.cluster_id, alias, "session"),
                    ErrorFeedPick(issue.cluster_id, ids.first, "trace"),
                ],
            )
            assert made.cases.get().source_id == ids.first
            readable = import_readable(None, environment, made, traces=traces)
            assert not import_bundle(
                made, evidence, readable=readable, traces=traces
            ).cases
            pairs.assert_called_once()
        environment.refresh_from_db()
        assert held_back(environment) == before

    @pytest.mark.parametrize("review", [False, True])
    def test_consolidated_read_shares_one_lookup_across_cases(
        self, user, workspace, environment, project, ids, review
    ):
        from simulate.selectors.agent_fix_outside import import_readable
        from simulate.selectors.evidence_import import SessionTraces, import_bundle
        from simulate.selectors.evidence_review import import_review

        self._held_session(user, environment, project, ids)
        aliases = [str(uuid4()) for _ in range(4)]
        found = {
            key: _exchanges(key, f"Changed text {i}") for i, key in enumerate(aliases)
        }
        made = self._persons(user, environment, project, "session", found)
        trace = {ids.first: _exchanges(ids.first, "One exchange")}
        self._persons(user, environment, project, "trace", trace)
        environment.refresh_from_db()
        before = held_back(environment)
        traces = SessionTraces(environment.id)
        with (
            patch(
                "simulate.selectors.agent_fix_outside.coding_agent_reader",
                return_value=True,
            ),
            patch(
                "tracer.services.clickhouse.v2.span_reader.CHSpanReader.remap_groups",
                return_value=dict.fromkeys([ids.session, *aliases], ids.session),
            ) as remaps,
            _in_sessions({ids.first: ids.session}) as pairs,
        ):
            readable = import_readable(None, environment, made, traces=traces)
            if review:
                result = import_review(
                    made, epoch_blocker=None, readable=readable, traces=traces
                )
                assert result["cases"] == []
            else:
                bundle = import_bundle(made, found, readable=readable, traces=traces)
                assert not bundle.cases
            pairs.assert_called_once()
            remaps.assert_called_once()
        environment.refresh_from_db()
        assert held_back(environment) == before

    def test_a_trace_of_another_session_or_of_none_stays_shown(
        self, user, workspace, environment, project, ids
    ):
        self._held_session(user, environment, project, ids)
        environment.refresh_from_db()
        seen = set(held_back(environment).seen_keys)
        found = {
            ids.first: _exchanges(ids.first, "Is my green parcel late"),
            ids.second: _exchanges(ids.second, "Can I change my address"),
        }

        with _in_sessions({ids.first: str(uuid4())}) as lookup:
            body = self._signed_in(
                user, workspace, environment, project, "trace", found
            )

        cases = EvidenceImportCase.no_workspace_objects.filter(
            evidence_import_id=body["id"]
        ).order_by("position")
        assert [str(one["id"]) for one in body["cases"]] == [
            str(case.id) for case in cases
        ]
        # Observe was asked: the environment holds both kinds of case of the project.
        assert lookup.called
        environment.refresh_from_db()
        assert set(held_back(environment).seen_keys) - seen == {
            scenario_key_for(case) for case in cases
        }

    def test_a_trace_of_the_held_back_session_in_another_project_stays_shown(
        self, user, workspace, environment, project, ids
    ):
        self._held_session(user, environment, project, ids)
        elsewhere = _observe_project(user, workspace, "Billing agent")
        found = {ids.first: _exchanges(ids.first, self.FIRST)}

        with _in_sessions({ids.first: ids.session}) as lookup:
            body = self._signed_in(
                user, workspace, environment, elsewhere, "trace", found
            )

        case = EvidenceImportCase.no_workspace_objects.get(
            evidence_import_id=body["id"]
        )
        assert [str(one["id"]) for one in body["cases"]] == [str(case.id)]
        # No session's case of that project: Observe is not asked.
        lookup.assert_not_called()
        environment.refresh_from_db()
        assert scenario_key_for(case) in held_back(environment).seen_keys

    def test_a_read_is_refused_while_observe_cannot_say(
        self, user, workspace, environment, project, ids
    ):
        """Which session a trace is in cannot be read: the read is refused, rather
        than shown without the cases that tie would hide, and marks nothing."""
        self._held_session(user, environment, project, ids)
        trace = {ids.first: _exchanges(ids.first, self.FIRST)}
        made = self._persons(user, environment, project, "trace", trace)
        environment.refresh_from_db()
        before = held_back(environment)

        with (
            patch(
                "simulate.selectors.evidence_import.traces_in_sessions",
                side_effect=RuntimeError("unreachable"),
            ),
            pytest.raises(APIExecutionError) as refused,
        ):
            self._read(user, workspace, environment, made.id, _grant(), trace)

        assert refused.value.status_code == 503
        assert "evidence_sources_unreadable" in json.dumps(refused.value.data)
        environment.refresh_from_db()
        assert held_back(environment) == before

    def test_an_import_is_refused_while_observe_cannot_say(
        self, user, workspace, environment, project, ids
    ):
        """The sign-in's import of a trace of a project holding a session's case: the
        import is refused, rather than stored and shown without the cases that tie
        would hide, and stores nothing and marks nothing."""
        self._held_session(user, environment, project, ids)
        imports = EvidenceImport.no_workspace_objects.filter(environment=environment)
        count = imports.count()
        environment.refresh_from_db()
        before = held_back(environment)
        trace = {ids.first: _exchanges(ids.first, self.FIRST)}

        with (
            patch(
                "simulate.selectors.evidence_import.traces_in_sessions",
                side_effect=RuntimeError("unreachable"),
            ),
            pytest.raises(APIExecutionError) as refused,
        ):
            self._signed_in(user, workspace, environment, project, "trace", trace)

        assert refused.value.status_code == 503
        assert "evidence_sources_unreadable" in json.dumps(refused.value.data)
        assert imports.count() == count
        environment.refresh_from_db()
        assert held_back(environment) == before

    def test_an_issue_epoch_stops_while_observe_cannot_say(
        self, user, workspace, environment, project, ids
    ):
        """A stop reads nothing of Observe, so the sign-in's stop takes effect while
        Observe cannot say which session a trace is in: the job ends and its import
        is discarded. Only the reply is refused, and it marks nothing."""
        self._held_session(user, environment, project, ids)
        # A person's trace of the project that the stop keeps: the reply still asks.
        kept = {ids.second: _exchanges(ids.second, self.SECOND)}
        self._persons(user, environment, project, "trace", kept)
        trace = {ids.first: _exchanges(ids.first, self.FIRST)}
        job = AgentFixIssueJob.no_workspace_objects.create(
            organization_id=environment.organization_id,
            workspace_id=environment.workspace_id,
            environment=environment,
            evidence_import=self._persons(user, environment, project, "trace", trace),
        )
        environment.refresh_from_db()
        before = held_back(environment)

        with (
            patch("simulate.views.agent_fix_issue.check_ee_feature"),
            patch(
                "simulate.selectors.evidence_import.traces_in_sessions",
                side_effect=RuntimeError("unreachable"),
            ) as lookup,
            pytest.raises(APIExecutionError) as refused,
        ):
            _tool(user, workspace, "stop_issue_epoch", _grant(), id=str(job.id))

        assert lookup.called
        assert refused.value.status_code == 503
        assert "evidence_sources_unreadable" in json.dumps(refused.value.data)
        job.refresh_from_db()
        assert job.ending["code"] == "stopped"
        assert EvidenceImport.all_objects.get(id=job.evidence_import_id).deleted
        environment.refresh_from_db()
        assert held_back(environment) == before


def _lock(environment, *, test, train):
    """A lock of the environment's default pair with ``test`` and ``train`` splits."""
    environment.refresh_from_db()
    return _locked_version(
        SimpleNamespace(
            environment=environment,
            environment_version_id=environment.environment_version_id,
            suite_version_id=environment.suite_version_id,
        ),
        test=test,
        train=train,
    )


def _verify(environment):
    with patch("simulate.services.harness_verify.require_harness_call_usage"):
        return start_verify(
            environment, agent_version_id=_second_agent(environment).id, trials=1
        )


class TestALockNeverHoldsBackACaseACodingAgentRead:
    """A case a coding agent read before its pair was locked stays readable when the
    lock tests it: no attempt holds it back, and a verify leaves it out and counts it,
    never naming it. A person's own verify holds back the whole test split."""

    @pytest.fixture(autouse=True)
    def held(self, environment):
        _key_holds_back(environment, [HELD])

    def _read_by_key(self, user, environment):
        """A coding agent key reads the environment, which names SEEN; its client."""
        client = _key_client(_coding_key(user, environment))
        read = client.get(f"/simulate/api/harness-environments/{environment.id}/")
        assert read.status_code == 200, read.content
        assert SEEN in read.content.decode()
        return client

    def test_a_case_its_key_read_is_not_held_back_by_a_lock_that_tests_it(
        self, user, environment, both_failing
    ):
        self._read_by_key(user, environment)
        _lock(environment, test=[SEEN], train=[HELD])

        chosen = ensure_held_back(environment)
        request = outside_attempt_request(
            both_failing,
            None,
            number=1,
            summary="",
            locked_paths=None,
            budget_credits=None,
            reader="coding_agent_key",
        )

        assert chosen.scenario_keys == ()
        assert SEEN in readable_cases(both_failing, reader="coding_agent_key")
        assert request.held_back_scenario_keys == []
        # Its only test case was read, so a verify has nothing held back to run.
        with pytest.raises(HostedHarnessError) as refused:
            _verify(environment)
        assert refused.value.code == "held_back_empty"

    def test_an_unlock_and_a_relock_still_do_not_hold_it_back(self, user, environment):
        self._read_by_key(user, environment)
        first = _lock(environment, test=[SEEN], train=[HELD])
        ensure_held_back(environment)
        now = timezone.now()
        HarnessLockedVersion.no_workspace_objects.filter(id=first.id).update(
            unlocked_at=now
        )
        assert SEEN not in ensure_held_back(environment).scenario_keys

        # Locking the same versions again: a new lock with the same splits.
        second = HarnessLockedVersion.no_workspace_objects.create(
            environment=environment,
            environment_version_id=environment.environment_version_id,
            suite_version_id=environment.suite_version_id,
            label="2026.11.2",
            locked_at=now,
            train_count=1,
            test_count=1,
        )
        for member in HarnessLockedVersionMember.no_workspace_objects.filter(
            locked_version=first
        ):
            HarnessLockedVersionMember.no_workspace_objects.create(
                locked_version=second,
                scenario_id=member.scenario_id,
                split=member.split,
            )
        chosen = ensure_held_back(environment)

        assert chosen.locked_version_id == second.id
        assert SEEN not in chosen.scenario_keys
        assert SEEN in chosen.seen_keys

    def test_a_case_an_epoch_only_sign_in_read_in_launch_options_stays_readable(
        self, user, workspace, environment, both_failing
    ):
        options = _tool(
            user,
            workspace,
            "get_epoch_launch_options",
            _grant(),
            source_run_id=str(both_failing.test_execution_id),
        )
        assert SEEN in json.dumps(options, default=str)
        _lock(environment, test=[SEEN], train=[HELD])

        assert SEEN not in ensure_held_back(environment).scenario_keys
        assert SEEN in readable_cases(both_failing, reader="coding_agent_mcp")

    def test_an_import_read_before_the_lock_is_applied_stays_shown(
        self, auth_client, user, workspace, environment
    ):
        """A person's import, then a lock, then a coding agent's first read: the one
        read applies the lock and marks the case it serves."""
        _key_holds_back(environment, [])
        made = auth_client.post(
            f"/simulate/api/harness-environments/{environment.id}/evidence-imports/",
            {"source_kind": "transcript", "transcripts": [TRANSCRIPT]},
            format="json",
        )
        assert made.status_code == 201, made.content
        case = EvidenceImportCase.no_workspace_objects.get(
            evidence_import_id=made.json()["id"]
        )
        lock = _lock(environment, test=[], train=list(KEYS))

        read = _tool(
            user,
            workspace,
            "get_evidence_import",
            _grant(),
            id=str(environment.id),
            import_id=made.json()["id"],
        )
        environment.refresh_from_db()
        stored = held_back(environment)

        assert str(case.id) in json.dumps(read, default=str)
        assert stored.locked_version_id == lock.id
        assert scenario_key_for(case) in stored.seen_keys
        key = _added(user, environment, case)
        assert key not in ensure_held_back(environment).scenario_keys

    def test_a_verify_leaves_out_the_test_cases_read_and_counts_them(
        self, user, environment
    ):
        client = self._read_by_key(user, environment)
        _lock(environment, test=[HELD, SEEN], train=[])

        run = _verify(environment)
        read = client.get(
            f"/simulate/api/harness-environments/{environment.id}/verify/{run.id}/"
        )

        assert run.payload["metadata"]["selected_scenario_keys"] == [HELD]
        assert verify_result(run)["read_cases_left_out"] == 1
        assert read.status_code == 200, read.content
        assert read.json()["read_cases_left_out"] == 1
        assert read.json()["held_back_by"] == "lock"
        assert SEEN not in read.content.decode()

    def test_a_persons_verify_before_the_lock_holds_back_the_whole_test_split(
        self, environment
    ):
        before = _verify(environment)
        assert before.payload["metadata"]["selected_scenario_keys"] == [HELD]
        _lock(environment, test=[HELD, SEEN], train=[])

        chosen = ensure_held_back(environment)

        assert chosen.scenario_keys == (HELD, SEEN)
        assert chosen.seen_keys == ()


class TestACallerThatReadsEveryCase:
    """An API key that is not a coding agent's, or MCP, can read every call of the run:
    an attempt holds none back from it, and the brief says so plainly."""

    FAILING = [f"case-{n:02d}" for n in range(15)]

    @pytest.mark.parametrize(
        "client", ["key_client", "auth_client"], ids=["api-key", "mcp"]
    )
    def test_is_told_no_case_is_held_back(self, request, source_run, client):
        ran = [
            LaunchScenario(
                key=key,
                name=f"Case {key}",
                passed=False,
                failing_sub_goals=["refunded"],
            )
            for key in self.FAILING
        ]
        # Enough failing cases that an Epoch's split would hold some back.
        assert split_held_back(
            str(source_run.id), {key: ["refunded"] for key in self.FAILING}
        )
        with (
            patch("simulate.selectors.agent_fix.scenario_results", return_value=ran),
            patch(
                "simulate.selectors.agent_fix_outside.scenario_results",
                return_value=ran,
            ),
        ):
            body = _brief(request.getfixturevalue(client), source_run).json()

        assert {one["key"] for one in body["targets"]} == set(self.FAILING)
        assert HELD_BACK_RULE not in body["instructions"]
        assert "This run holds no case back." in body["instructions"]

    def test_its_attempt_holds_none_back(self, key_client, both_failing, storage):
        submitted = _submit(key_client, both_failing)

        assert submitted.status_code == 201, submitted.content
        fix_run = AgentFixRun.no_workspace_objects.get(id=submitted.json()["id"])
        request = FixRequest.model_validate(fix_run.request)
        assert request.held_back_scenario_keys == []
        assert request.outside_candidate.reader is None


class TestLaunchOptionsHoldBack:
    """Launch options read before any attempt still leave out the cases the first one
    would hold back: the split is seeded by the run, so a caller could read them ahead."""

    FAILING = [f"case-{n:02d}" for n in range(15)]

    def _ran(self):
        return [
            LaunchScenario(
                key=key,
                name=f"Case {key}",
                passed=False,
                failing_sub_goals=["refunded", "greeted"],
            )
            for key in self.FAILING
        ]

    def _options(self, client, source_run, ran=None):
        with patch(
            "simulate.selectors.agent_fix.scenario_results",
            return_value=self._ran() if ran is None else ran,
        ):
            response = client.get(
                f"{EPOCHS}/launch-options/",
                {"source_run_id": str(source_run.test_execution_id)},
            )
        assert response.status_code == 200, response.content
        return response.json()

    def _split(self, source_run):
        return set(
            split_held_back(
                str(source_run.environment_id),
                {key: ["refunded", "greeted"] for key in self.FAILING},
            )
        )

    @pytest.mark.parametrize(
        "client", ["auth_client", "key_client"], ids=["mcp", "key"]
    )
    def test_a_caller_that_is_not_a_session_never_reads_the_split(
        self, request, source_run, client
    ):
        options = self._options(request.getfixturevalue(client), source_run)
        held = self._split(source_run)

        assert held
        shown = {one["key"] for one in options["scenarios"]}
        assert shown == set(self.FAILING) - held
        assert set(options["suggested"]["target_scenario_keys"]) == shown
        # Nor does the list of the cases a launch would hold back name them.
        assert options["held_back_scenario_keys"] == []
        text = json.dumps(options)
        assert [key for key in held if f'"{key}"' in text] == []

    @pytest.mark.parametrize(
        "client", ["auth_client", "key_client"], ids=["mcp", "key"]
    )
    def test_a_caller_that_is_not_a_session_never_reads_an_earlier_lock_s_test_case(
        self, request, source_run, client
    ):
        # The run's pair has no lock now, but an earlier one put KEYS[0] in test: a
        # launch holds it back, however few cases fail, though no sample would.
        _locked_version(source_run, test=[KEYS[0]], train=[KEYS[1]], unlocked=True)
        ran = [
            LaunchScenario(
                key=key,
                name=f"Case {key}",
                passed=False,
                failing_sub_goals=["refunded"],
            )
            for key in KEYS
        ]

        options = self._options(request.getfixturevalue(client), source_run, ran)

        assert {one["key"] for one in options["scenarios"]} == {KEYS[1]}
        assert options["suggested"]["target_scenario_keys"] == [KEYS[1]]
        assert options["held_back_scenario_keys"] == []

    @pytest.mark.parametrize(
        "client", ["auth_client", "key_client"], ids=["mcp", "key"]
    )
    def test_a_caller_that_is_not_a_session_still_reads_a_lock_s_failing_test_case(
        self, request, source_run, client
    ):
        # The run's pair is locked with KEYS[0] in test. Only the sample is left out,
        # none below twelve, so the test case stays listed: a caller that names it
        # gets it held back, as a launch on a lock holds back each test case named.
        _locked_version(source_run, test=[KEYS[0]], train=[KEYS[1]])
        ran = [
            LaunchScenario(
                key=key,
                name=f"Case {key}",
                passed=False,
                failing_sub_goals=["refunded"],
            )
            for key in KEYS
        ]

        options = self._options(request.getfixturevalue(client), source_run, ran)

        assert {one["key"] for one in options["scenarios"]} == set(KEYS)
        assert set(options["suggested"]["target_scenario_keys"]) == set(KEYS)
        assert options["held_back_scenario_keys"] == []

    @pytest.mark.parametrize(
        "client", ["auth_client", "key_client"], ids=["mcp", "key"]
    )
    def test_a_run_still_going_names_no_failing_case_to_a_caller_that_is_not_a_session(
        self, request, source_run, browser_client, client
    ):
        """Its split changes as more cases fail: any failing case may end up held back."""
        HostedHarnessJob.no_workspace_objects.filter(id=source_run.id).update(
            state="running"
        )

        options = self._options(request.getfixturevalue(client), source_run)
        session = self._options(browser_client, source_run)

        assert options["blocked"]["code"] == "fix_source_running"
        assert options["scenarios"] == []
        assert options["suggested"]["target_scenario_keys"] == []
        text = json.dumps(options)
        assert [key for key in self.FAILING if f'"{key}"' in text] == []
        assert {one["key"] for one in session["scenarios"]} == set(self.FAILING)

    def test_a_signed_in_session_reads_every_case(self, browser_client, source_run):
        options = self._options(browser_client, source_run)

        assert {one["key"] for one in options["scenarios"]} == set(self.FAILING)
        assert options["held_back_scenario_keys"]
        assert set(options["held_back_scenario_keys"]) <= set(self.FAILING)


ENVIRONMENTS = "/simulate/api/harness-environments"
# The planted Epoch is the environment's first, and its candidate its first attempt.
NEEDS_OVERRIDE = (
    "This version is Candidate 1 of Epoch 1, whose checks refused it. To make it the"
    " default, open Epoch 1 and ship it there with a reason."
)
EVERY_CALLER = pytest.mark.parametrize(
    "client",
    ["key_client", "auth_client", "browser_client"],
    ids=["api-key", "mcp", "session"],
)


def _move(client, environment, version_id):
    return client.post(
        f"{ENVIRONMENTS}/{environment.id}/versions/agent/{version_id}/default/",
        {"expected_default_id": str(environment.agent_version_id)},
        format="json",
    )


def _candidate_archive(fix_run):
    candidate = fix_run.candidates.get()
    return str(_runtime(candidate.agent_version_id).source["archive_artifact_id"])


CANNOT_SHIP = (
    "This version is Candidate 1 of Epoch 1, whose checks refused it, so it can't be"
    " made the default."
)
REFUSALS = {
    "must-pass": ("fix_candidate_needs_override", NEEDS_OVERRIDE),
    "held-back": ("fix_candidate_not_shippable", CANNOT_SHIP),
}


@pytest.fixture(params=list(REFUSALS))
def refused_by(request, planted):
    """The tier that refused the planted candidate: its must-pass check alone, which the
    Epoch ships over on a person's reason, or its held-back cases, which it never does."""
    if request.param == "held-back":
        verdict = _verdict(HELD)
        verdict["tiers"] = [
            {**tier, "status": "failed" if tier["name"] == "held-back" else "passed"}
            for tier in verdict["tiers"]
        ]
        AgentFixCandidate.no_workspace_objects.filter(fix_run=planted).update(
            verdict=verdict
        )
    return request.param


def _refused(response, refused_by):
    assert response.status_code == 409, response.content
    assert (response.json()["error"], response.json()["message"]) == REFUSALS[
        refused_by
    ]


@pytest.fixture
def connected(planted, organization, workspace, settings):
    """A connected agent in production, an environment that follows it, and a passed
    second version that is the planted Epoch's candidate."""
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    agent = AgentDefinition.objects.create(
        agent_name="support",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    production = _connect(agent)
    with patch(NUDGE):
        _preflight(production)
    following = _following(
        _built_from(
            _completed(_agent_environment(agent, 1), production),
            production,
            source_agent(),
        )
    )
    candidate = _connect(agent, parent=production, commit="b", trigger=Trigger.SYNC)
    assert store_agent(
        agent_version_id=candidate.id, agent=source_agent(), sdk_version="0.2.3"
    )
    with patch(NUDGE):
        _preflight(candidate)
    AgentFixCandidate.no_workspace_objects.filter(fix_run=planted).update(
        agent_version_id=candidate.id
    )
    return SimpleNamespace(
        agent=agent, production=production, candidate=candidate, following=following
    )


def _still_on_production(connected):
    connected.production.refresh_from_db()
    connected.following.refresh_from_db()
    assert connected.production.status == "active"
    assert connected.following.agent_version_id == connected.production.id


class TestARefusedCandidateShipsOnlyInItsEpoch:
    """Only an Epoch's winner becomes the default outside its Epoch. A candidate only its
    must-pass check refused ships in the Epoch, on a person's reason; any other refused
    candidate never does. No move, pin, upload or production change does it, whoever
    asks."""

    def test_only_a_must_pass_refusal_is_shipped_in_its_epoch(
        self, browser_client, planted, refused_by
    ):
        [read] = browser_client.get(f"{EPOCHS}/{planted.id}/").json()["candidates"]

        assert read["override"]["allowed"] is (refused_by == "must-pass")

    @EVERY_CALLER
    def test_moving_it_is_refused(self, request, planted, refused_by, client):
        environment = planted.environment
        before = environment.agent_version_id

        response = _move(
            request.getfixturevalue(client),
            environment,
            planted.candidates.get().agent_version_id,
        )

        _refused(response, refused_by)
        environment.refresh_from_db()
        assert environment.agent_version_id == before

    @EVERY_CALLER
    def test_uploading_its_tree_as_the_default_is_refused(
        self, request, planted, refused_by, user, workspace, storage, client
    ):
        """Reusing the exact refused archive ID is refused org-wide across environments,
        whereas a fresh re-zip of the same tree is scoped to the refusing agent/env."""
        uploaded = _uploaded_environment(user, workspace, storage)

        response = request.getfixturevalue(client).post(
            f"{ENVIRONMENTS}/{uploaded.id}/versions/agent/",
            {"archive_artifact_id": _candidate_archive(planted), "make_default": True},
            format="json",
        )

        _refused(response, refused_by)

    def test_making_it_production_is_refused(self, connected, refused_by):
        with patch(NUDGE), pytest.raises(HostedHarnessError) as refused:
            set_production(connected.candidate)

        assert (refused.value.code, refused.value.message) == REFUSALS[refused_by]
        _still_on_production(connected)

    def test_the_production_route_refuses_it_to_an_api_key(
        self, key_client, connected, refused_by
    ):
        with patch(NUDGE):
            response = key_client.post(
                f"{AGENTS}{connected.agent.id}/versions/{connected.candidate.id}"
                "/production/"
            )

        assert response.status_code == 409, response.content
        assert (response.json()["code"], response.json()["message"]) == REFUSALS[
            refused_by
        ]
        _still_on_production(connected)

    def test_the_winner_becomes_production(self, connected, planted):
        AgentFixCandidate.no_workspace_objects.filter(fix_run=planted).update(
            outcome="winner"
        )

        with patch(NUDGE):
            moved = set_production(connected.candidate)

        connected.candidate.refresh_from_db()
        connected.following.refresh_from_db()
        assert connected.candidate.status == "active"
        assert [str(one) for one in moved] == [str(connected.following.id)]
        assert connected.following.agent_version_id == connected.candidate.id

    def test_another_organization_s_same_archive_id_is_not_matched(
        self, planted, refused_by
    ):
        """Uploads are stored per organization: the same archive id elsewhere is another
        upload, and never names this organization's Epoch."""
        archive = _candidate_archive(planted)
        other = Organization.objects.create(name="Other org")

        refuse_outside_the_epoch(organization_id=other.id, archive_artifact_id=archive)
        with pytest.raises(HostedHarnessError) as refused:
            refuse_outside_the_epoch(
                organization_id=planted.organization_id, archive_artifact_id=archive
            )

        assert refused.value.code == REFUSALS[refused_by][0]

    def test_a_copy_uploaded_to_move_later_is_refused_at_the_move(
        self, browser_client, planted, refused_by, user, workspace, storage
    ):
        uploaded = _uploaded_environment(user, workspace, storage)
        made = browser_client.post(
            f"{ENVIRONMENTS}/{uploaded.id}/versions/agent/",
            {"archive_artifact_id": _candidate_archive(planted), "make_default": False},
            format="json",
        )
        assert made.status_code == 202, made.content
        copy = AgentVersion._base_manager.get(id=made.json()["agent_version"]["id"])
        assert _preflight(copy).status == "passed"

        _refused(_move(browser_client, uploaded, copy.id), refused_by)

    def test_a_candidate_still_being_checked_says_so(self, browser_client, planted):
        AgentFixRun.no_workspace_objects.filter(id=planted.id).update(
            state=State.RUNNING
        )
        AgentFixCandidate.no_workspace_objects.filter(fix_run=planted).update(
            outcome="pending", verdict=None
        )

        response = _move(
            browser_client,
            planted.environment,
            planted.candidates.get().agent_version_id,
        )

        assert response.status_code == 409, response.content
        assert (response.json()["error"], response.json()["message"]) == (
            "fix_candidate_still_checking",
            "This version is Candidate 1 of Epoch 1, which is still checking it. Wait"
            " for the Epoch to finish.",
        )

    # An ended Epoch relabels a pending candidate its report never named rejected.
    @pytest.mark.parametrize("outcome", ["pending", "rejected"])
    @pytest.mark.parametrize("state", [State.STOPPED, State.FAILED])
    def test_a_candidate_its_ended_epoch_never_checked_says_so(
        self, browser_client, planted, state, outcome
    ):
        """An Epoch that ended never finishes checking: no one is told to wait for it."""
        AgentFixRun.no_workspace_objects.filter(id=planted.id).update(state=state)
        AgentFixCandidate.no_workspace_objects.filter(fix_run=planted).update(
            outcome=outcome, verdict=None
        )

        response = _move(
            browser_client,
            planted.environment,
            planted.candidates.get().agent_version_id,
        )

        assert response.status_code == 409, response.content
        assert (response.json()["error"], response.json()["message"]) == (
            "fix_candidate_not_checked",
            "This version is Candidate 1 of Epoch 1, which ended before checking it, so"
            " it can't be made the default.",
        )

    def test_a_candidate_the_engine_rejected_with_no_verdict_is_not_unchecked(
        self, browser_client, planted
    ):
        """An Epoch that ended with no improvement checked its candidates: one rejected
        with no verdict is the engine's refusal, not one it never reached."""
        AgentFixCandidate.no_workspace_objects.filter(fix_run=planted).update(
            outcome="rejected", verdict=None
        )

        response = _move(
            browser_client,
            planted.environment,
            planted.candidates.get().agent_version_id,
        )

        assert response.status_code == 409, response.content
        assert (response.json()["error"], response.json()["message"]) == (
            "fix_candidate_not_shippable",
            CANNOT_SHIP,
        )

    def test_a_candidate_that_passed_but_was_not_picked_says_so(
        self, browser_client, planted
    ):
        verdict = _verdict(HELD)
        verdict.update(
            accepted=True,
            must_pass_regressions=[],
            tiers=[{**tier, "status": "passed"} for tier in verdict["tiers"]],
        )
        AgentFixCandidate.no_workspace_objects.filter(fix_run=planted).update(
            outcome="finalist", verdict=verdict
        )

        response = _move(
            browser_client,
            planted.environment,
            planted.candidates.get().agent_version_id,
        )

        # The Epoch's ship route ships a finalist that is not its winner neither way.
        assert response.status_code == 409, response.content
        assert (response.json()["error"], response.json()["message"]) == (
            "fix_candidate_not_picked",
            "This version is Candidate 1 of Epoch 1, whose checks passed, but Epoch 1"
            " picked another candidate, so it can't be made the default.",
        )

    @pytest.mark.parametrize("made_by", ["no-epoch", "winner"])
    def test_any_other_version_moves(self, browser_client, planted, made_by):
        candidate = planted.candidates.get()
        if made_by == "winner":
            AgentFixCandidate.no_workspace_objects.filter(id=candidate.id).update(
                outcome="winner"
            )
        else:
            AgentFixCandidate.no_workspace_objects.filter(id=candidate.id).delete()

        response = _move(
            browser_client, planted.environment, candidate.agent_version_id
        )

        # The move waits for the new pairing to validate, then lands.
        assert response.status_code == 202, response.content
        assert response.json()["validation"]["state"] == "validating"
        settle_validations(planted.environment)
        planted.environment.refresh_from_db()
        assert planted.environment.agent_version_id == candidate.agent_version_id


def _uploaded_environment(user, workspace, storage):
    """An environment whose agent is an uploaded folder, so an upload can replace it."""
    return _environment(user, workspace, "uploaded-env", storage, edit=_archive)


class TestAttemptQueryBounds:
    """The verdict poll and attempt counter stay bounded in query count and work."""

    def test_used_attempts_and_count_use_single_exists_query(
        self, auth_client, source_run
    ):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from simulate.selectors.agent_fix_outside import (
            used_attempts,
            used_attempts_count,
        )

        # Two unchecked failed retries (should not count and should not be loaded).
        for _ in range(2):
            failed = _submit(auth_client, source_run)
            assert failed.status_code == 201, failed.content
            close_fix_run(
                failed.json()["id"],
                State.FAILED,
                failure={"code": "fix_engine_failed", "message": "x"},
            )

        # One stopped attempt that already got a candidate verdict (counts).
        verdicted_resp = _submit(auth_client, source_run)
        assert verdicted_resp.status_code == 201, verdicted_resp.content
        verdicted = AgentFixRun.no_workspace_objects.get(id=verdicted_resp.json()["id"])
        AgentFixCandidate.no_workspace_objects.create(
            fix_run=verdicted,
            attempt=1,
            agent_version_id=verdicted.base_agent_version_id,
            patch_object_key="k",
            verdict={"accepted": False, "reason": "", "must_pass_regressions": []},
        )
        close_fix_run(verdicted.id, State.STOPPED)

        # One still-active attempt (counts).
        active_resp = _submit(
            auth_client,
            source_run,
            files={**FIXED, "agent.py": b"PROMPT = 'second-attempt'\n"},
        )
        assert active_resp.status_code == 201, active_resp.content
        active_id = active_resp.json()["id"]

        with CaptureQueriesContext(connection) as list_ctx:
            counted = used_attempts(source_run)

        assert [str(item.id) for item in counted] == [str(verdicted.id), active_id]
        assert len(list_ctx) == 1
        assert "EXISTS" in list_ctx[0]["sql"].upper()

        with CaptureQueriesContext(connection) as count_ctx:
            capped = used_attempts_count(source_run, limit=1)

        assert capped == 1
        assert len(count_ctx) == 1
        sql_upper = count_ctx[0]["sql"].upper()
        assert "EXISTS" in sql_upper
        assert "LIMIT 1" in sql_upper

    def test_verdict_poll_uses_slim_queryset_without_full_epoch_read(
        self, auth_client, source_run
    ):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        submitted = _submit(auth_client, source_run)
        assert submitted.status_code == 201, submitted.content
        attempt = AgentFixRun.no_workspace_objects.get(id=submitted.json()["id"])
        AgentFixCandidate.no_workspace_objects.create(
            fix_run=attempt,
            attempt=1,
            agent_version_id=attempt.base_agent_version_id,
            patch_object_key="k",
            verdict={"accepted": False, "reason": "", "must_pass_regressions": []},
        )
        close_fix_run(attempt.id, State.STOPPED)

        with CaptureQueriesContext(connection) as verdict_ctx:
            verdict_resp = auth_client.get(f"{EPOCHS}/{attempt.id}/verdict/")

        with CaptureQueriesContext(connection) as detail_ctx:
            detail_resp = auth_client.get(f"{EPOCHS}/{attempt.id}/")

        assert verdict_resp.status_code == 200, verdict_resp.content
        assert detail_resp.status_code == 200, detail_resp.content
        assert verdict_resp.json()["counted"] is True
        assert len(verdict_ctx) < len(detail_ctx)
        verdict_sql = "\n".join(q["sql"] for q in verdict_ctx)
        assert '"simulate_hosted_harness_job"."fix_run_id" IN' not in verdict_sql
        assert "SUM(" not in verdict_sql.upper()
