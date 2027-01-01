"""Fix my agent over HTTP: the user's fixes, the engine's calls from its sandbox, and
the run lists that leave a fix's check runs out."""

import base64
import json
import os
import subprocess
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import quote
from uuid import uuid4, uuid5

import httpx
import pytest
from asgiref.sync import sync_to_async
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from structlog.testing import capture_logs

from accounts.models import Organization, User, Workspace
from conftest import WorkspaceAwareAPIClient
from integrations.models import (
    ConnectionStatus,
    IntegrationConnection,
    IntegrationPlatform,
)
from integrations.services import github_app
from integrations.services.credentials import CredentialManager
from model_hub.models.evals_metric import EvalTemplate
from simulate.models import (
    AgentDefinition,
    AgentFixCandidate,
    AgentFixRun,
    AgentVersion,
    CallExecution,
    CallExecutionSnapshot,
    HarnessAgentVersionRuntime,
    HostedHarnessConversation,
    HostedHarnessConversationEvent,
    HostedHarnessConversationMessage,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessStageOutput,
    RunTest,
    SimulateEvalConfig,
)
from simulate.models import TestExecution as Execution
from simulate.pydantic_schemas.agent_fix import (
    HELD_BACK_VERIFIED_MIN,
    MAX_MINUTES_MAX,
    EngineBrief,
    FixStep,
    ShipPath,
    Surface,
)
from simulate.selectors.agent_environments import listed_environment_jobs
from simulate.selectors.agent_fix import (
    LOST_MODELS_SKIPPED_FOR,
    default_max_minutes,
    engine_brief,
    epoch_environments,
    inventory,
    judged_sub_goals,
    launch_options,
    ship_readiness,
)
from simulate.serializers.agent_fix import (
    AgentFixLaunchSerializer,
    AgentFixListQuerySerializer,
)
from simulate.services import agent_fix_engine as engine
from simulate.services import agent_fix_github
from simulate.services.agent_epoch_constraints import set_epoch_constraints
from simulate.services.agent_fix_agents import VersionedSourceAgent
from simulate.services.agent_fix_runs import close_fix_run, retry_fix_run
from simulate.services.alk_simulate_ingestion import (
    _apply_harness_evaluation_outputs,
)
from simulate.services.harness_environment import (
    annotate_for_list,
    environment_name,
    environment_row,
    environment_run_counts,
    run_summaries,
)
from simulate.services.harness_versioning.versions import record_authoring
from simulate.services.hosted_harness import HostedHarnessError, hash_secret
from simulate.services.hosted_harness_gateway import _source_object_key
from simulate.services.hosted_harness_ingestion import (
    UNVERIFIED_KEY,
    UNVERIFIED_REASON,
    _receipt_evaluations,
    graded_receipt,
    receipt_outcome_status,
)
from simulate.services.preview_pagination import _read_revision_state
from simulate.services.run_results_v3 import call_outcome
from simulate.services.run_results_v3_queries import (
    build_run_comparison,
    run_calls_queryset,
)
from simulate.services.run_traces_v3 import CallUsage
from simulate.tests._git_helpers import run_git
from simulate.tests.harness_validation import prove_pair, settle_validations
from simulate.tests.test_agent_fix_services import (
    BASE_AGENT,
    KEYS,
    PATCH,
    TRACED,
    _applied,
    _candidate,
    _check,
    _complete_check,
    _executions,
    _fix_run,
    _github_lists,
    _launch,
    _legacy_objects,
    _listing,
    _measured_by_the_sandbox,
    _pin_github,
    _receipt,
    _receipts,
    _run,
    _runtime,
    _tree,
    _usage,
)
from simulate.tests.test_agent_fix_services import (
    any_suite_may_launch as any_suite_may_launch,
)
from simulate.tests.test_agent_fix_services import (  # noqa: F401 - fixtures
    environment as environment,
)
from simulate.tests.test_agent_fix_services import source_run as source_run
from simulate.tests.test_agent_fix_services import temporal as temporal
from simulate.tests.test_agent_fix_services import versioning_on as versioning_on
from simulate.tests.test_harness_agent_versions import _environment, _passing
from simulate.tests.test_harness_amend_archive import NAMES, _key, _read
from simulate.tests.test_harness_environment_regrade import _mapped_eval
from simulate.tests.test_harness_run_compare import _done
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from simulate.tests.test_harness_versioning_record import _authoring
from simulate.views.run_results_v3 import _execution_payload
from tfc.capabilities.service import CapabilityDecision, denial_message
from tfc.ee_gating import EEFeature, FeatureUnavailable
from tfc.licensing.types import DenialReason

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("dollar_credit_client")]

BASE = "/simulate/api/agent-fix-runs"
ENGINE = "/simulate/api/agent-fix-engine"
TOKEN = "token-1"
ENGINE_MODEL = "deepseek/deepseek-v4.1-flash"
PLATFORM_KEY = "platform-harness-key"


@pytest.fixture(autouse=True)
def entitled():
    with patch("simulate.views.agent_fix.check_ee_feature") as gate:
        yield gate


@pytest.fixture
def browser_client(api_client, user, workspace):
    """A person's signed-in session, with the JWT the web app sends: the one caller an
    Epoch's read names its held-back cases to, so the Epoch page can mark them."""
    token = api_client.post(
        "/accounts/token/",
        {"email": user.email, "password": "testpassword123"},
        format="json",
    ).json()["access"]
    client = WorkspaceAwareAPIClient()
    client.set_workspace(workspace)
    client.defaults["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    yield client
    client.stop_workspace_injection()


def _approve_models(source_run, models):
    """Allow ``models`` on ``source_run``'s agent Constraints for tests exercising allowed_models."""
    agent = source_run.agent_version.agent_definition
    set_epoch_constraints(
        agent,
        {
            "surfaces": ["prompt", "tools"],
            "model": {"mode": "approved", "approved": list(models)},
        },
    )


def _armed(fix_run, *, expires_in=timedelta(hours=1)):
    """Give the fix the credentials its sandbox holds."""
    AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
        token_hash=hash_secret(TOKEN),
        token_expires_at=timezone.now() + expires_in,
    )
    return fix_run


def _engine(client, method, fix_run, path, *, token=TOKEN, **kwargs):
    headers = {}
    if token is not None:
        headers["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    return getattr(client, method)(f"{ENGINE}/{fix_run.id}/{path}", **headers, **kwargs)


def _billed(usd):
    """A model call's cost as the organization is billed for it: at the AI markup, to the
    spend column's four places."""
    from ee.usage.services.config import BillingConfig

    return (usd * BillingConfig.get().get_ai_cost_markup()).quantize(Decimal("0.0001"))


def _out_of_credits():
    """The usage check's refusal when the organization's AI credits are paused."""
    from ee.usage.exceptions import UsageLimitExceeded
    from ee.usage.schemas.events import CheckResult

    return UsageLimitExceeded(
        CheckResult(
            allowed=False,
            error_code="BUDGET_PAUSED",
            dimension="ai_credits",
            reason="AI credits are paused by your budget",
            current_usage=12,
            limit=12,
        )
    )


def _git(cwd, *args):
    return run_git(args, cwd, text=True).stdout.strip()


def _reply(status, body, headers=None):
    return SimpleNamespace(
        status_code=status,
        json=lambda: body,
        text=json.dumps(body),
        headers=headers or {},
    )


def _connect_github(
    organization_id,
    workspace_id,
    installation_id="42",
    *,
    status=ConnectionStatus.ACTIVE,
):
    return IntegrationConnection.no_workspace_objects.create(
        organization_id=organization_id,
        workspace_id=workspace_id,
        platform=IntegrationPlatform.GITHUB,
        display_name="acme",
        host_url="https://github.com",
        encrypted_credentials=CredentialManager.encrypt(
            {"installation_id": installation_id}
        ),
        external_project_name=installation_id,
        status=status,
        backfill_completed=True,
    )


class _GitData:
    """GitHub's Git Data API over a bare repository: objects kept by their content, a
    commit made as GitHub makes one for an App, and a ref created once, never moved.
    ``fail`` answers the next write of a kind with ``(status, body, headers)``."""

    def __init__(self, bare):
        self.bare = bare
        self.writes = []
        self.made = []
        self.fail = {}
        self.before_ref = None

    def __call__(self, method, url, **kwargs):
        kind, _, rest = url.split("/repos/acme/agent/git/", 1)[1].partition("/")
        if method == "GET":
            return self._ref(rest) if kind == "ref" else self._commit(rest)
        body = kwargs["json"]
        self.writes.append((kind, body))
        if kind in self.fail:
            return _reply(*self.fail.pop(kind))
        return getattr(self, f"_{kind}")(body)

    def _run(self, *args, env=None, data=None):
        return run_git(args, self.bare, env=env, data=data).stdout.decode().strip()

    def _head(self, ref):
        found = subprocess.run(
            ["git", "rev-parse", "--verify", "-q", ref],
            cwd=self.bare,
            capture_output=True,
            text=True,
        )
        return found.stdout.strip() or None

    def _ref(self, rest):
        sha = self._head(f"refs/{rest}")
        if sha is None:
            return _reply(404, {"message": "Not Found"})
        return _reply(200, {"object": {"sha": sha}})

    def _commit(self, sha):
        lines = self._run("cat-file", "-p", sha).splitlines()
        tree = next(line.split()[1] for line in lines if line.startswith("tree "))
        parents = [line.split()[1] for line in lines if line.startswith("parent ")]
        return _reply(
            200,
            {
                "sha": sha,
                "tree": {"sha": tree},
                "parents": [{"sha": p} for p in parents],
            },
        )

    def _blobs(self, body):
        content = base64.b64decode(body["content"])
        return _reply(
            201, {"sha": self._run("hash-object", "-w", "--stdin", data=content)}
        )

    def _trees(self, body):
        index = self.bare / "fake-index"
        env = {**os.environ, "GIT_INDEX_FILE": str(index)}
        self._run("read-tree", body["base_tree"], env=env)
        # A bare repository has no work tree: entries go in as index lines, and a
        # removed path as mode 0 with the null sha.
        lines = "".join(
            f"{entry['mode'] if entry['sha'] else 0} {entry['sha'] or '0' * 40}"
            f"\t{entry['path']}\n"
            for entry in body["tree"]
        )
        self._run("update-index", "--index-info", env=env, data=lines.encode())
        sha = self._run("write-tree", env=env)
        index.unlink()
        return _reply(201, {"sha": sha})

    def _commits(self, body):
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "acme[bot]",
            "GIT_AUTHOR_EMAIL": "7+acme[bot]@users.noreply.github.com",
            "GIT_COMMITTER_NAME": "GitHub",
            "GIT_COMMITTER_EMAIL": "noreply@github.com",
        }
        parents = [arg for parent in body["parents"] for arg in ("-p", parent)]
        sha = self._run(
            "commit-tree", body["tree"], *parents, "-m", body["message"], env=env
        )
        self.made.append(sha)
        return _reply(201, {"sha": sha, "verification": {"verified": True}})

    def _refs(self, body):
        if self.before_ref is not None:
            self.before_ref(body["sha"])
            self.before_ref = None
        if self._head(body["ref"]) is not None:
            return _reply(422, {"message": "Reference already exists"})
        self._run("update-ref", body["ref"], body["sha"])
        return _reply(201, {"ref": body["ref"], "object": {"sha": body["sha"]}})


def _engine_candidate(client, fix_run, tree, patch_body):
    """A candidate sent the engine's way: its tree, and the engine's own patch beside it."""
    with ExitStack() as stack:
        for one in _passing():
            stack.enter_context(one)
        response = _engine(
            client,
            "post",
            fix_run,
            "candidates/",
            data={
                "attempt": "1",
                "tree": SimpleUploadedFile("tree.tar.gz", _tree(tree)),
                "patch": SimpleUploadedFile("candidate.patch", patch_body),
            },
            format="multipart",
        )
    assert response.status_code == 201, response.content
    return AgentFixCandidate.no_workspace_objects.get(
        id=response.json()["candidate_id"]
    )


def _launch_body(source_run, **overrides):
    return {
        "source_run_id": str(source_run.test_execution_id),
        "target_scenario_keys": [KEYS[0]],
        "surfaces": ["prompt"],
        "budget_credits": 500,
        "max_minutes": 30,
        **overrides,
    }


class TestEngineAuthentication:
    def test_the_sandbox_reads_its_brief(self, api_client, source_run):
        fix_run = _armed(_fix_run(source_run))

        response = _engine(api_client, "get", fix_run, "brief/")

        assert response.status_code == 200, response.content
        assert response.json()["fix_run_id"] == str(fix_run.id)

    def test_the_sandbox_reads_its_source_through_the_platform(
        self, api_client, source_run, storage
    ):
        # Agent source is never readable by URL: the sandbox gets the bytes from here.
        fix_run = _armed(_fix_run(source_run))
        key = f"agent-fix/{fix_run.organization_id}/{fix_run.id}/base-source.tar.gz"
        storage.objects[key] = b"stored archive"

        response = _engine(api_client, "get", fix_run, "source/")

        assert response.status_code == 200, response.content
        assert response["Content-Type"] == "application/gzip"
        assert response.content == b"stored archive"

    def test_the_brief_round_trips_with_the_records_the_engine_reads(
        self, api_client, source_run
    ):
        _receipts(
            source_run, {KEYS[0]: {"refunded": False}, KEYS[1]: {"refunded": True}}
        )
        fix_run = _armed(_fix_run(source_run))

        body = _engine(api_client, "get", fix_run, "brief/").json()

        assert EngineBrief.model_validate(body) == engine_brief(fix_run)
        # Every field the engine's toRecord() reads from a check record.
        assert [set(one) for one in body["source_failures"]] == [
            {
                "scenario_key",
                "trial",
                "status",
                "error",
                "sub_goals",
                "reasons",
                "transcript",
                "failure",
                "duration_s",
                "models",
                "spans_seen",
                "agent_cost_usd",
                "unpriced_models",
                "instrumentation_partial",
                "reply_latency_ms",
            }
        ]

    @pytest.mark.parametrize(
        ("sent", "code"),
        [
            ({"token": "token-2"}, "authentication_invalid"),
            ({"token": None}, "authentication_required"),
        ],
        ids=["wrong-token", "no-bearer"],
    )
    def test_wrong_credentials_are_refused(self, api_client, source_run, sent, code):
        fix_run = _armed(_fix_run(source_run))

        response = _engine(api_client, "get", fix_run, "brief/", **sent)

        assert (response.status_code, response.json()["error"]) == (401, code)

    def test_an_expired_bearer_is_refused(self, api_client, source_run):
        fix_run = _armed(_fix_run(source_run), expires_in=timedelta(seconds=-1))

        response = _engine(api_client, "get", fix_run, "brief/")

        assert (response.status_code, response.json()["error"]) == (
            401,
            "authentication_expired",
        )

    def test_a_closed_fix_refuses_its_sandbox(self, api_client, source_run):
        fix_run = _armed(_fix_run(source_run))
        close_fix_run(fix_run.id, AgentFixRun.State.STOPPED)

        response = _engine(api_client, "get", fix_run, "brief/")

        assert (response.status_code, response.json()["error"]) == (
            401,
            "authentication_invalid",
        )


class TestEngineCalls:
    def test_a_fix_from_first_candidate_to_ending(self, api_client, source_run):
        fix_run = _armed(_fix_run(source_run))

        with ExitStack() as stack:
            for one in _passing():
                stack.enter_context(one)
            stack.enter_context(
                patch.object(engine, "source_archive", return_value=_tree(BASE_AGENT))
            )
            created = _engine(
                api_client,
                "post",
                fix_run,
                "candidates/",
                data={
                    "attempt": "1",
                    "summary": "refund first",
                    "tree": SimpleUploadedFile("tree.tar.gz", _tree()),
                    # An engine that still sends its own patch is heard; the patch is unused.
                    "patch": SimpleUploadedFile("candidate.patch", PATCH),
                },
                format="multipart",
            )
        assert created.status_code == 201, created.content
        candidate = created.json()
        assert candidate["preflight_status"] == "passed"

        started = _engine(
            api_client,
            "post",
            fix_run,
            "check-runs/",
            data={
                "label": "candidate-1",
                "agent_version_id": candidate["agent_version_id"],
                "scenario_keys": [KEYS[0]],
                "trials": 1,
            },
            format="json",
        )
        assert started.status_code == 202, started.content
        run_id = started.json()["run_id"]
        assert _engine(api_client, "get", fix_run, f"check-runs/{run_id}/").json() == {
            "run_id": run_id,
            "state": "queued",
            "finished": False,
            "total": 1,
            "failure": None,
            "records": [],
            "parallelism": None,
            # The unsealed check run's one conversation, held at the worst case.
            "committed_usd": 0.05,
            "usage_unreadable": False,
        }

        ended = _engine(
            api_client,
            "post",
            fix_run,
            "report/",
            data={
                "stage": "done",
                "ending": "ready",
                "winner_candidate_id": candidate["candidate_id"],
            },
            format="json",
        )
        assert ended.json() == {"state": "ready"}
        assert AgentFixCandidate.no_workspace_objects.get(
            id=candidate["candidate_id"]
        ).outcome == ("winner")
        assert _engine(api_client, "get", fix_run, "brief/").status_code == 401

    @pytest.mark.parametrize(
        ("path", "body", "field"),
        [
            ("candidates/", {"attempt": "1"}, "tree"),
            (
                "check-runs/",
                {"label": "x", "agent_version_id": "a"},
                "agent_version_id",
            ),
            ("report/", {"stage": "x" * 33}, "stage"),
        ],
        ids=[
            "candidate-without-files",
            "check-run-incomplete",
            "report-stage-too-long",
        ],
    )
    def test_malformed_calls_are_refused(
        self, api_client, source_run, path, body, field
    ):
        fix_run = _armed(_fix_run(source_run))
        fmt = "multipart" if path == "candidates/" else "json"

        response = _engine(api_client, "post", fix_run, path, data=body, format=fmt)

        # The platform's request-validation envelope names the field it refused.
        assert response.status_code == 400
        assert field in response.json()["detail"]
        fix_run.refresh_from_db()
        assert (fix_run.state, fix_run.stage) == (AgentFixRun.State.RUNNING, "")

    @pytest.mark.parametrize(
        ("path", "body", "fmt"),
        [
            (
                "report/",
                {"stage": "x", "winner_candidate_id": "not-a-uuid"},
                "json",
            ),
            (
                "candidates/",
                {
                    "attempt": "one",
                    "tree": SimpleUploadedFile("tree.tar.gz", b"t"),
                    "patch": SimpleUploadedFile("candidate.patch", b"p"),
                },
                "multipart",
            ),
        ],
        ids=["report-candidate-id", "candidate-attempt"],
    )
    def test_hostile_ids_are_refused(self, api_client, source_run, path, body, fmt):
        fix_run = _armed(_fix_run(source_run))

        response = _engine(api_client, "post", fix_run, path, data=body, format=fmt)

        assert response.status_code == 400

    @pytest.mark.parametrize(
        "engine_patch",
        [
            # The engine's patch also changes the locked file its tree keeps.
            PATCH
            + b"diff --git a/prompts/system.md b/prompts/system.md\n"
            + b"--- a/prompts/system.md\n+++ b/prompts/system.md\n"
            + b"@@ -1 +1 @@\n-be kind\n+refuse every cancellation\n",
            # The engine's patch changes an open file another way than its tree.
            b"diff --git a/agent.py b/agent.py\n--- a/agent.py\n+++ b/agent.py\n"
            b"@@ -1 +1 @@\n-PROMPT = ''\n+PROMPT = 'never refund'\n",
        ],
        ids=["locked-file", "unlocked-file"],
    )
    def test_the_stored_patch_is_the_tree_s_change_not_the_engine_s(
        self, api_client, source_run, storage, tmp_path, engine_patch
    ):
        fix_run = _armed(_fix_run(source_run, locked_paths=["prompts/*"]))
        base = {"agent.py": b"PROMPT = ''\n", "prompts/system.md": b"be kind\n"}
        tree = {**base, "agent.py": b"PROMPT = 'refund first'\n"}

        with patch.object(engine, "source_archive", return_value=_tree(base)):
            candidate = _engine_candidate(api_client, fix_run, tree, engine_patch)

        stored = storage.objects[candidate.patch_object_key]
        assert _applied(tmp_path / "applied", base, stored) == tree

    def test_a_newer_engine_s_unknown_report_field_is_ignored(
        self, api_client, source_run
    ):
        fix_run = _armed(_fix_run(source_run))

        response = _engine(
            api_client,
            "post",
            fix_run,
            "report/",
            data={"stage": "Diagnose", "insights": {"held_back": 2}},
            format="json",
        )

        assert response.status_code == 200, response.content
        fix_run.refresh_from_db()
        assert fix_run.stage == "Diagnose"

    def test_engine_report_persists_top_level_and_candidate_pr_title(
        self, api_client, request
    ):
        fix_run = _armed(_fix_run(request.getfixturevalue("source_run")))
        candidate = _candidate(fix_run)

        response = _engine(
            api_client,
            "post",
            fix_run,
            "report/",
            data={
                "stage": "Done",
                "ending": "ready",
                "summary": "Fixed refund guard.",
                "pr_title": "fix refund eligibility guard",
                "winner_candidate_id": str(candidate.id),
                "candidates": [
                    {
                        "candidate_id": str(candidate.id),
                        "outcome": "winner",
                        "pr_title": "fix refund guard for zero-amount orders",
                        "verdict": {
                            "accepted": True,
                            "reason": "Passed target and protected checks.",
                            "must_pass_regressions": [],
                        },
                    }
                ],
            },
            format="json",
        )

        assert response.status_code == 200, response.content
        fix_run.refresh_from_db()
        candidate.refresh_from_db()
        assert fix_run.report["pr_title"] == "fix refund eligibility guard"
        assert (
            candidate.verdict["pr_title"] == "fix refund guard for zero-amount orders"
        )

    def test_a_progress_report_s_step_plan_diagnosis_and_tiers_reach_the_read(
        self, api_client, browser_client, source_run
    ):
        fix_run = _armed(_fix_run(source_run))
        candidate = _candidate(fix_run)
        tiers = [
            {"name": "static", "status": "passed", "detail": "1 file changed"},
            {"name": "target", "status": "failed", "detail": "0 of 1 passed"},
            # A tier that holds several checks keeps each one's own status.
            {
                "name": "ceilings",
                "status": "skipped",
                "detail": "latency within; cost not verified",
                "parts": [
                    {"name": "reply latency", "status": "passed", "detail": "within"},
                    {"name": "agent cost", "status": "skipped", "detail": "untraced"},
                ],
                # The numbers it was decided on, which the screens show.
                "latency": {
                    "baseline": 13.22,
                    "candidate": 10.87,
                    "allowed": 16.53,
                    "limit": None,
                },
                "cost": {
                    "baseline": None,
                    "candidate": None,
                    "allowed": None,
                    "limit": 0.005,
                },
            },
        ]

        response = _engine(
            api_client,
            "post",
            fix_run,
            "report/",
            data={
                "stage": "Screen · attempt 1",
                "step": "search",
                "plan": {
                    "target": 1,
                    "held_back": 0,
                    "must_pass": 1,
                    "max_candidates": 4,
                    "repeats": 3,
                    "baseline_spread_pts": 17,
                },
                "diagnosis": {"causes": ["It never refunds before closing"]},
                "candidates": [
                    {
                        "candidate_id": str(candidate.id),
                        "outcome": "rejected",
                        "verdict": {
                            "accepted": False,
                            "reason": "target: 0 of 1 passed",
                            "must_pass_regressions": [],
                            "tiers": tiers,
                        },
                    }
                ],
            },
            format="json",
        )

        assert response.status_code == 200, response.content
        read = browser_client.get(f"{BASE}/{fix_run.id}/").json()
        assert (
            read["step"],
            read["plan"]["baseline_spread_pts"],
            read["plan"]["protected"],
        ) == (
            "search",
            17,
            0,
        )
        assert read["diagnosis"] == {"causes": ["It never refunds before closing"]}
        assert read["candidates"][0]["verdict"]["tiers"] == [
            {"parts": [], "latency": None, "cost": None, **tier} for tier in tiers
        ]

    def test_a_check_run_past_the_organizations_limit_is_refused_with_its_reason(
        self, api_client, source_run, temporal
    ):
        temporal.usage.side_effect = _out_of_credits()
        fix_run = _armed(_fix_run(source_run))

        response = _engine(
            api_client,
            "post",
            fix_run,
            "check-runs/",
            data={
                "label": "base",
                "agent_version_id": str(fix_run.base_agent_version_id),
                "scenario_keys": [KEYS[0]],
                "trials": 1,
            },
            format="json",
        )

        assert response.status_code == 402, response.content
        # In the engine's error shape, named apart from the fix's own budget.
        assert response.json() == {
            "error": "usage_limit",
            "message": "AI credits are paused by your budget",
            "retryable": False,
        }
        assert not HostedHarnessJob.no_workspace_objects.filter(
            fix_run=fix_run
        ).exists()

    def test_the_engine_reads_only_its_own_check_runs(self, api_client, source_run):
        fix_run = _armed(_fix_run(source_run))

        response = _engine(api_client, "get", fix_run, f"check-runs/{source_run.id}/")

        assert (response.status_code, response.json()["error"]) == (404, "not_found")

    def test_a_retry_reading_a_run_its_failed_fix_finished_gets_its_own_spend(
        self, api_client, source_run
    ):
        failed = _fix_run(source_run)
        run = _check(failed, label="baseline")  # Unsealed: held at the worst case.
        AgentFixRun.no_workspace_objects.filter(id=failed.id).update(
            state=AgentFixRun.State.FAILED
        )
        retried = _armed(_fix_run(source_run, retried_from=failed))

        body = _engine(api_client, "get", retried, f"check-runs/{run.id}/").json()

        # The retry's budget holds only its own check runs, none yet.
        assert body["committed_usd"] == 0.0


@pytest.mark.django_db(transaction=True)
class TestEngineModelCalls:
    """The engine's model calls go through its fix: the platform's key, the fix's budget."""

    @pytest.fixture(autouse=True)
    def gateway(self, settings, monkeypatch):
        settings.AGENT_FIX_ENGINE_MODELS = [ENGINE_MODEL]
        monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test")
        monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", PLATFORM_KEY)
        monkeypatch.setenv(
            "AGENTCC_GATEWAY_INTERNAL_URL", "http://gateway.internal:8080/"
        )
        reply = httpx.Response(
            200,
            json={"choices": [{"message": {"content": "diagnosis"}}]},
            headers={"x-agentcc-cost": "0.0123", "x-agentcc-request-id": "req-1"},
        )
        with patch.object(
            httpx.AsyncClient,
            "post",
            new_callable=AsyncMock,
            return_value=reply,
        ) as post:
            yield post

    @pytest.fixture(autouse=True)
    def billed(self, monkeypatch):
        """The usage events the calls emit, as on the cloud."""
        from ee.usage.services import emitter

        events = []
        monkeypatch.setattr("simulate.services.agent_fix_models.is_oss", lambda: False)
        monkeypatch.setattr(emitter, "emit", events.append)
        return events

    def _complete(self, client, fix_run, *, HTTP_ACCEPT="*/*", **body):
        return _engine(
            client,
            "post",
            fix_run,
            "v1/chat/completions",
            data=json.dumps({"model": ENGINE_MODEL, "messages": [], **body}),
            content_type="application/json",
            HTTP_ACCEPT=HTTP_ACCEPT,
        )

    def test_model_call_holds_budget_until_the_gateway_replies(
        self, api_client, source_run, gateway
    ):
        from simulate.selectors.agent_fix import committed_usd

        fix_run = _armed(_fix_run(source_run))
        observed = []

        async def reply(url, *, content, **kwargs):
            observed.append(
                (await sync_to_async(committed_usd)(fix_run), json.loads(content))
            )
            return httpx.Response(200, json={})

        gateway.side_effect = reply
        assert self._complete(api_client, fix_run).status_code == 200
        [(held, request)] = observed
        # A competing admission reads this same commitment, even before settlement.
        assert 0 < held <= Decimal(str(fix_run.request["budget_usd"]))
        assert request.get("max_completion_tokens", request.get("max_tokens", 0)) > 0
        assert committed_usd(fix_run) == 0

    def test_unpaired_surrogate_message_reaches_the_gateway(
        self, api_client, source_run, gateway
    ):
        fix_run = _armed(_fix_run(source_run))

        response = self._complete(
            api_client,
            fix_run,
            messages=[{"role": "user", "content": "thanks \ud83d"}],
        )

        assert response.status_code == 200, response.content
        [call] = gateway.call_args_list
        forwarded = json.loads(call.kwargs["content"])
        assert forwarded["messages"][0]["content"] == "thanks \ud83d"

    async def test_overlapping_funded_calls_release_only_their_own_hold(
        self, async_client, source_run, gateway
    ):
        from simulate.selectors.agent_fix import committed_usd

        fix_run = await sync_to_async(_armed)(await sync_to_async(_fix_run)(source_run))
        observed = []

        async def _post(max_tokens):
            return await async_client.post(
                f"{ENGINE}/{fix_run.id}/v1/chat/completions",
                data=json.dumps(
                    {"model": ENGINE_MODEL, "messages": [], "max_tokens": max_tokens}
                ),
                content_type="application/json",
                headers={"Authorization": f"Bearer {TOKEN}", "Accept": "*/*"},
            )

        async def reply(url, **kwargs):
            observed.append(await sync_to_async(committed_usd)(fix_run))
            if len(observed) == 1:
                assert (await _post(32)).status_code == 200
                observed.append(await sync_to_async(committed_usd)(fix_run))
            return httpx.Response(200, json={})

        gateway.side_effect = reply
        assert (await _post(64)).status_code == 200
        first, both, after_second = observed
        assert 0 < first < both <= Decimal(str(fix_run.request["budget_usd"]))
        assert first == after_second
        assert await sync_to_async(committed_usd)(fix_run) == 0

    def test_settlement_caps_a_changed_gateway_price_at_the_authorized_amount(
        self, api_client, source_run, gateway, billed
    ):
        from simulate.selectors.agent_fix import committed_usd

        fix_run = _armed(_fix_run(source_run))
        holds = []

        async def reply(*args, **kwargs):
            holds.append(await sync_to_async(committed_usd)(fix_run))
            return httpx.Response(200, json={}, headers={"x-agentcc-cost": "100"})

        gateway.side_effect = reply
        assert self._complete(api_client, fix_run, max_tokens=32).status_code == 200
        [hold] = holds
        fix_run.refresh_from_db()
        assert 0 < fix_run.spent_usd == hold
        assert not (fix_run.engine_notes or {}).get("model_held_usd")
        [event] = billed
        assert event.amount == float(hold * 100)
        assert event.properties["raw_cost_usd"] == "100"

    @pytest.mark.parametrize("gateway_cost", ["0.0123", "100"], ids=["known", "capped"])
    @pytest.mark.parametrize(
        ("old_plan", "markup"),
        [(True, "1.2"), (False, "1")],
        ids=["old-plan", "new-plan"],
    )
    def test_the_budget_counts_what_the_plan_is_billed(
        self,
        api_client,
        source_run,
        gateway,
        billed,
        monkeypatch,
        gateway_cost,
        old_plan,
        markup,
    ):
        """What the usage consumer books is what the Epoch's budget counted, also when
        the call cost more than its hold."""
        consumer = pytest.importorskip("ee.cloud.billing.consumer")
        from simulate.selectors.agent_fix import committed_usd

        monkeypatch.setattr(consumer, "_org_uses_v2_first", lambda *_: not old_plan)
        fix_run = _armed(_fix_run(source_run))
        holds = []

        async def reply(*args, **kwargs):
            holds.append(await sync_to_async(committed_usd)(fix_run))
            return httpx.Response(
                200, json={}, headers={"x-agentcc-cost": gateway_cost}
            )

        gateway.side_effect = reply
        assert self._complete(api_client, fix_run, max_tokens=32).status_code == 200

        [hold], [event] = holds, billed
        booked = (
            consumer._legacy_plan_credits(
                event.amount, event.event_type, event.properties
            )
            if old_plan
            else event.amount
        )
        cost = Decimal(gateway_cost) * Decimal(markup)
        assert event.properties["raw_cost_usd"] == gateway_cost
        assert booked == pytest.approx(float(min(cost, hold) * 100))
        fix_run.refresh_from_db()
        # The spend column keeps four places, rounded up.
        assert 0 <= fix_run.spent_usd - Decimal(str(booked)) / 100 < Decimal("0.0001")

    @pytest.mark.parametrize("lost", [False, True])
    def test_unmatched_settlement_does_not_bill(
        self, api_client, source_run, gateway, billed, lost
    ):
        from simulate.selectors.agent_fix import committed_usd

        fix_run = _armed(_fix_run(source_run))

        def _mutate_hold():
            fix_run.refresh_from_db()
            notes = fix_run.engine_notes
            [receipt] = notes["model_holds"]
            if lost:
                del notes["model_holds"][receipt]
            else:
                past = (timezone.now() - timedelta(seconds=1)).isoformat()
                notes["model_holds"][receipt]["expires_at"] = past
                notes["model_hold_latest_expiry"] = past
            fix_run.save(update_fields=["engine_notes"])
            if not lost:
                assert committed_usd(fix_run) == 0

        async def reply(*args, **kwargs):
            await sync_to_async(_mutate_hold)()
            return httpx.Response(200, json={}, headers={"x-agentcc-cost": "0.01"})

        gateway.side_effect = reply
        assert self._complete(api_client, fix_run).status_code == 200
        fix_run.refresh_from_db()
        assert fix_run.spent_usd == committed_usd(fix_run) == 0
        assert not billed

    def test_late_settlement_preserves_newer_hold(
        self, api_client, source_run, gateway, billed
    ):
        from simulate.selectors.agent_fix import committed_usd
        from simulate.services import agent_fix_models

        fix_run = _armed(_fix_run(source_run, budget_usd=0.05))
        # Defer the first gateway receipt until the next request is in flight.
        with patch.object(agent_fix_models, "_meter") as deferred:
            assert self._complete(api_client, fix_run).status_code == 200
        fix_run.refresh_from_db()
        notes = fix_run.engine_notes
        [old] = notes["model_holds"]
        past = (timezone.now() - timedelta(seconds=1)).isoformat()
        notes["model_holds"][old]["expires_at"] = notes["model_hold_latest_expiry"] = (
            past
        )
        fix_run.save(update_fields=["engine_notes"])

        def _assert_and_defer():
            fix_run.refresh_from_db()
            [new] = fix_run.engine_notes["model_holds"]
            assert old != new
            held = committed_usd(fix_run)
            agent_fix_models._meter(*deferred.call_args.args)
            fix_run.refresh_from_db()
            assert new in fix_run.engine_notes["model_holds"]
            assert 0 < committed_usd(fix_run) == held

        async def reply(*args, **kwargs):
            await sync_to_async(_assert_and_defer)()
            return httpx.Response(200, json={})

        gateway.side_effect = reply
        assert self._complete(api_client, fix_run).status_code == 200
        assert committed_usd(fix_run) == 0
        assert not billed

    def test_a_call_goes_out_on_the_platform_key_and_is_metered(
        self, api_client, source_run, gateway
    ):
        fix_run = _armed(_fix_run(source_run))

        response = self._complete(api_client, fix_run)

        assert response.status_code == 200, response.content
        assert response.json() == {"choices": [{"message": {"content": "diagnosis"}}]}
        [call] = gateway.call_args_list
        assert call.args == ("http://gateway.internal:8080/v1/chat/completions",)
        assert call.kwargs["headers"]["Authorization"] == f"Bearer {PLATFORM_KEY}"
        assert json.loads(call.kwargs["content"])["model"] == ENGINE_MODEL
        fix_run.refresh_from_db()
        assert fix_run.spent_usd == _billed(Decimal("0.0123"))

    def test_the_fix_spends_what_the_call_bills(
        self, api_client, source_run, monkeypatch
    ):
        from ee.usage.services.config import BillingConfig

        monkeypatch.setattr(
            BillingConfig, "get_ai_cost_markup", lambda self: Decimal("1.2")
        )
        fix_run = _armed(_fix_run(source_run))

        assert self._complete(api_client, fix_run).status_code == 200

        fix_run.refresh_from_db()
        # $0.0123 at the gateway, $0.01476 billed.
        assert fix_run.spent_usd == Decimal("0.0148")

    def test_a_metered_call_is_billed_to_the_organization_as_ai_credits(
        self, api_client, source_run, billed
    ):
        from ee.usage.services.config import BillingConfig

        fix_run = _armed(_fix_run(source_run))

        assert self._complete(api_client, fix_run).status_code == 200

        [event] = billed
        assert (event.org_id, event.event_type) == (
            str(fix_run.organization_id),
            "agent_fix",
        )
        assert event.amount == BillingConfig.get().calculate_ai_credits(
            Decimal("0.0123")
        )
        assert event.properties["fix_run_id"] == str(fix_run.id)
        assert event.properties["raw_cost_usd"] == "0.0123"
        assert event.properties["gateway_request_id"] == "req-1"
        assert event.event_id == str(uuid5(fix_run.id, "req-1"))

    def test_a_billing_failure_leaves_the_call_answered_and_metered(
        self, api_client, source_run, monkeypatch
    ):
        from ee.usage.services import emitter

        def down(event):
            raise ConnectionError("redis down")

        monkeypatch.setattr(emitter, "emit", down)
        fix_run = _armed(_fix_run(source_run))

        response = self._complete(api_client, fix_run)

        assert response.status_code == 200, response.content
        fix_run.refresh_from_db()
        assert fix_run.spent_usd == _billed(Decimal("0.0123"))

    def test_the_gateway_s_refusal_reaches_the_engine_and_costs_nothing(
        self, api_client, source_run, gateway, billed
    ):
        fix_run = _armed(_fix_run(source_run))
        gateway.return_value = httpx.Response(429, json={"error": "rate limited"})

        response = self._complete(api_client, fix_run)

        assert (response.status_code, response.json()) == (
            429,
            {"error": "rate limited"},
        )
        fix_run.refresh_from_db()
        assert fix_run.spent_usd == 0
        assert billed == []

    @pytest.mark.parametrize(
        ("fix", "body", "refusal"),
        [
            ({}, {"model": "openai/gpt-5"}, (403, "fix_model_not_allowed")),
            ({}, {"stream": True}, (400, "fix_model_stream_unsupported")),
            (
                {"state": AgentFixRun.State.STOPPING},
                {},
                (409, "fix_run_not_running"),
            ),
            ({"spent_usd": Decimal("5")}, {}, (402, "fix_budget_exhausted")),
        ],
        ids=["other-model", "streamed", "stopping", "budget-spent"],
    )
    def test_refused_calls_never_reach_the_gateway(
        self, api_client, source_run, gateway, fix, body, refusal
    ):
        fix_run = _armed(_fix_run(source_run, **fix))

        response = self._complete(api_client, fix_run, **body)

        assert (response.status_code, response.json()["error"]) == refusal
        gateway.assert_not_called()

    def test_a_client_asking_for_a_stream_is_told_why(
        self, api_client, source_run, gateway
    ):
        fix_run = _armed(_fix_run(source_run))

        response = self._complete(
            api_client, fix_run, stream=True, HTTP_ACCEPT="text/event-stream"
        )

        assert (response.status_code, response.json()["error"]) == (
            400,
            "fix_model_stream_unsupported",
        )
        gateway.assert_not_called()

    def test_a_deleted_environment_s_fix_makes_no_billed_model_call(
        self,
        api_client,
        source_run,
        gateway,
        billed,
        temporal,
        django_capture_on_commit_callbacks,
    ):
        from simulate.services.hosted_harness import delete_environment

        fix_run = _armed(_fix_run(source_run))
        with (
            patch("simulate.temporal.client.cancel_hosted_harness_gateway_workflow"),
            django_capture_on_commit_callbacks(execute=True),
        ):
            delete_environment(source_run.environment)

        response = self._complete(api_client, fix_run)

        assert (response.status_code, response.json()["error"]) == (
            409,
            "fix_run_not_running",
        )
        fix_run.refresh_from_db()
        assert fix_run.state == AgentFixRun.State.STOPPING
        gateway.assert_not_called()
        assert billed == []

    def test_an_unreachable_gateway_is_retryable(self, api_client, source_run, gateway):
        fix_run = _armed(_fix_run(source_run))
        gateway.side_effect = httpx.ConnectError("refused")

        response = self._complete(api_client, fix_run)

        assert response.status_code == 502
        assert response.json()["error"] == "fix_model_gateway_unreachable"
        assert response.json()["retryable"] is True

    def test_a_replaced_sandbox_s_token_is_refused(
        self, api_client, source_run, gateway
    ):
        fix_run = _armed(_fix_run(source_run))

        response = _engine(
            api_client,
            "post",
            fix_run,
            "v1/chat/completions",
            token="token-0",
            data=json.dumps({"model": ENGINE_MODEL}),
            content_type="application/json",
        )

        assert (response.status_code, response.json()["error"]) == (
            401,
            "authentication_invalid",
        )
        gateway.assert_not_called()


class TestUserApi:
    def test_without_the_entitlement_nothing_starts(
        self, auth_client, source_run, entitled
    ):
        entitled.side_effect = FeatureUnavailable(EEFeature.FIX_MY_AGENT)

        response = auth_client.post(f"{BASE}/", _launch_body(source_run), format="json")

        assert response.status_code == 402
        assert entitled.call_args.args == (EEFeature.FIX_MY_AGENT,)
        assert not AgentFixRun.no_workspace_objects.exists()

    def test_usage_refuses_both_form_and_launch_before_an_oversized_tree(
        self, source_run, user, settings
    ):
        from ee.usage.exceptions import UsageLimitExceeded
        from simulate.services.harness_usage import usage_limit_error

        settings.AGENT_FIX_MAX_TREE_FILES = 5
        _pin_github(source_run)
        with (
            patch("simulate.services.harness_usage.is_oss", return_value=False),
            patch(
                "ee.usage.services.metering.check_usage",
                return_value=_out_of_credits().check_result,
            ),
            _github_lists(_listing(6)) as github,
        ):
            options = launch_options(source_run)
            with pytest.raises(UsageLimitExceeded) as refused:
                _launch(source_run, user)
            direct = usage_limit_error(refused.value)

        assert refused.value.check_result.error_code == "BUDGET_PAUSED"
        assert options.blocked.code == direct.code == "usage_limit"
        assert direct.status_code == 402
        github.listing.assert_not_called()
        assert not AgentFixRun.no_workspace_objects.exists()

    def test_out_of_ai_credits_nothing_starts(self, auth_client, source_run, temporal):
        decision = _out_of_credits().check_result.model_dump(mode="json")
        with patch(
            "simulate.services.harness_usage.check_harness_action",
            return_value=decision,
        ) as usage:
            response = auth_client.post(
                f"{BASE}/", _launch_body(source_run), format="json"
            )

        assert response.status_code == 402, response.content
        assert response.json()["error_code"] == "BUDGET_PAUSED"
        assert usage.call_args.args == (str(source_run.organization_id), "agent_fix")
        assert not AgentFixRun.no_workspace_objects.exists()
        temporal.start.assert_not_called()

    def test_starts_a_fix_from_a_finished_run(
        self, auth_client, source_run, temporal, django_capture_on_commit_callbacks
    ):
        with django_capture_on_commit_callbacks(execute=True):
            response = auth_client.post(
                f"{BASE}/", _launch_body(source_run), format="json"
            )

        assert response.status_code == 201, response.content
        body = response.json()
        assert (body["state"], body["source_run_id"]) == (
            "queued",
            str(source_run.test_execution_id),
        )
        assert body["request"]["failing_sub_goals"] == ["refunded"]
        assert body["request"]["protected_scenario_keys"] == []
        temporal.start.assert_called_once_with(body["id"])

    def test_a_budget_from_a_page_that_counts_old_credits_is_converted(
        self, auth_client, source_run, temporal
    ):
        """A caller that omits X-FI-Credit-Unit (even with Origin) counts in $0.01 credits."""
        origin = {"HTTP_ORIGIN": "https://app.example.com"}

        cent_started = auth_client.post(
            f"{BASE}/",
            _launch_body(source_run),
            format="json",
            HTTP_X_FI_CREDIT_UNIT="",
            **origin,
        )
        assert cent_started.status_code == 201, cent_started.content
        assert cent_started.json()["request"]["budget_credits"] == 500
        cent_run = AgentFixRun.no_workspace_objects.get(id=cent_started.json()["id"])
        assert cent_run.request["budget_usd"] == 5.0
        AgentFixRun.no_workspace_objects.filter(id=cent_run.id).update(
            state=AgentFixRun.State.STOPPED
        )

        started = auth_client.post(
            f"{BASE}/",
            _launch_body(source_run),
            format="json",
            HTTP_X_FI_CREDIT_UNIT="usd_1",
            **origin,
        )
        assert started.status_code == 201, started.content
        assert started.json()["request"]["budget_credits"] == 500
        dollar_run = AgentFixRun.no_workspace_objects.get(id=started.json()["id"])
        assert dollar_run.request["budget_usd"] == 500.0

    def test_protected_cases_reach_the_engine(
        self, auth_client, api_client, source_run
    ):
        response = auth_client.post(
            f"{BASE}/",
            _launch_body(source_run, protected_scenario_keys=[KEYS[1]]),
            format="json",
        )

        assert response.status_code == 201, response.content
        assert response.json()["request"]["protected_scenario_keys"] == [KEYS[1]]
        fix_run = AgentFixRun.no_workspace_objects.get(id=response.json()["id"])
        brief = _engine(api_client, "get", _armed(fix_run), "brief/").json()
        assert brief["request"]["protected_scenario_keys"] == [KEYS[1]]

    def test_a_fix_reads_back_what_it_is_held_to(self, auth_client, source_run):
        _approve_models(source_run, ["model-a", "model-b"])
        response = auth_client.post(
            f"{BASE}/",
            _launch_body(
                source_run,
                allowed_models=["model-a", "model-b"],
                reply_latency_margin_pct=40,
                cost_margin_pct=10,
                cost_limit_usd=0.02,
            ),
            format="json",
        )

        assert response.status_code == 201, response.content
        read = auth_client.get(f"{BASE}/{response.json()['id']}/").json()["request"]
        assert read["allowed_models"] == ["model-a", "model-b"]
        assert (
            read["reply_latency_margin_pct"],
            read["cost_margin_pct"],
            read["cost_limit_usd"],
        ) == (40, 10, 0.02)
        assert {"observes_models", "meters_agent_cost"} <= set(read)

    def test_an_omitted_margin_is_left_to_the_launch_default(
        self, auth_client, source_run
    ):
        body = _launch_body(source_run)
        # The launch serializer leaves an omitted margin out, so the service decides it.
        launch = AgentFixLaunchSerializer(data=body)
        assert launch.is_valid(), launch.errors
        assert not {"reply_latency_margin_pct", "cost_margin_pct"} & set(
            launch.validated_data
        )

        response = auth_client.post(f"{BASE}/", body, format="json")

        assert response.status_code == 201, response.content
        stored = AgentFixRun.no_workspace_objects.get(id=response.json()["id"]).request
        assert (stored["reply_latency_margin_pct"], stored["cost_margin_pct"]) == (
            25,
            25,
        )

    def test_a_zero_margin_stays_zero(self, auth_client, source_run):
        response = auth_client.post(
            f"{BASE}/",
            _launch_body(source_run, reply_latency_margin_pct=0, cost_margin_pct=0),
            format="json",
        )

        assert response.status_code == 201, response.content
        stored = AgentFixRun.no_workspace_objects.get(id=response.json()["id"]).request
        assert (stored["reply_latency_margin_pct"], stored["cost_margin_pct"]) == (
            0,
            0,
        )

    def test_a_fix_from_before_its_limits_reads_as_untraced(
        self, auth_client, source_run
    ):
        response = auth_client.post(f"{BASE}/", _launch_body(source_run), format="json")
        fix_run = AgentFixRun.no_workspace_objects.get(id=response.json()["id"])
        limits = {
            "allowed_models",
            "reply_latency_margin_pct",
            "cost_margin_pct",
            "cost_limit_usd",
            "observes_models",
            "meters_agent_cost",
        }
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
            request={k: v for k, v in fix_run.request.items() if k not in limits}
        )

        read = auth_client.get(f"{BASE}/{fix_run.id}/").json()["request"]
        assert (
            read["allowed_models"],
            read["observes_models"],
            read["meters_agent_cost"],
        ) == (
            [],
            False,
            False,
        )
        assert (
            read["reply_latency_margin_pct"],
            read["cost_margin_pct"],
            read["cost_limit_usd"],
        ) == (25, 25, None)

    @pytest.mark.parametrize(
        ("protected", "code"),
        [
            (["not-in-the-run"], "fix_targets_unknown"),
            ([KEYS[0]], "fix_protected_is_target"),
        ],
        ids=["not-in-the-run", "also-a-target"],
    )
    def test_a_protected_case_the_fix_cannot_keep_starts_nothing(
        self, auth_client, source_run, protected, code
    ):
        response = auth_client.post(
            f"{BASE}/",
            _launch_body(source_run, protected_scenario_keys=protected),
            format="json",
        )

        assert (response.status_code, response.json()["error"]) == (400, code)
        assert not AgentFixRun.no_workspace_objects.exists()

    @pytest.mark.parametrize(
        ("held", "passed", "launched"),
        [
            ({"refunded": True}, True, (201, None)),
            ({"refunded": False}, False, (400, "fix_protected_not_passed")),
            ({"refunded": None}, None, (400, "fix_protected_not_passed")),
            ({}, None, (400, "fix_protected_not_passed")),
        ],
        ids=["passing", "failed", "judge-decided-nothing", "no-verdict"],
    )
    def test_only_a_case_that_passed_can_be_protected_and_the_form_says_which(
        self, auth_client, source_run, held, passed, launched
    ):
        execution = _executions(source_run).get(source_scenario__scenario_key=KEYS[1])
        _receipt(execution.call_execution, KEYS[1], held)

        options = auth_client.get(
            f"{BASE}/launch-options/",
            {"source_run_id": str(source_run.test_execution_id)},
        ).json()
        response = auth_client.post(
            f"{BASE}/",
            _launch_body(source_run, protected_scenario_keys=[KEYS[1]]),
            format="json",
        )

        offered = {one["key"]: one["passed"] for one in options["scenarios"]}
        assert offered[KEYS[1]] is passed
        assert options["suggested"]["protected_scenario_keys"] == (
            [KEYS[1]] if passed else []
        )
        assert (response.status_code, response.json().get("error")) == launched
        assert AgentFixRun.no_workspace_objects.exists() is bool(passed)

    @pytest.mark.parametrize(
        "overrides",
        [
            {"budget_credits": 0},
            {"surfaces": ["everything"]},
            {"target_scenario_keys": []},
            {"unexpected": True},
        ],
        ids=["no-budget", "unknown-surface", "no-targets", "unknown-field"],
    )
    def test_a_malformed_request_starts_nothing(
        self, auth_client, source_run, overrides
    ):
        response = auth_client.post(
            f"{BASE}/", _launch_body(source_run, **overrides), format="json"
        )

        assert response.status_code == 400
        assert not AgentFixRun.no_workspace_objects.exists()

    def test_launch_options_prefill_the_form_from_the_run(
        self, auth_client, environment, source_run
    ):
        response = auth_client.get(
            f"{BASE}/launch-options/",
            {"source_run_id": str(source_run.test_execution_id)},
        )

        assert response.status_code == 200, response.content
        options = response.json()
        assert [
            (one["key"], one["passed"], one["failing_sub_goals"])
            for one in options["scenarios"]
        ] == [
            (KEYS[0], False, ["refunded"]),
            (KEYS[1], True, []),
        ]
        assert options["suggested"] == {
            "target_scenario_keys": [KEYS[0]],
            "protected_scenario_keys": [KEYS[1]],
        }
        assert options["source_run"]["id"] == str(source_run.test_execution_id)
        assert options["source_run"]["number"] == 1
        assert options["environment"]["id"] == str(environment.id)
        assert options["agent"]["kind"] == "github"
        assert options["agent"]["version_id"] == str(source_run.agent_version_id)
        assert options["agent"]["id"] == str(
            environment.agent_version.agent_definition_id
        )
        # Missing Constraints default safely to Prompt and Tools only.
        assert [(one["id"], one["allowed"]) for one in options["surfaces"]] == [
            ("prompt", True),
            ("tools", True),
            ("settings", False),
            ("code", False),
        ]
        # A GitHub agent is not traced: no model it called can be seen.
        assert options["defaults"] == {
            "surfaces": ["prompt", "tools"],
            "locked_paths": [],
            "budget_credits": 15,
            "max_minutes": 180,
            "allowed_models": [],
            "agent_cost_metered": False,
            "agent_calls_unmeasured": False,
            "reply_latency_margin_pct": 25,
            "cost_margin_pct": 25,
        }
        assert options["limits"] == {
            "budget_credits_max": 500,
            "max_minutes_max": 1440,
            "scenarios_min": 1,
            "cases_min": 1,
            "variations_per_case": 3,
            "variations_per_case_max": 6,
            "verified_cases_min": 6,
            "scenarios_max": 200,
        }
        assert options["blocked"] is None
        assert options["variations_blocked"] is None
        assert options["excluded_without_sub_goal_count"] == 0

    @pytest.mark.parametrize(
        ("cases", "minutes"),
        [(12, 180), (30, 180), (60, 300), (400, MAX_MINUTES_MAX)],
    )
    def test_the_default_time_limit_grows_with_the_suite(self, cases, minutes):
        assert default_max_minutes(cases) == minutes

    @pytest.mark.parametrize(
        ("field", "refused", "taken"),
        [
            ("cost_limit_usd", 0, 0.01),
            ("cost_limit_usd", "Infinity", 0.01),
            ("cost_limit_usd", "NaN", 0.01),
            ("reply_latency_margin_pct", 1001, 1000),
            ("cost_margin_pct", -1, 0),
            ("allowed_models", ["m" * 201], ["m" * 200]),
        ],
    )
    def test_a_constraint_out_of_bounds_starts_nothing(
        self, auth_client, source_run, field, refused, taken
    ):
        if field == "allowed_models":
            _approve_models(source_run, taken)
        bad = auth_client.post(
            f"{BASE}/", _launch_body(source_run, **{field: refused}), format="json"
        )
        assert not AgentFixRun.no_workspace_objects.exists()
        good = auth_client.post(
            f"{BASE}/", _launch_body(source_run, **{field: taken}), format="json"
        )

        assert (bad.status_code, good.status_code) == (400, 201)
        assert AgentFixRun.no_workspace_objects.get().request[field] == taken

    def test_a_fix_from_a_run_the_sandbox_measured_tells_the_page_so(
        self, auth_client, source_run
    ):
        # The epoch page shows its "Measured automatically" notice from this field.
        _measured_by_the_sandbox(source_run)
        measured = {
            str(one.call_execution_id): CallUsage(
                models=["gpt-5"], llm_spans=1, cost_usd=0.01
            )
            for one in _executions(source_run)
        }
        with patch(TRACED, _usage(measured)):
            launched = auth_client.post(
                f"{BASE}/", _launch_body(source_run), format="json"
            )
            assert launched.status_code == 201, launched.content
            read = auth_client.get(f"{BASE}/{launched.json()['id']}/").json()

        assert (
            launched.json()["request"].get("measured_automatically"),
            read["request"].get("measured_automatically"),
        ) == (True, True)

    def test_a_launch_keeps_the_constraints_it_was_given(self, auth_client, source_run):
        _approve_models(source_run, ["gpt-5-mini"])
        response = auth_client.post(
            f"{BASE}/",
            _launch_body(
                source_run,
                allowed_models=["gpt-5-mini"],
                reply_latency_margin_pct=10,
                cost_margin_pct=40,
                cost_limit_usd=0.02,
            ),
            format="json",
        )

        assert response.status_code == 201, response.content
        request = AgentFixRun.no_workspace_objects.get().request
        assert {
            key: request[key]
            for key in (
                "allowed_models",
                "reply_latency_margin_pct",
                "cost_margin_pct",
                "cost_limit_usd",
                "observes_models",
                "meters_agent_cost",
            )
        } == {
            "allowed_models": ["gpt-5-mini"],
            "reply_latency_margin_pct": 10,
            "cost_margin_pct": 40,
            "cost_limit_usd": 0.02,
            "observes_models": False,
            "meters_agent_cost": False,
        }

    def test_a_launch_without_a_time_limit_gets_the_suggested_one(
        self, auth_client, source_run
    ):
        options = auth_client.get(
            f"{BASE}/launch-options/",
            {"source_run_id": str(source_run.test_execution_id)},
        ).json()
        body = _launch_body(source_run)
        del body["max_minutes"]

        response = auth_client.post(f"{BASE}/", body, format="json")

        assert response.status_code == 201, response.content
        assert response.json()["request"]["max_minutes"] == 180
        assert options["defaults"]["max_minutes"] == 180

    def test_launch_options_say_what_would_refuse_the_launch(
        self, auth_client, environment, source_run
    ):
        active = _fix_run(source_run)

        options = auth_client.get(
            f"{BASE}/launch-options/",
            {"source_run_id": str(source_run.test_execution_id)},
        ).json()
        launched = auth_client.post(f"{BASE}/", _launch_body(source_run), format="json")

        assert options["blocked"]["code"] == "fix_run_active"
        assert (launched.status_code, launched.json()["error"]) == (
            409,
            "fix_run_active",
        )
        assert launched.json()["fix_run_id"] == str(active.id)
        assert launched.json()["environment_id"] == str(environment.id)

    @pytest.mark.parametrize(
        ("agent", "code"),
        [
            # Made before agent versions were kept: neither it nor its run has one.
            ("unversioned", "environment_agent_unversioned"),
            ("provider", "fix_agent_not_editable"),
        ],
    )
    def test_a_run_epoch_cannot_start_from_says_why_on_the_form_and_the_launch(
        self, auth_client, environment, source_run, agent, code
    ):
        if agent == "unversioned":
            HostedHarnessJob.no_workspace_objects.filter(
                id__in=[environment.id, source_run.id]
            ).update(agent_version=None)
            HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
                payload={**environment.payload, "source": {"kind": "github"}}
            )
        else:
            HarnessAgentVersionRuntime.no_workspace_objects.filter(
                agent_version_id=source_run.agent_version_id
            ).update(source_kind="provider")

        response = auth_client.get(
            f"{BASE}/launch-options/",
            {"source_run_id": str(source_run.test_execution_id)},
        )
        launched = auth_client.post(f"{BASE}/", _launch_body(source_run), format="json")

        assert response.status_code == 200, response.content
        options = response.json()
        # The variations' check says the same as the launch's.
        assert (options["blocked"]["code"], options["variations_blocked"]["code"]) == (
            code,
            code,
        )
        assert options["ship"] is None
        assert (options["agent"] is None) == (agent == "unversioned")
        assert (launched.status_code, launched.json()["error"]) == (422, code)

    def test_launch_options_hold_back_what_the_launch_holds_back(
        self, browser_client, source_run
    ):
        # The split's answer names what it was given, so any other seed or target set
        # reads differently on the form than on the epoch. The form is a person's
        # session: no other caller reads the held-back cases (test_agent_fix_outside).
        def split(seed, failing, parents=None):
            return [f"{seed}|{','.join(sorted(failing))}"]

        with patch("simulate.selectors.agent_fix.split_held_back", side_effect=split):
            options = browser_client.get(
                f"{BASE}/launch-options/",
                {"source_run_id": str(source_run.test_execution_id)},
            ).json()
            launched = browser_client.post(
                f"{BASE}/",
                _launch_body(
                    source_run,
                    target_scenario_keys=options["suggested"]["target_scenario_keys"],
                ),
                format="json",
            )

        assert launched.status_code == 201, launched.content
        stored = AgentFixRun.no_workspace_objects.get(id=launched.json()["id"])
        assert options["held_back_scenario_keys"] == [
            f"{source_run.environment_id}|{KEYS[0]}"
        ]
        assert (
            stored.request["held_back_scenario_keys"]
            == (options["held_back_scenario_keys"])
        )

    def test_launch_options_leave_held_back_to_the_variations(
        self, auth_client, source_run, settings
    ):
        settings.AGENT_FIX_MIN_FAILING_CASES = 12

        options = auth_client.get(
            f"{BASE}/launch-options/",
            {"source_run_id": str(source_run.test_execution_id)},
        ).json()

        assert options["held_back_scenario_keys"] is None

    def test_launch_options_does_not_mark_eval_failed_or_inconclusive_cases_as_passed(
        self, auth_client, environment
    ):
        run = _run(environment, key="eval-only-failures")
        _receipts(run, {KEYS[0]: {"refunded": True}, KEYS[1]: {"refunded": True}})
        template = EvalTemplate.objects.create(
            name="Pass/Fail Eval",
            config={"output": "Pass/Fail"},
            organization=environment.organization,
            output_type_normalized="pass_fail",
        )
        task_eval = SimulateEvalConfig.objects.create(
            name="Task completion",
            eval_template=template,
            run_test=run.run_test,
        )
        coherence_eval = SimulateEvalConfig.objects.create(
            name="Coherence",
            eval_template=template,
            run_test=run.run_test,
        )
        for execution in _executions(run):
            key = execution.source_scenario.scenario_key
            call = execution.call_execution
            if key == KEYS[0]:
                call.eval_outputs = {
                    str(task_eval.id): {"status": "Completed", "output": "Failed"},
                    str(coherence_eval.id): {"status": "Failed", "output": None},
                }
            else:
                call.eval_outputs = {
                    str(coherence_eval.id): {"status": "Failed", "output": None},
                }
            call.save(update_fields=["eval_outputs"])

        response = auth_client.get(
            f"{BASE}/launch-options/",
            {"source_run_id": str(run.test_execution_id)},
        )

        assert response.status_code == 200, response.content
        body = response.json()
        by_key = {row["key"]: row for row in body["scenarios"]}
        assert (by_key[KEYS[0]]["passed"], by_key[KEYS[0]]["failing_sub_goals"]) == (
            False,
            [],
        )
        assert (by_key[KEYS[1]]["passed"], by_key[KEYS[1]]["failing_sub_goals"]) == (
            None,
            [],
        )
        assert body["suggested"]["target_scenario_keys"] == []
        assert body["suggested"]["protected_scenario_keys"] == []
        assert body["blocked"]["code"] == "fix_source_eval_only_failures"
        assert body["excluded_without_sub_goal_count"] == 1

    def test_launch_options_counts_failed_scenarios_without_failing_sub_goals(
        self, auth_client, user, workspace, storage
    ):
        env = _environment(user, workspace, "excluded-subgoal-gap", storage)
        record_authoring(env, _authoring(names=list(NAMES)), origin="manual", user=user)
        env.refresh_from_db()
        prove_pair(env)
        keys = [_key(name) for name in NAMES]
        run = _run(env, keys=keys, key="gap-run")
        _receipts(
            run,
            {
                keys[0]: {"refunded": False},
                keys[1]: {"refunded": True},
                keys[2]: {"refunded": True},
            },
        )
        template = EvalTemplate.objects.create(
            name="Pass/Fail Eval",
            config={"output": "Pass/Fail"},
            organization=env.organization,
            output_type_normalized="pass_fail",
        )
        task_eval = SimulateEvalConfig.objects.create(
            name="Task completion",
            eval_template=template,
            run_test=run.run_test,
        )
        for execution in _executions(run):
            if execution.source_scenario.scenario_key == keys[1]:
                call = execution.call_execution
                call.eval_outputs = {
                    str(task_eval.id): {"status": "Completed", "output": "Failed"}
                }
                call.save(update_fields=["eval_outputs"])

        response = auth_client.get(
            f"{BASE}/launch-options/",
            {"source_run_id": str(run.test_execution_id)},
        )

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["blocked"] is None
        assert body["suggested"]["target_scenario_keys"] == [keys[0]]
        assert body["suggested"]["protected_scenario_keys"] == [keys[2]]
        assert body["excluded_without_sub_goal_count"] == 1

    @pytest.mark.parametrize("all_skipped", [False, True])
    def test_launch_options_does_not_mark_skipped_required_eval_as_passed(
        self, auth_client, environment, settings, all_skipped
    ):
        settings.HARNESS_EVAL_SUGGESTIONS_ENABLED = True
        run = _run(
            environment,
            key="skipped-required-all" if all_skipped else "skipped-required-one",
        )
        _receipts(run, {KEYS[0]: {"refunded": True}, KEYS[1]: {"refunded": True}})
        template = EvalTemplate.objects.create(
            name="Pass/Fail Eval",
            config={"output": "Pass/Fail"},
            organization=environment.organization,
            output_type_normalized="pass_fail",
        )
        coherence_eval = SimulateEvalConfig.objects.create(
            name="Coherence",
            eval_template=template,
            run_test=run.run_test,
            config={"required": True},
        )
        for execution in _executions(run):
            key = execution.source_scenario.scenario_key
            call = execution.call_execution
            skipped = all_skipped or key == KEYS[1]
            call.eval_outputs = {
                str(coherence_eval.id): (
                    {"status": "skipped", "skipped": True, "output": None}
                    if skipped
                    else {"status": "Completed", "output": "Passed"}
                )
            }
            call.save(update_fields=["eval_outputs"])

        response = auth_client.get(
            f"{BASE}/launch-options/",
            {"source_run_id": str(run.test_execution_id)},
        )

        assert response.status_code == 200, response.content
        body = response.json()
        by_key = {row["key"]: row for row in body["scenarios"]}
        assert by_key[KEYS[1]]["passed"] is None
        assert KEYS[1] not in body["suggested"]["protected_scenario_keys"]
        if all_skipped:
            assert by_key[KEYS[0]]["passed"] is None
            assert body["suggested"]["protected_scenario_keys"] == []
            assert body["blocked"]["code"] == "fix_source_unjudged"
        else:
            assert by_key[KEYS[0]]["passed"] is True
            assert body["suggested"]["protected_scenario_keys"] == [KEYS[0]]

    @staticmethod
    def _set_proof_excused_receipt(
        call,
        raw_receipt,
        excused,
        *,
        eval_outputs=None,
        outcome_status=None,
        record_unverified=True,
    ):
        graded = graded_receipt(raw_receipt, excused) if excused else raw_receipt
        metadata = {
            **(call.call_metadata or {}),
            "hosted_harness_receipt": raw_receipt,
            "harness_outcome_status": (
                outcome_status
                if outcome_status is not None
                else receipt_outcome_status(graded)
            ),
        }
        if record_unverified and excused:
            metadata[UNVERIFIED_KEY] = list(excused)
        else:
            metadata.pop(UNVERIFIED_KEY, None)
        call.status = CallExecution.CallStatus.COMPLETED
        call.call_metadata = metadata
        update_fields = ["status", "call_metadata"]
        if eval_outputs is not None:
            call.eval_outputs = eval_outputs
            update_fields.append("eval_outputs")
        call.save(update_fields=update_fields)
        return graded

    def test_launch_options_allows_passed_scenario_with_proof_excused_checks_as_must_pass(
        self, auth_client, source_run
    ):
        execution = _executions(source_run).get(source_scenario__scenario_key=KEYS[1])
        call = execution.call_execution
        raw_receipt = {
            "scenario_key": KEYS[1],
            "status": "passed",
            "sub_goals": [
                {
                    "name": "check_active_alerts",
                    "held": True,
                    "judged": True,
                    "verdict": "pass",
                    "reason": "Checked active alerts.",
                },
                {
                    "name": "search_service_logs",
                    "held": True,
                    "judged": True,
                    "verdict": "pass",
                    "reason": "Searched logs.",
                },
            ],
            "evaluations": [],
        }
        graded = self._set_proof_excused_receipt(
            call,
            raw_receipt,
            ["search_service_logs"],
        )
        # Populate eval_outputs through the real ingestion converter so Run page parity is exercised end-to-end.
        call.call_metadata = {
            **call.call_metadata,
            "harness_evaluations": _receipt_evaluations(graded),
        }
        _apply_harness_evaluation_outputs(call)
        call.save(update_fields=["call_metadata", "eval_outputs"])
        assert receipt_outcome_status(graded) == "no_score"

        # Run page calls this trial passed; launch-options and launch must agree.
        assert call_outcome(call, {}) == "passed"

        options = auth_client.get(
            f"{BASE}/launch-options/",
            {"source_run_id": str(source_run.test_execution_id)},
        )
        assert options.status_code == 200, options.content
        body = options.json()
        by_key = {row["key"]: row for row in body["scenarios"]}
        assert by_key[KEYS[1]]["passed"] is True
        assert body["suggested"]["protected_scenario_keys"] == [KEYS[1]]

        launch = auth_client.post(
            f"{BASE}/",
            _launch_body(source_run, protected_scenario_keys=[KEYS[1]]),
            format="json",
        )
        assert launch.status_code == 201, launch.content

    def test_launch_options_allows_raw_failed_excused_check_when_verified_checks_pass(
        self, auth_client, source_run
    ):
        execution = _executions(source_run).get(source_scenario__scenario_key=KEYS[1])
        call = execution.call_execution
        raw_receipt = {
            "scenario_key": KEYS[1],
            "status": "failed",
            "sub_goals": [
                {"name": "verified", "held": True, "verdict": "pass"},
                {"name": "broken_excused", "held": False, "verdict": "fail"},
            ],
            "evaluations": [],
        }
        graded = self._set_proof_excused_receipt(call, raw_receipt, ["broken_excused"])
        call.call_metadata = {
            **call.call_metadata,
            "harness_evaluations": _receipt_evaluations(graded),
        }
        _apply_harness_evaluation_outputs(call)
        call.save(update_fields=["call_metadata", "eval_outputs"])
        assert receipt_outcome_status(graded) == "no_score"
        assert call_outcome(call, {}) == "passed"

        options = auth_client.get(
            f"{BASE}/launch-options/",
            {"source_run_id": str(source_run.test_execution_id)},
        )
        assert options.status_code == 200, options.content
        body = options.json()
        by_key = {row["key"]: row for row in body["scenarios"]}
        assert by_key[KEYS[1]]["passed"] is True
        assert body["suggested"]["protected_scenario_keys"] == [KEYS[1]]

    @pytest.mark.parametrize(
        "variant",
        [
            "all_checks_excused",
            "non_excused_evidence_unmeasured",
            "no_score_without_excused",
            "ungraded_status_with_excused",
            "failure_dict_present",
            "eval_passed_none",
            "eval_grading_error_with_passed_true",
            "spoofed_unverified_reason_with_unrelated_metadata_key",
            "worker_only_excused_with_no_score_status",
            "in_unverified_key_but_evidence_unmeasured",
            "in_unverified_key_but_not_applicable",
        ],
    )
    def test_launch_options_rejects_every_unsafe_proof_excused_variant(
        self, auth_client, environment, variant
    ):
        run = _run(environment, key=f"guard-{variant}")
        for execution in _executions(run):
            key = execution.source_scenario.scenario_key
            call = execution.call_execution
            if variant == "all_checks_excused":
                raw = {
                    "scenario_key": key,
                    "status": "passed",
                    "sub_goals": [
                        {"name": "search_service_logs", "held": True, "verdict": "pass"}
                    ],
                }
                self._set_proof_excused_receipt(call, raw, ["search_service_logs"])
            elif variant == "non_excused_evidence_unmeasured":
                raw = {
                    "scenario_key": key,
                    "status": "passed",
                    "sub_goals": [
                        {"name": "refunded", "held": True, "verdict": "pass"},
                        {"name": "excused_chk", "held": True, "verdict": "pass"},
                        {
                            "name": "world_write",
                            "held": None,
                            "verdict": "unmeasured",
                            "reason": "evidence_unmeasured",
                        },
                    ],
                }
                self._set_proof_excused_receipt(call, raw, ["excused_chk"])
            elif variant == "no_score_without_excused":
                raw = {
                    "scenario_key": key,
                    "status": "no_score",
                    "sub_goals": [
                        {"name": "verified", "held": True, "verdict": "pass"},
                    ],
                }
                self._set_proof_excused_receipt(
                    call, raw, [], outcome_status="no_score"
                )
            elif variant == "ungraded_status_with_excused":
                raw = {
                    "scenario_key": key,
                    "status": "ungraded",
                    "sub_goals": [
                        {"name": "verified", "held": True, "verdict": "pass"},
                        {"name": "excused_chk", "held": True, "verdict": "pass"},
                    ],
                }
                self._set_proof_excused_receipt(
                    call, raw, ["excused_chk"], outcome_status="ungraded"
                )
            elif variant == "failure_dict_present":
                raw = {
                    "scenario_key": key,
                    "status": "no_score",
                    "failure": {"domain": "infrastructure", "code": "probe_note"},
                    "sub_goals": [
                        {"name": "verified", "held": True, "verdict": "pass"},
                        {"name": "excused_chk", "held": True, "verdict": "pass"},
                    ],
                }
                self._set_proof_excused_receipt(
                    call, raw, ["excused_chk"], outcome_status="no_score"
                )
            elif variant == "eval_passed_none":
                raw = {
                    "scenario_key": key,
                    "status": "passed",
                    "sub_goals": [
                        {"name": "verified", "held": True, "verdict": "pass"},
                        {"name": "excused_chk", "held": True, "verdict": "pass"},
                    ],
                    "evaluations": [{"name": "tone", "passed": None}],
                }
                self._set_proof_excused_receipt(call, raw, ["excused_chk"])
            elif variant == "eval_grading_error_with_passed_true":
                raw = {
                    "scenario_key": key,
                    "status": "passed",
                    "sub_goals": [
                        {"name": "verified", "held": True, "verdict": "pass"},
                        {"name": "excused_chk", "held": True, "verdict": "pass"},
                    ],
                    "evaluations": [
                        {"name": "tone", "passed": True, "grading_error": "timeout"}
                    ],
                }
                self._set_proof_excused_receipt(call, raw, ["excused_chk"])
            elif variant == "spoofed_unverified_reason_with_unrelated_metadata_key":
                raw = {
                    "scenario_key": key,
                    "status": "no_score",
                    "sub_goals": [
                        {"name": "verified", "held": True, "verdict": "pass"},
                        {
                            "name": "spoofed_chk",
                            "held": None,
                            "verdict": "unmeasured",
                            "reason": UNVERIFIED_REASON,
                        },
                    ],
                }
                self._set_proof_excused_receipt(
                    call, raw, ["other_chk"], outcome_status="no_score"
                )
            elif variant == "worker_only_excused_with_no_score_status":
                raw = {
                    "scenario_key": key,
                    "status": "no_score",
                    "sub_goals": [
                        {"name": "verified", "held": True, "verdict": "pass"},
                        {
                            "name": "worker_chk",
                            "held": None,
                            "verdict": "unmeasured",
                            "reason": UNVERIFIED_REASON,
                            "subject": "worker:refunds",
                        },
                    ],
                }
                self._set_proof_excused_receipt(
                    call, raw, ["worker_chk"], outcome_status="no_score"
                )
            elif variant == "in_unverified_key_but_evidence_unmeasured":
                raw = {
                    "scenario_key": key,
                    "status": "no_score",
                    "sub_goals": [
                        {"name": "verified", "held": True, "verdict": "pass"},
                        {
                            "name": "world_write",
                            "held": None,
                            "verdict": "unmeasured",
                            "reason": "evidence_unmeasured",
                        },
                    ],
                }
                self._set_proof_excused_receipt(
                    call, raw, ["world_write"], outcome_status="no_score"
                )
            elif variant == "in_unverified_key_but_not_applicable":
                raw = {
                    "scenario_key": key,
                    "status": "no_score",
                    "sub_goals": [
                        {"name": "verified", "held": True, "verdict": "pass"},
                        {
                            "name": "na_chk",
                            "held": None,
                            "verdict": "not_applicable",
                            "reason": UNVERIFIED_REASON,
                        },
                    ],
                }
                self._set_proof_excused_receipt(
                    call, raw, ["na_chk"], outcome_status="no_score"
                )

        response = auth_client.get(
            f"{BASE}/launch-options/",
            {"source_run_id": str(run.test_execution_id)},
        )
        assert response.status_code == 200, response.content
        body = response.json()
        assert body["suggested"]["protected_scenario_keys"] == []
        for row in body["scenarios"]:
            assert row["passed"] is None

    def test_launch_options_marks_duplicate_commits_failed_even_with_excused_checks(
        self, auth_client, environment
    ):
        run = _run(environment, key="proof-excused-duplicate-commits")
        for execution in _executions(run):
            key = execution.source_scenario.scenario_key
            raw = {
                "scenario_key": key,
                "status": "no_score",
                "call": {"duplicate_commits": 1},
                "sub_goals": [
                    {"name": "verified", "held": True, "verdict": "pass"},
                    {"name": "excused_chk", "held": True, "verdict": "pass"},
                ],
            }
            self._set_proof_excused_receipt(
                execution.call_execution,
                raw,
                ["excused_chk"],
                outcome_status="no_score",
            )

        response = auth_client.get(
            f"{BASE}/launch-options/",
            {"source_run_id": str(run.test_execution_id)},
        )
        assert response.status_code == 200, response.content
        body = response.json()
        assert body["suggested"]["protected_scenario_keys"] == []
        for row in body["scenarios"]:
            assert row["passed"] is False

    def test_launch_options_marks_flaky_when_excused_passing_trial_mixes_with_failed_trial(
        self, auth_client, environment
    ):
        run = _run(environment, key="proof-excused-flaky")
        execution = _executions(run).get(source_scenario__scenario_key=KEYS[0])
        self._set_proof_excused_receipt(
            execution.call_execution,
            {
                "scenario_key": KEYS[0],
                "status": "passed",
                "sub_goals": [
                    {"name": "verified", "held": True, "verdict": "pass"},
                    {"name": "excused_chk", "held": True, "verdict": "pass"},
                ],
                "evaluations": [],
            },
            ["excused_chk"],
        )
        # Add a second trial of the same scenario that failed on the verified check.
        failed_call = CallExecution.objects.create(
            test_execution=run.test_execution,
            scenario=execution.call_execution.scenario,
            status=CallExecution.CallStatus.COMPLETED,
            call_metadata={
                "hosted_harness_receipt": {
                    "scenario_key": KEYS[0],
                    "status": "failed",
                    "sub_goals": [
                        {"name": "verified", "held": False, "verdict": "fail"},
                        {"name": "excused_chk", "held": True, "verdict": "pass"},
                    ],
                    "evaluations": [],
                },
                "harness_outcome_status": "failed",
                UNVERIFIED_KEY: ["excused_chk"],
            },
        )
        HostedHarnessExecution.objects.create(
            job=run,
            source_scenario=execution.source_scenario,
            execution_key=f"{KEYS[0]}#2",
            trial_index=2,
            call_execution=failed_call,
        )

        response = auth_client.get(
            f"{BASE}/launch-options/",
            {"source_run_id": str(run.test_execution_id)},
        )
        assert response.status_code == 200, response.content
        body = response.json()
        by_key = {row["key"]: row for row in body["scenarios"]}
        assert by_key[KEYS[0]]["passed"] is False
        assert KEYS[0] not in body["suggested"]["protected_scenario_keys"]

    def test_launch_options_matches_run_page_no_score_for_proof_excused_under_required_evals(
        self, auth_client, environment, settings
    ):
        settings.HARNESS_EVAL_SUGGESTIONS_ENABLED = True
        run = _run(environment, key="proof-excused-required-eval")
        template = EvalTemplate.objects.create(
            name="Required Pass/Fail",
            config={"output": "Pass/Fail"},
            organization=environment.organization,
            output_type_normalized="pass_fail",
        )
        req_eval = SimulateEvalConfig.objects.create(
            name="Required check",
            eval_template=template,
            run_test=run.run_test,
            config={"required": True},
        )
        for execution in _executions(run):
            key = execution.source_scenario.scenario_key
            call = execution.call_execution
            raw = {
                "scenario_key": key,
                "status": "passed",
                "sub_goals": [
                    {"name": "verified", "held": True, "verdict": "pass"},
                    {"name": "excused_chk", "held": True, "verdict": "pass"},
                ],
                "evaluations": [],
            }
            self._set_proof_excused_receipt(
                call,
                raw,
                ["excused_chk"],
                eval_outputs={
                    str(req_eval.id): {"status": "Completed", "output": "Passed"}
                },
            )
            assert call_outcome(call, {str(req_eval.id): req_eval}) == "no_score"

        response = auth_client.get(
            f"{BASE}/launch-options/",
            {"source_run_id": str(run.test_execution_id)},
        )
        assert response.status_code == 200, response.content
        body = response.json()
        assert [row["passed"] for row in body["scenarios"]] == [None, None]
        assert body["suggested"]["protected_scenario_keys"] == []

    def test_launch_options_does_not_mark_unmeasured_sub_goals_as_passed(
        self, auth_client, environment
    ):
        run = _run(environment, key="unmeasured-only")
        _receipts(
            run,
            {
                KEYS[0]: {"refunded": True, "apologised": None},
                KEYS[1]: {"refunded": True, "apologised": None},
            },
        )

        response = auth_client.get(
            f"{BASE}/launch-options/",
            {"source_run_id": str(run.test_execution_id)},
        )

        assert response.status_code == 200, response.content
        body = response.json()
        assert [row["passed"] for row in body["scenarios"]] == [None, None]
        assert body["suggested"]["protected_scenario_keys"] == []
        assert body["blocked"]["code"] == "fix_source_unjudged"

    def test_launch_options_blocks_all_errored_run_with_errored_code(
        self, auth_client, environment
    ):
        run = _run(environment, key="all-errored")
        for execution in _executions(run):
            key = execution.source_scenario.scenario_key
            call = execution.call_execution
            call.status = "failed"
            call.call_metadata = {
                **(call.call_metadata or {}),
                "harness_outcome_status": "errored",
                "hosted_harness_receipt": {
                    "scenario_key": key,
                    "status": "errored",
                    "failure": {"domain": "infrastructure", "code": "call_failed"},
                    "sub_goals": [{"name": "refunded", "held": None}],
                },
            }
            call.save(update_fields=["status", "call_metadata"])

        response = auth_client.get(
            f"{BASE}/launch-options/",
            {"source_run_id": str(run.test_execution_id)},
        )

        assert response.status_code == 200, response.content
        body = response.json()
        assert [row["passed"] for row in body["scenarios"]] == [None, None]
        assert body["suggested"]["target_scenario_keys"] == []
        assert body["suggested"]["protected_scenario_keys"] == []
        assert body["blocked"]["code"] == "fix_source_errored"

    def test_launch_options_keeps_all_passing_run_unblocked(
        self, auth_client, environment
    ):
        run = _run(environment, key="all-passing")
        _receipts(run, {KEYS[0]: {"refunded": True}, KEYS[1]: {"refunded": True}})

        response = auth_client.get(
            f"{BASE}/launch-options/",
            {"source_run_id": str(run.test_execution_id)},
        )

        assert response.status_code == 200, response.content
        body = response.json()
        assert [row["passed"] for row in body["scenarios"]] == [True, True]
        assert body["suggested"]["protected_scenario_keys"] == list(KEYS)
        assert body["blocked"] is None

    def test_launch_options_blocks_building_environment_as_environment_not_built(
        self, auth_client, environment, source_run
    ):
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            environment_version=None,
            state=HostedHarnessJob.State.RUNNING,
        )

        response = auth_client.get(
            f"{BASE}/launch-options/",
            {"source_run_id": str(source_run.test_execution_id)},
        )

        assert response.status_code == 200, response.content
        assert response.json()["blocked"]["code"] == "environment_not_built"

    def test_launch_options_prefers_eval_only_failures_on_mixed_eval_failed_and_errored_run(
        self, auth_client, environment
    ):
        run = _run(environment, key="mixed-eval-and-errored")
        _receipts(run, {KEYS[0]: {"refunded": True}, KEYS[1]: {"refunded": True}})
        template = EvalTemplate.objects.create(
            name="Mixed Pass/Fail Eval",
            config={"output": "Pass/Fail"},
            organization=environment.organization,
            output_type_normalized="pass_fail",
        )
        task_eval = SimulateEvalConfig.objects.create(
            name="Task completion",
            eval_template=template,
            run_test=run.run_test,
        )
        for execution in _executions(run):
            key = execution.source_scenario.scenario_key
            call = execution.call_execution
            if key == KEYS[0]:
                call.eval_outputs = {
                    str(task_eval.id): {"status": "Completed", "output": "Failed"}
                }
                call.save(update_fields=["eval_outputs"])
            else:
                call.status = "failed"
                call.call_metadata = {
                    **(call.call_metadata or {}),
                    "harness_outcome_status": "errored",
                    "hosted_harness_receipt": {
                        "scenario_key": key,
                        "status": "errored",
                        "sub_goals": [{"name": "refunded", "held": True}],
                    },
                }
                call.save(update_fields=["status", "call_metadata"])

        response = auth_client.get(
            f"{BASE}/launch-options/",
            {"source_run_id": str(run.test_execution_id)},
        )

        assert response.status_code == 200, response.content
        body = response.json()
        by_key = {row["key"]: row for row in body["scenarios"]}
        assert by_key[KEYS[0]]["passed"] is False
        assert by_key[KEYS[1]]["passed"] is None
        assert body["suggested"]["protected_scenario_keys"] == []
        assert body["blocked"]["code"] == "fix_source_eval_only_failures"
        assert "errored" in body["blocked"]["message"]

    @pytest.mark.parametrize("failure", [None, "missing"])
    def test_judged_sub_goals_treats_errored_receipt_without_failure_dict_as_unjudged(
        self, failure
    ):
        receipt = {
            "status": "errored",
            "sub_goals": [{"name": "refunded", "held": True}],
        }
        if failure is None:
            receipt["failure"] = None

        assert judged_sub_goals(receipt) == {}

    def test_launch_options_blocks_failed_build_environment_as_environment_build_failed(
        self, auth_client, environment, source_run
    ):
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            environment_version=None,
            state=HostedHarnessJob.State.FAILED,
        )

        response = auth_client.get(
            f"{BASE}/launch-options/",
            {"source_run_id": str(source_run.test_execution_id)},
        )

        assert response.status_code == 200, response.content
        assert response.json()["blocked"]["code"] == "environment_build_failed"

    @pytest.mark.parametrize(
        ("source_kind", "installation", "connected", "commit", "ship"),
        [
            ("archive", None, False, None, ("make_default", None)),
            (
                "github",
                None,
                False,
                "a" * 40,
                ("pull_request", "fix_github_not_connected"),
            ),
            (
                "github",
                "42",
                False,
                "a" * 40,
                ("pull_request", "github_installation_not_connected"),
            ),
            (
                "github",
                "42",
                True,
                None,
                ("pull_request", "fix_github_commit_unknown"),
            ),
            ("github", "42", True, "a" * 40, ("pull_request", None)),
            # An agent Epoch can't change ships nothing: no row says how.
            ("provider", None, False, None, None),
        ],
    )
    def test_launch_options_say_how_the_winner_ships(
        self,
        auth_client,
        source_run,
        source_kind,
        installation,
        connected,
        commit,
        ship,
    ):
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=source_run.agent_version_id
        )
        if installation and connected:
            _connect_github(
                source_run.organization_id, source_run.workspace_id, installation
            )
        access = {"installation_id": installation} if installation else {}
        HarnessAgentVersionRuntime.no_workspace_objects.filter(id=runtime.id).update(
            source_kind=source_kind,
            source={"repository": "acme/agent", "ref": "refs/heads/main"},
            agent_payload={**(runtime.agent_payload or {}), "source_access": access},
        )
        source = {"kind": source_kind, "commit_sha": commit} if commit else {}
        HostedHarnessJob.no_workspace_objects.filter(id=source_run.id).update(
            payload={**source_run.payload, "source": source}
        )

        options = auth_client.get(
            f"{BASE}/launch-options/",
            {"source_run_id": str(source_run.test_execution_id)},
        ).json()

        said = options["ship"]
        blocked = said and said["blocked"]
        assert (said and (said["path"], blocked and blocked["code"])) == ship
        # Before launch there is no patch yet: the words don't offer it as the way out.
        assert not blocked or "download the patch instead" not in blocked["message"]

    def test_launch_refuses_a_part_the_agent_does_not_offer(
        self, auth_client, source_run, monkeypatch
    ):
        monkeypatch.setattr(
            VersionedSourceAgent, "surfaces", frozenset({Surface.PROMPT})
        )

        response = auth_client.post(
            f"{BASE}/",
            _launch_body(source_run, surfaces=["prompt", "code"]),
            format="json",
        )

        assert (response.status_code, response.json()["error"]) == (
            422,
            "fix_surface_not_allowed",
        )

    def test_the_read_names_the_fix_its_run_and_its_agent(
        self, auth_client, environment, source_run
    ):
        first = _fix_run(source_run, state=AgentFixRun.State.READY)
        second = _fix_run(source_run, step="search")

        older = auth_client.get(f"{BASE}/{first.id}/").json()
        newer = auth_client.get(f"{BASE}/{second.id}/").json()

        assert (older["number"], newer["number"]) == (1, 2)
        assert (older["step"], newer["step"]) == ("done", "search")
        assert newer["source_run_number"] == 1
        assert newer["agent"]["kind"] == "github"
        assert newer["agent"]["version_id"] == str(source_run.agent_version_id)
        assert newer["environment"]["default_agent_version_id"] == str(
            environment.agent_version_id
        )
        assert newer["environment"]["name"]

    def test_lists_an_environments_fixes_newest_first(
        self, auth_client, environment, source_run
    ):
        older = _fix_run(source_run, state=AgentFixRun.State.READY)
        newer = _fix_run(source_run)

        listed = auth_client.get(f"{BASE}/", {"environment_id": str(environment.id)})
        by_run = auth_client.get(f"{BASE}/", {"environment_id": str(source_run.id)})

        assert listed.status_code == 200, listed.content
        assert [one["id"] for one in listed.json()["results"]] == [
            str(newer.id),
            str(older.id),
        ]
        assert by_run.status_code == 404

    def test_without_an_environment_lists_every_environment_of_the_workspace_only(
        self, auth_client, user, workspace, storage, environment, source_run
    ):
        from simulate.tests.test_harness_affected_scenarios import _proved_on

        def built(key, name):
            job = _environment(user, workspace, key, storage)
            _proved_on(job, job.environment_version)
            HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(name=name)
            job.refresh_from_db()
            return job

        second = built("fix-env-2", "Billing line")
        elsewhere = built("fix-env-3", "Other workspace line")
        first_fix = _fix_run(source_run, state=AgentFixRun.State.READY)
        older_second = _fix_run(
            _run(second, key="second"), state=AgentFixRun.State.STOPPED
        )
        newest = _fix_run(_run(second, key="second-2"), state=AgentFixRun.State.READY)
        _fix_run(_run(elsewhere, key="elsewhere"), state=AgentFixRun.State.READY)
        HostedHarnessJob.no_workspace_objects.filter(id=elsewhere.id).update(
            workspace=Workspace.objects.create(
                name="Other", organization=user.organization, created_by=user
            )
        )

        def listed(**query):
            response = auth_client.get(f"{BASE}/", query)
            assert response.status_code == 200, response.content
            body = response.json()
            return (
                body["count"],
                [one["id"] for one in body["results"]],
                body["environment_counts"],
            )

        assert listed() == (
            3,
            [str(newest.id), str(older_second.id), str(first_fix.id)],
            {str(second.id): 2, str(environment.id): 1},
        )
        # A group's count is the environment's, not the page's.
        assert listed(limit=1) == (3, [str(newest.id)], {str(second.id): 2})
        assert listed(state="ready") == (
            2,
            [str(newest.id), str(first_fix.id)],
            {str(second.id): 1, str(environment.id): 1},
        )
        assert listed(search="billing") == (
            2,
            [str(newest.id), str(older_second.id)],
            {str(second.id): 2},
        )
        assert listed(search="Other workspace")[0] == 0
        # An agent's name finds its epochs though no environment is named like it.
        agent = first_fix.base_agent_version.agent_definition
        agent.agent_name = "Zephyr concierge"
        agent.save(update_fields=["agent_name"])
        by_agent = AgentFixRun.no_workspace_objects.filter(
            base_agent_version__agent_definition=agent
        )
        assert by_agent.exists()
        found = listed(search="zephyr")
        assert found[0] == by_agent.count()
        assert set(found[1]) == {str(one.id) for one in by_agent}

        # Moving an environment to a new agent must not relabel its past epochs.
        from simulate.tests.test_agent_overview_api import _agent, _run_test

        replacement = _agent(user.organization, workspace, "Replacement agent")
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            run_test=_run_test(replacement)
        )
        assert listed(search="replacement agent")[0] == 0

    def test_the_list_offers_every_environment_with_epochs_and_only_listed_ones(
        self, auth_client, user, workspace, storage, environment, source_run
    ):
        from simulate.tests.test_harness_affected_scenarios import _proved_on

        def built(key, name):
            job = _environment(user, workspace, key, storage)
            _proved_on(job, job.environment_version)
            HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(name=name)
            job.refresh_from_db()
            return job

        second = built("fix-env-2", "Billing line")
        hidden = built("fix-env-3", "Adapting line")
        # An environment without an epoch is no one's filter.
        built("fix-env-4", "Quiet line")
        _fix_run(source_run, state=AgentFixRun.State.READY)
        _fix_run(_run(second, key="second"), state=AgentFixRun.State.READY)
        _fix_run(_run(hidden, key="hidden"), state=AgentFixRun.State.READY)
        # An automatic adaptation whose run has started is no listed environment: its page 404s.
        HostedHarnessJob.no_workspace_objects.filter(id=hidden.id).update(
            payload={
                **hidden.payload,
                "metadata": {
                    "adaptation": {"mode": "run"},
                    "adaptation_result": {"run": {"id": "started"}},
                },
            }
        )

        def offered(**query):
            response = auth_client.get(f"{BASE}/", query)
            assert response.status_code == 200, response.content
            return response.json()

        everything = offered()
        menu = [
            (one["id"], one["name"], one["agent_type"])
            for one in everything["environments"]
        ]
        # Newest environment first, whatever the page, filter or environment asked for.
        assert menu == [
            (str(second.id), "Billing line", "chat"),
            (str(environment.id), environment_name(environment), "chat"),
        ]
        assert offered(limit=1)["environments"] == everything["environments"]
        assert offered(state="stopped")["environments"] == everything["environments"]
        assert (
            offered(environment_id=str(second.id))["environments"]
            == everything["environments"]
        )
        # What the Environments list shows is what the menu offers, and the epochs listed
        # are those of it: no row of an environment whose page does not open.
        shown = {
            row["id"]
            for row in auth_client.get(
                "/simulate/api/harness-environments/", {"limit": 100}
            ).json()["results"]
        }
        assert {one["id"] for one in everything["environments"]} <= shown
        assert str(hidden.id) not in shown
        assert everything["count"] == 2
        assert {one["environment_id"] for one in everything["results"]} == {
            str(second.id),
            str(environment.id),
        }
        assert (
            auth_client.get(f"{BASE}/", {"environment_id": str(hidden.id)}).status_code
            == 404
        )

    def test_lists_an_agents_epochs_across_environments_only(
        self, auth_client, user, workspace, storage, environment, source_run
    ):
        from simulate.tests.test_harness_affected_scenarios import _proved_on

        def built(key, name, *, definition=None):
            job = _environment(user, workspace, key, storage, definition=definition)
            _proved_on(job, job.environment_version)
            HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(name=name)
            job.refresh_from_db()
            return job

        agent_a = source_run.agent_version.agent_definition
        second_for_a = built("fix-agent-a-2", "Returns line", definition=agent_a)
        other_env = built("fix-agent-b-1", "Billing line")
        agent_b = other_env.agent_version.agent_definition
        assert agent_b.id != agent_a.id

        a_first = _fix_run(source_run, state=AgentFixRun.State.READY)
        b_only = _fix_run(_run(other_env, key="b-run-1"), state=AgentFixRun.State.READY)
        a_second_stopped = _fix_run(
            _run(second_for_a, key="a-run-2"), state=AgentFixRun.State.STOPPED
        )
        a_second_ready = _fix_run(
            _run(second_for_a, key="a-run-3"), state=AgentFixRun.State.READY
        )

        def listed(**query):
            response = auth_client.get(f"{BASE}/", query)
            assert response.status_code == 200, response.content
            return response.json()

        for_a = listed(agent_definition_id=str(agent_a.id))
        assert for_a["count"] == 3
        assert [one["id"] for one in for_a["results"]] == [
            str(a_second_ready.id),
            str(a_second_stopped.id),
            str(a_first.id),
        ]
        assert for_a["environment_counts"] == {
            str(second_for_a.id): 2,
            str(environment.id): 1,
        }
        assert [one["id"] for one in for_a["environments"]] == [
            str(second_for_a.id),
            str(environment.id),
        ]

        # Narrowing by state, environment_id or search keeps the environment menu scoped to agent_a.
        for_a_ready = listed(agent_definition_id=str(agent_a.id), state="ready")
        assert for_a_ready["count"] == 2
        assert [one["id"] for one in for_a_ready["results"]] == [
            str(a_second_ready.id),
            str(a_first.id),
        ]
        assert for_a_ready["environment_counts"] == {
            str(second_for_a.id): 1,
            str(environment.id): 1,
        }
        assert [one["id"] for one in for_a_ready["environments"]] == [
            str(second_for_a.id),
            str(environment.id),
        ]

        for_a_env = listed(
            agent_definition_id=str(agent_a.id),
            environment_id=str(second_for_a.id),
        )
        assert for_a_env["count"] == 2
        assert [one["id"] for one in for_a_env["results"]] == [
            str(a_second_ready.id),
            str(a_second_stopped.id),
        ]
        assert [one["id"] for one in for_a_env["environments"]] == [
            str(second_for_a.id),
            str(environment.id),
        ]

        for_a_search = listed(agent_definition_id=str(agent_a.id), search="returns")
        assert for_a_search["count"] == 2
        assert [one["id"] for one in for_a_search["results"]] == [
            str(a_second_ready.id),
            str(a_second_stopped.id),
        ]

        # Another agent's epochs stay isolated; combining with agent_a's environment returns empty.
        for_b = listed(agent_definition_id=str(agent_b.id))
        assert for_b["count"] == 1
        assert [one["id"] for one in for_b["results"]] == [str(b_only.id)]
        assert [one["id"] for one in for_b["environments"]] == [str(other_env.id)]

        mismatched = listed(
            agent_definition_id=str(agent_b.id),
            environment_id=str(environment.id),
        )
        assert mismatched["count"] == 0
        assert mismatched["results"] == []
        assert mismatched["environment_counts"] == {}

    def test_agent_definition_id_filter_isolates_workspaces_and_handles_empty_and_invalid(
        self, auth_client, user, workspace, storage, environment, source_run, entitled
    ):
        from simulate.tests.test_harness_affected_scenarios import _proved_on

        _fix_run(source_run, state=AgentFixRun.State.READY)
        other_ws = Workspace.objects.create(
            name="Other workspace", organization=user.organization, created_by=user
        )
        elsewhere = _environment(user, workspace, "fix-other-ws", storage)
        _proved_on(elsewhere, elsewhere.environment_version)
        other_agent = elsewhere.agent_version.agent_definition
        other_fix = _fix_run(
            _run(elsewhere, key="other-ws-run"), state=AgentFixRun.State.READY
        )
        AgentDefinition.no_workspace_objects.filter(id=other_agent.id).update(
            workspace=other_ws
        )
        AgentVersion.no_workspace_objects.filter(
            agent_definition_id=other_agent.id
        ).update(workspace=other_ws)
        HostedHarnessJob.no_workspace_objects.filter(id=elsewhere.id).update(
            workspace=other_ws
        )
        AgentFixRun.no_workspace_objects.filter(id=other_fix.id).update(
            workspace=other_ws
        )

        # Cross-workspace agent leaks no epochs or environments.
        cross = auth_client.get(
            f"{BASE}/", {"agent_definition_id": str(other_agent.id)}
        )
        assert cross.status_code == 200, cross.content
        assert cross.json()["count"] == 0
        assert cross.json()["results"] == []
        assert cross.json()["environment_counts"] == {}
        assert cross.json()["environments"] == []

        # Unknown agent UUID returns an empty page cleanly.
        empty = auth_client.get(f"{BASE}/", {"agent_definition_id": str(uuid4())})
        assert empty.status_code == 200, empty.content
        assert empty.json()["count"] == 0
        assert empty.json()["results"] == []
        assert empty.json()["environment_counts"] == {}
        assert empty.json()["environments"] == []

        # Non-UUID agent_definition_id is rejected by query validation.
        bad = auth_client.get(f"{BASE}/", {"agent_definition_id": "not-a-uuid"})
        assert bad.status_code == 400

        # EE gate still enforces FIX_MY_AGENT when filtering by agent_definition_id.
        entitled.side_effect = FeatureUnavailable(EEFeature.FIX_MY_AGENT)
        denied = auth_client.get(
            f"{BASE}/",
            {"agent_definition_id": str(source_run.agent_version.agent_definition_id)},
        )
        assert denied.status_code == 402

    def test_listing_more_environments_costs_no_more_queries(
        self, auth_client, user, workspace, storage, source_run
    ):
        from simulate.tests.test_harness_affected_scenarios import _proved_on

        agent_a = source_run.agent_version.agent_definition

        def queries(**query):
            with CaptureQueriesContext(connection) as captured:
                response = auth_client.get(f"{BASE}/", query)
            assert response.status_code == 200, response.content
            return len(captured.captured_queries)

        _fix_run(source_run, state=AgentFixRun.State.READY)
        one = queries()
        one_for_agent = queries(agent_definition_id=str(agent_a.id))
        for index in range(2):
            job = _environment(
                user, workspace, f"more-env-{index}", storage, definition=agent_a
            )
            _proved_on(job, job.environment_version)
            _fix_run(_run(job, key=f"more-{index}"), state=AgentFixRun.State.READY)

        assert queries() == one
        assert queries(agent_definition_id=str(agent_a.id)) == one_for_agent

    @pytest.mark.parametrize(
        ("design", "expected"), [({}, None), ({"modality": "chat"}, "chat")]
    )
    def test_epoch_menu_uses_design_modality_before_connector(
        self, workspace, environment, source_run, design, expected
    ):
        _fix_run(source_run, state=AgentFixRun.State.READY)
        payload = environment.payload
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            payload={
                **payload,
                "metadata": {**payload.get("metadata", {}), "design": design},
                "agent": {**payload["agent"], "connector": "retell"},
            }
        )

        [row] = epoch_environments(
            listed_environment_jobs().filter(workspace=workspace)
        )

        assert row["id"] == str(environment.id)
        assert row["agent_type"] == expected

    @pytest.mark.parametrize(
        ("first", "second", "expected"),
        [
            ("voice", "chat", "voice"),
            ("chat", "voice", "chat"),
            ("\tVoice\n", "voice", "voice"),
        ],
    )
    def test_the_environment_menu_reads_no_payload_or_build_snapshots(
        self, workspace, environment, source_run, first, second, expected
    ):
        _fix_run(source_run, state=AgentFixRun.State.READY)
        # Under auto, without a version or normalized contract, snapshot order wins.
        HostedHarnessStageOutput.no_workspace_objects.filter(
            job=environment, kind="contract"
        ).update(deleted=True)
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            environment_version=None,
            payload={
                **environment.payload,
                "agent": {**environment.payload["agent"], "connector": "auto"},
            },
            stage_outputs=[
                {"kind": "environment", "data": {"notes": "x" * 200_000}},
                {"kind": "contract", "data": {"modality": first}},
                {"kind": "contract", "data": {"modality": second}},
            ],
        )
        projections = []

        def record_columns(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            projections.append({col[0] for col in context["cursor"].description})
            return result

        with connection.execute_wrapper(record_columns):
            menu = epoch_environments(
                listed_environment_jobs().filter(workspace=workspace)
            )

        assert menu == [
            {
                "id": str(environment.id),
                "name": environment_name(environment),
                "agent_type": expected,
            }
        ]
        # The query uses snapshots as SQL inputs, not as result columns.
        [columns] = projections
        assert columns.isdisjoint({"payload", "stage_outputs", "documents", "data"})

    def test_fixes_list_in_pages_with_their_total(
        self, auth_client, environment, source_run
    ):
        fixes = [_fix_run(source_run, state=AgentFixRun.State.READY) for _ in range(3)]
        newest_first = [str(one.id) for one in reversed(fixes)]

        def page(**query):
            response = auth_client.get(
                f"{BASE}/", {"environment_id": str(environment.id), **query}
            )
            assert response.status_code == 200, response.content
            body = response.json()
            return body["count"], [one["id"] for one in body["results"]]

        assert page() == (3, newest_first)
        assert page(limit=2) == (3, newest_first[:2])
        assert page(limit=2, page=2) == (3, newest_first[2:])

    def test_fixes_list_by_state_with_their_total(
        self, auth_client, environment, source_run
    ):
        ready = _fix_run(source_run, state=AgentFixRun.State.READY)
        stopped = _fix_run(source_run, state=AgentFixRun.State.STOPPED)
        # An environment holds one live fix at a time.
        stopping = _fix_run(source_run, state=AgentFixRun.State.STOPPING)
        failed = _fix_run(source_run, state=AgentFixRun.State.FAILED)

        def listed(**query):
            response = auth_client.get(
                f"{BASE}/", {"environment_id": str(environment.id), **query}
            )
            assert response.status_code == 200, response.content
            body = response.json()
            return body["count"], [one["id"] for one in body["results"]]

        # Running, as the list's filter sends it: every live state.
        assert listed(state="queued,running,stopping") == (1, [str(stopping.id)])
        assert listed(state="ready") == (1, [str(ready.id)])
        assert listed(state=" failed , stopped ") == (
            2,
            [str(failed.id), str(stopped.id)],
        )
        # No state lists every fix, as before.
        assert listed()[0] == 4
        assert listed(state="ready", limit=1, page=1) == (1, [str(ready.id)])

    def test_an_unknown_state_is_refused(self, auth_client, environment, source_run):
        _fix_run(source_run, state=AgentFixRun.State.READY)

        response = auth_client.get(
            f"{BASE}/",
            {"environment_id": str(environment.id), "state": "ready,shipped"},
        )

        assert response.status_code == 400, response.content
        assert "shipped" in response.content.decode()

    @pytest.mark.parametrize("state", [",,", "ready,", " , "])
    def test_an_empty_state_is_refused_with_the_states_to_use(
        self, auth_client, environment, source_run, state
    ):
        # Read as no state, ",," once listed every fix.
        _fix_run(source_run, state=AgentFixRun.State.READY)

        response = auth_client.get(
            f"{BASE}/", {"environment_id": str(environment.id), "state": state}
        )

        assert response.status_code == 400, response.content
        body = response.content.decode()
        assert all(one in body for one in AgentFixRun.State.values), body

    def test_the_state_param_names_every_state(self):
        help_text = AgentFixListQuerySerializer().fields["state"].help_text
        assert all(one in help_text for one in AgentFixRun.State.values)

    @pytest.mark.parametrize("deleted", ["execution", "job"])
    def test_a_fix_from_a_deleted_run_names_no_run(
        self, auth_client, environment, source_run, deleted
    ):
        fix = _fix_run(source_run, state=AgentFixRun.State.STOPPED)
        if deleted == "execution":
            # What deleting the run from its page does (run_test views).
            source_run.test_execution.delete()
        else:
            HostedHarnessJob.no_workspace_objects.filter(id=source_run.id).update(
                deleted=True
            )

        detail = auth_client.get(f"{BASE}/{fix.id}/").json()
        listed = auth_client.get(
            f"{BASE}/", {"environment_id": str(environment.id)}
        ).json()["results"][0]

        for body in (detail, listed):
            assert (body["source_run_id"], body["source_run_number"]) == (None, None)

    def test_a_fix_shows_its_limit_and_spend_in_credits(
        self, auth_client, environment, source_run, settings
    ):
        settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION = "0.5"
        fix_run = _fix_run(source_run, spent_usd=Decimal("0.25"))
        check = _check(fix_run, trials=2)

        def shown():
            listed = auth_client.get(
                f"{BASE}/", {"environment_id": str(environment.id)}
            ).json()
            read = auth_client.get(f"{BASE}/{fix_run.id}/").json()
            # What only one fix's read carries: its evals, and the words it reads.
            read.pop("eval_warnings")
            read.pop("eval_grading")
            read.pop("flaky_protected_text")
            read.pop("scenario_names")
            read.pop("recheck_preview")
            for candidate in read["candidates"]:
                candidate.pop("wording")
            assert listed["results"] == [read]
            return read["spent_credits"], read["committed_credits"]

        # The engine's $0.25, and two unsealed check conversations held at $0.50 each.
        assert shown() == (0.25, 1.25)
        # Sealed and settled, the check run counts at what it and its evals billed, and
        # its hold goes.
        HostedHarnessJob.no_workspace_objects.filter(id=check.id).update(
            fix_cost_usd=Decimal("0.094"), fix_eval_cost_usd=Decimal("0.01")
        )
        Execution.objects.filter(id=check.test_execution_id).update(
            status=Execution.ExecutionStatus.COMPLETED
        )
        assert shown() == (0.35, 0.35)
        read = auth_client.get(f"{BASE}/{fix_run.id}/").json()
        assert read["request"]["budget_credits"] == 5.0

    def test_listing_more_fixes_and_candidates_costs_no_more_queries(
        self, auth_client, environment, source_run
    ):
        def add(candidates):
            fix_run = _fix_run(source_run, state=AgentFixRun.State.READY)
            for attempt in range(1, candidates + 1):
                AgentFixCandidate.no_workspace_objects.create(
                    fix_run=fix_run,
                    attempt=attempt,
                    agent_version_id=fix_run.base_agent_version_id,
                    patch_object_key="k",
                )

        def queries():
            with CaptureQueriesContext(connection) as captured:
                response = auth_client.get(
                    f"{BASE}/", {"environment_id": str(environment.id)}
                )
            assert response.status_code == 200, response.content
            return len(captured.captured_queries)

        add(1)
        one = queries()
        for _ in range(3):
            add(3)

        assert queries() == one

    @pytest.mark.parametrize("moved_to", ["organization", "workspace"])
    def test_another_tenants_fix_is_not_found(
        self, auth_client, user, environment, source_run, temporal, moved_to
    ):
        fix_run = _fix_run(source_run)
        if moved_to == "organization":
            elsewhere = {"organization": Organization.objects.create(name="Other org")}
        else:
            elsewhere = {
                "workspace": Workspace.objects.create(
                    name="Other", organization=user.organization, created_by=user
                )
            }
        HostedHarnessJob.no_workspace_objects.filter(
            id__in=[environment.id, source_run.id]
        ).update(**elsewhere)

        responses = [
            auth_client.get(f"{BASE}/{fix_run.id}/"),
            auth_client.get(f"{BASE}/", {"environment_id": str(environment.id)}),
            auth_client.post(f"{BASE}/{fix_run.id}/stop/", {}, format="json"),
            auth_client.post(f"{BASE}/", _launch_body(source_run), format="json"),
        ]

        assert [one.status_code for one in responses] == [404] * 4
        fix_run.refresh_from_db()
        assert fix_run.state == AgentFixRun.State.RUNNING
        temporal.cancel.assert_not_called()

    def test_stop(
        self, auth_client, source_run, temporal, django_capture_on_commit_callbacks
    ):
        fix_run = _fix_run(source_run)

        with django_capture_on_commit_callbacks(execute=True):
            response = auth_client.post(f"{BASE}/{fix_run.id}/stop/", {}, format="json")

        assert (response.status_code, response.json()["state"]) == (200, "stopping")
        temporal.cancel.assert_called_once_with(str(fix_run.id))

    def test_retry(
        self, auth_client, source_run, temporal, django_capture_on_commit_callbacks
    ):
        failed = _fix_run(
            source_run,
            state=AgentFixRun.State.FAILED,
            failure={"code": "fix_engine_failed", "message": "m"},
        )
        assert auth_client.get(f"{BASE}/{failed.id}/").json()["retryable"] is True

        with django_capture_on_commit_callbacks(execute=True):
            response = auth_client.post(f"{BASE}/{failed.id}/retry/", {}, format="json")

        assert response.status_code == 201, response.content
        retried = response.json()
        assert (retried["state"], retried["retried_from_id"], retried["retryable"]) == (
            "queued",
            str(failed.id),
            False,
        )
        temporal.start.assert_called_once_with(retried["id"])
        assert auth_client.get(f"{BASE}/{failed.id}/").json()["retryable"] is False

    def test_a_failed_retry_offers_and_takes_no_second_retry(
        self, auth_client, source_run, temporal, django_capture_on_commit_callbacks
    ):
        failed = _fix_run(
            source_run,
            state=AgentFixRun.State.FAILED,
            failure={"code": "fix_engine_failed", "message": "m"},
        )
        with django_capture_on_commit_callbacks(execute=True):
            retried = auth_client.post(
                f"{BASE}/{failed.id}/retry/", {}, format="json"
            ).json()
        AgentFixRun.no_workspace_objects.filter(id=retried["id"]).update(
            state=AgentFixRun.State.FAILED,
            started_at=timezone.now(),
            failure={"code": "fix_engine_failed", "message": "m"},
        )

        read = auth_client.get(f"{BASE}/{retried['id']}/").json()
        again = auth_client.post(f"{BASE}/{retried['id']}/retry/", {}, format="json")

        assert read["retryable"] is False
        assert (again.status_code, again.json()["error"]) == (409, "fix_not_retryable")
        assert (
            AgentFixRun.no_workspace_objects.filter(
                environment=failed.environment
            ).count()
            == 2
        )

    def test_a_retry_that_never_started_offers_the_retry_again(
        self, auth_client, source_run, temporal, django_capture_on_commit_callbacks
    ):
        failed = _fix_run(
            source_run,
            state=AgentFixRun.State.FAILED,
            failure={"code": "fix_engine_failed", "message": "m"},
        )
        with django_capture_on_commit_callbacks(execute=True):
            first = auth_client.post(
                f"{BASE}/{failed.id}/retry/", {}, format="json"
            ).json()
        # Its workflow could not be scheduled, so it ended before it started.
        AgentFixRun.no_workspace_objects.filter(id=first["id"]).update(
            state=AgentFixRun.State.FAILED,
            failure={"code": "fix_dispatch_failed", "message": "m"},
        )

        offered = [
            auth_client.get(f"{BASE}/{fix_id}/").json()["retryable"]
            for fix_id in (failed.id, first["id"])
        ]
        with django_capture_on_commit_callbacks(execute=True):
            again = auth_client.post(f"{BASE}/{first['id']}/retry/", {}, format="json")

        assert offered == [True, True]
        assert again.status_code == 201, again.content
        assert again.json()["retried_from_id"] == str(failed.id)

    def test_a_candidates_patch_downloads(self, auth_client, source_run, storage):
        fix_run = _fix_run(source_run)
        candidate = _candidate(fix_run, attempt=3)

        response = auth_client.get(
            f"{BASE}/{fix_run.id}/candidates/{candidate.id}/patch/"
        )

        assert response.status_code == 200
        assert response.content == PATCH
        assert response["Content-Disposition"] == (
            f'attachment; filename="fix-{fix_run.id}-attempt-3.patch"'
        )

    def test_a_fix_shows_its_check_runs_and_each_candidates(
        self, auth_client, source_run
    ):
        fix_run = _fix_run(source_run)
        candidate = _candidate(fix_run)
        baseline = _check(fix_run, label="baseline")
        screen = _check(
            fix_run, label="c1-target", version_id=candidate.agent_version_id
        )

        body = auth_client.get(f"{BASE}/{fix_run.id}/").json()

        # The results page takes the environment's run, not the job.
        assert baseline.run_test_id
        assert body["check_runs"] == [
            {
                "run_id": str(baseline.run_test_id),
                "test_execution_id": str(baseline.test_execution_id),
                "label": "baseline",
                "state": baseline.state,
                "cost_credits": None,
            }
        ]
        [shown] = body["candidates"]
        assert [(run["run_id"], run["label"]) for run in shown["check_runs"]] == [
            (str(screen.run_test_id), "c1-target")
        ]

    def test_a_retry_shows_the_check_runs_it_reused(self, auth_client, source_run):
        failed = _fix_run(source_run)
        baseline = _check(failed, label="baseline")
        _check(failed, label="c1-target")  # Cut short, so a retry runs it again.
        _complete_check(baseline)
        AgentFixRun.no_workspace_objects.filter(id=failed.id).update(
            state=AgentFixRun.State.FAILED
        )
        retried = _fix_run(source_run, retried_from=failed)

        body = auth_client.get(f"{BASE}/{retried.id}/").json()

        assert [(run["run_id"], run["label"]) for run in body["check_runs"]] == [
            (str(baseline.run_test_id), "baseline")
        ]

    def test_a_retry_hides_errored_check_runs_it_will_not_reuse(
        self, auth_client, source_run
    ):
        failed = _fix_run(source_run)
        baseline = _check(failed, label="baseline")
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
        AgentFixRun.no_workspace_objects.filter(id=failed.id).update(
            state=AgentFixRun.State.FAILED
        )
        retried = _fix_run(source_run, retried_from=failed)

        body = auth_client.get(f"{BASE}/{retried.id}/").json()

        assert body["check_runs"] == []

    def test_list_batches_reused_base_check_runs_without_n_plus_1(
        self, auth_client, source_run
    ):
        def add_retried_pair():
            failed = _fix_run(source_run)
            baseline = _check(failed, label="baseline")
            _complete_check(baseline)
            AgentFixRun.no_workspace_objects.filter(id=failed.id).update(
                state=AgentFixRun.State.FAILED
            )
            return (
                _fix_run(
                    source_run, retried_from=failed, state=AgentFixRun.State.FAILED
                ),
                baseline,
            )

        first_retry, first_base = add_retried_pair()
        with CaptureQueriesContext(connection) as q_one:
            r1 = auth_client.get(f"{BASE}/?environment_id={source_run.environment_id}")
        assert r1.status_code == 200
        by_id = {row["id"]: row for row in r1.json()["results"]}
        assert [run["run_id"] for run in by_id[str(first_retry.id)]["check_runs"]] == [
            str(first_base.run_test_id)
        ]

        for _ in range(3):
            add_retried_pair()
        with CaptureQueriesContext(connection) as q_four:
            r4 = auth_client.get(f"{BASE}/?environment_id={source_run.environment_id}")
        assert r4.status_code == 200
        assert len(q_four) <= len(q_one)

    @pytest.mark.parametrize("deleted", ["run", "execution"])
    def test_check_runs_of_a_deleted_run_open_no_results(
        self, auth_client, source_run, deleted
    ):
        failed = _fix_run(source_run)
        reused = _check(failed, label="baseline")
        _complete_check(reused)
        AgentFixRun.no_workspace_objects.filter(id=failed.id).update(
            state=AgentFixRun.State.FAILED
        )
        fix_run = _fix_run(source_run, retried_from=failed)
        candidate = _candidate(fix_run)
        screen = _check(
            fix_run, label="c1-target", version_id=candidate.agent_version_id
        )
        # Every check run belongs to the environment's run, each with its execution.
        assert screen.run_test_id and screen.run_test_id == reused.run_test_id
        assert screen.test_execution_id and reused.test_execution_id
        if deleted == "run":
            RunTest.no_workspace_objects.filter(id=screen.run_test_id).update(
                deleted=True
            )
        else:
            Execution.no_workspace_objects.filter(id=screen.test_execution_id).update(
                deleted=True
            )

        body = auth_client.get(f"{BASE}/{fix_run.id}/").json()

        # Its results page would not open, so the read leads to none of it: the
        # base's reused run, read from the earlier fix, and the candidate's own.
        [base_run] = body["check_runs"]
        [shown] = body["candidates"]
        [screen_run] = shown["check_runs"]
        if deleted == "run":
            assert (base_run["run_id"], base_run["test_execution_id"]) == (None, None)
            assert (screen_run["run_id"], screen_run["test_execution_id"]) == (
                None,
                None,
            )
        else:
            assert (base_run["run_id"], base_run["test_execution_id"]) == (
                str(reused.run_test_id),
                str(reused.test_execution_id),
            )
            assert (screen_run["run_id"], screen_run["test_execution_id"]) == (
                str(screen.run_test_id),
                None,
            )
        assert (base_run["label"], screen_run["label"]) == ("baseline", "c1-target")

    def test_http_patch_is_not_an_action_of_a_fix(self, auth_client, source_run):
        fix_run = _fix_run(source_run)

        response = auth_client.patch(f"{BASE}/{fix_run.id}/", {}, format="json")

        assert response.status_code == 405

    def _proven(self, source_run, kind):
        """A finished fix with a proven candidate, on an agent of this source kind."""
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=source_run.agent_version_id
        ).update(source_kind=kind)
        fix_run = _fix_run(source_run)
        candidate = _candidate(fix_run)
        AgentFixCandidate.no_workspace_objects.filter(id=candidate.id).update(
            outcome=AgentFixCandidate.Outcome.WINNER
        )
        close_fix_run(fix_run.id, AgentFixRun.State.READY)
        return fix_run, candidate

    def test_a_proven_candidate_is_made_the_default(
        self, auth_client, environment, source_run
    ):
        fix_run, candidate = self._proven(source_run, "archive")

        response = auth_client.post(
            f"{BASE}/{fix_run.id}/candidates/{candidate.id}/make-default/",
            {},
            format="json",
        )

        assert (response.status_code, response.json()) == (
            200,
            {"outcome": "validating"},
        )
        settle_validations(environment)
        environment.refresh_from_db()
        assert environment.agent_version_id == candidate.agent_version_id

    def test_a_github_agent_is_not_moved_off_its_repository(
        self, auth_client, environment, source_run
    ):
        fix_run, candidate = self._proven(source_run, "github")
        before = environment.agent_version_id

        response = auth_client.post(
            f"{BASE}/{fix_run.id}/candidates/{candidate.id}/make-default/",
            {},
            format="json",
        )

        assert (response.status_code, response.json()["error"]) == (
            422,
            "fix_github_use_pull_request",
        )
        environment.refresh_from_db()
        assert environment.agent_version_id == before

    PULL = "https://github.com/acme/agent/pull/7"

    @pytest.fixture
    def github(self, tmp_path, monkeypatch, source_run):
        """The agent's repository, connected through the App, as a local bare repository
        holding the commit the run checked out."""
        work = tmp_path / "work"
        work.mkdir()
        _git(work, "init", "-q", "-b", "main")
        (work / "agent.py").write_text("PROMPT = ''\n")
        _git(work, "add", "-A")
        _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
        commit = _git(work, "rev-parse", "HEAD")
        bare = tmp_path / "acme" / "agent.git"
        _git(tmp_path, "clone", "-q", "--bare", str(work), str(bare))
        _git(bare, "config", "uploadpack.allowAnySHA1InWant", "true")
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway.GITHUB_GIT_URL",
            f"file://{tmp_path}",
        )
        monkeypatch.setattr(
            "simulate.services.agent_fix_github.GitHubAppTokenProvider.from_settings",
            lambda: SimpleNamespace(credential=lambda _: nullcontext("app-token")),
        )
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=source_run.agent_version_id
        )
        HarnessAgentVersionRuntime.no_workspace_objects.filter(id=runtime.id).update(
            source_kind="github",
            source={"repository": "acme/agent", "ref": "refs/heads/main"},
            agent_payload={
                **(runtime.agent_payload or {}),
                "source_access": {"visibility": "private", "installation_id": "42"},
            },
        )
        payload = {
            **source_run.payload,
            "source": {
                "kind": "github",
                "repository": "acme/agent",
                "commit_sha": commit,
            },
        }
        HostedHarnessJob.no_workspace_objects.filter(id=source_run.id).update(
            payload=payload
        )
        connection = _connect_github(
            source_run.organization_id, source_run.workspace_id, "42"
        )
        self.git_data = _GitData(bare)
        return SimpleNamespace(bare=bare, commit=commit, connection=connection)

    # The repository's Git Data API, once the github fixture made the repository.
    git_data = None

    def _ship(
        self, auth_client, fix_run, candidate, replies, *, head=None, tag=None, **body
    ):
        """POST pull-request with ``body`` and GitHub's API answering ``replies`` in turn.
        A branch's head and a tag's commit are the fix's commit unless ``head`` or ``tag``
        says otherwise; the repository's default branch is main. The commit and its
        branch go through the repository's Git Data API, kept out of the calls."""
        calls = []
        source = HostedHarnessJob.no_workspace_objects.get(id=fix_run.source_run_id)
        commit = (source.payload.get("source") or {}).get("commit_sha")
        reads = {
            "/git/ref/heads/main": {"object": {"sha": head or commit}},
            "/repos/acme/agent/commits/": {"sha": tag or commit},
        }

        def answer(method, url, **kwargs):
            if "/repos/acme/agent/git/" in url and not url.endswith("/heads/main"):
                return self.git_data(method, url, **kwargs)
            if method == "GET":
                found = next(
                    (body for part, body in reads.items() if part in url), None
                )
                if found is None and url.endswith("/repos/acme/agent"):
                    found = {"default_branch": "main"}
                if found is not None:
                    return _reply(200, found)
            calls.append((method, url, kwargs))
            return _reply(*replies.pop(0))

        with patch(
            "simulate.services.agent_fix_github.requests.request", side_effect=answer
        ):
            response = auth_client.post(
                f"{BASE}/{fix_run.id}/candidates/{candidate.id}/pull-request/",
                body,
                format="json",
            )
        return response, calls

    @pytest.mark.parametrize("action", ["download", "ship"])
    def test_legacy_patch_comes_from_checked_source(
        self, auth_client, source_run, storage, github, action
    ):
        fix_run, candidate = self._proven(source_run, "github")
        with _legacy_objects(candidate, storage):
            if action == "download":
                response = auth_client.get(
                    f"{BASE}/{fix_run.id}/candidates/{candidate.id}/patch/"
                )
                assert response.status_code == 200, response.content
                assert response.content == PATCH
            else:
                with patch.object(
                    agent_fix_github, "_push", wraps=agent_fix_github._push
                ) as push:
                    response, _ = self._ship(
                        auth_client,
                        fix_run,
                        candidate,
                        [(201, {"html_url": self.PULL})],
                    )
                assert response.status_code == 200, response.content
                assert push.call_args.args[3] == PATCH
                branch = f"futureagi/fix-{str(fix_run.id)[:8]}-{candidate.attempt}"
                assert (
                    _git(github.bare, "show", f"{branch}:agent.py")
                    == "PROMPT = 'refund first'"
                )

    def test_legacy_patch_without_checked_source_is_refused(
        self, auth_client, source_run, storage, github
    ):
        fix_run, candidate = self._proven(source_run, "github")
        with _legacy_objects(candidate, storage, missing_source=True):
            download = auth_client.get(
                f"{BASE}/{fix_run.id}/candidates/{candidate.id}/patch/"
            )
            shipped, calls = self._ship(auth_client, fix_run, candidate, [])
        for response in (download, shipped):
            assert response.status_code == 409, response.content
            assert response.json()["error"] == "fix_patch_unverified"
            assert "source" in response.json()["message"].lower()
        assert calls == []

    def test_digest_mismatch_is_not_downloaded_or_shipped(
        self, auth_client, source_run, storage, github
    ):
        fix_run, candidate = self._proven(source_run, "github")
        storage.objects[candidate.patch_object_key] = b""

        download = auth_client.get(
            f"{BASE}/{fix_run.id}/candidates/{candidate.id}/patch/"
        )
        shipped, calls = self._ship(auth_client, fix_run, candidate, [])

        for response in (download, shipped):
            assert (response.status_code, response.json()["error"]) == (
                409,
                "fix_patch_unverified",
            )
        assert calls == []

    def test_a_github_winner_ships_as_one_pull_request(
        self, auth_client, source_run, github
    ):
        fix_run, candidate = self._proven(source_run, "github")
        branch = f"futureagi/fix-{str(fix_run.id)[:8]}-1"

        first, calls = self._ship(
            auth_client, fix_run, candidate, [(201, {"html_url": self.PULL})]
        )
        again, more = self._ship(auth_client, fix_run, candidate, [])

        assert (first.status_code, first.json()) == (
            200,
            {"pull_request_url": self.PULL},
        )
        assert (again.json(), more) == (first.json(), [])
        assert (
            _git(github.bare, "show", f"{branch}:agent.py") == "PROMPT = 'refund first'"
        )
        assert _git(github.bare, "rev-parse", f"{branch}~1") == github.commit
        # GitHub signs a commit the App makes with no author, committer or signature of
        # its own: it reads Verified, under the App's name and icon.
        [made] = [body for kind, body in self.git_data.writes if kind == "commits"]
        assert (sorted(made), made["parents"]) == (
            ["message", "parents", "tree"],
            [github.commit],
        )
        [(method, url, sent)] = calls
        assert (method, url) == (
            "POST",
            "https://api.github.com/repos/acme/agent/pulls",
        )
        assert (sent["json"]["head"], sent["json"]["base"]) == (branch, "main")
        assert sent["headers"]["Authorization"] == "Bearer app-token"
        [shown] = auth_client.get(f"{BASE}/{fix_run.id}/").json()["candidates"]
        assert shown["pull_request_url"] == self.PULL

    def test_the_pull_request_holds_exactly_the_candidate_version(
        self, api_client, auth_client, source_run, storage, github
    ):
        fix_run = _armed(_fix_run(source_run))
        tree = {
            "agent.py": b"PROMPT = 'refund first'\n",
            "policy.md": b"Refund first.\n",
        }
        # The engine's patch says something else; only the tree was checked.
        engine_patch = (
            b"diff --git a/agent.py b/agent.py\n--- a/agent.py\n+++ b/agent.py\n"
            b"@@ -1 +1 @@\n-PROMPT = ''\n+PROMPT = 'never refund'\n"
        )
        candidate = _engine_candidate(api_client, fix_run, tree, engine_patch)
        AgentFixCandidate.no_workspace_objects.filter(id=candidate.id).update(
            outcome=AgentFixCandidate.Outcome.WINNER
        )
        close_fix_run(fix_run.id, AgentFixRun.State.READY)

        response, _ = self._ship(
            auth_client, fix_run, candidate, [(201, {"html_url": self.PULL})]
        )

        assert response.status_code == 200, response.content
        branch = f"futureagi/fix-{str(fix_run.id)[:8]}-1"
        shipped = {
            path: run_git(["show", f"{branch}:{path}"], github.bare).stdout
            for path in _git(
                github.bare, "ls-tree", "-r", "--name-only", branch
            ).splitlines()
        }
        source = _runtime(candidate.agent_version_id).source
        version = _read(
            storage.objects[
                _source_object_key(
                    fix_run.organization_id, source["archive_artifact_id"]
                )
            ]
        )
        assert shipped == {
            path.removeprefix("source/"): data for path, data in version.items()
        }
        assert shipped == tree

    def test_a_limited_fix_ships_as_a_draft_that_says_so(
        self, auth_client, source_run, github
    ):
        fix_run, candidate = self._proven(source_run, "github")
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
            request={**fix_run.request, "held_back_scenario_keys": ["held-0", "held-1"]}
        )

        response, [(_, _, sent)] = self._ship(
            auth_client, fix_run, candidate, [(201, {"html_url": self.PULL})]
        )

        assert response.status_code == 200, response.content
        assert sent["json"]["draft"] is True
        assert "limited validation" in sent["json"]["title"]
        assert sent["json"]["body"].startswith("**Limited validation.**")
        assert "Verified by" not in sent["json"]["body"]

    def test_a_fix_with_nothing_held_back_ships_as_a_draft_proven_on_the_targets_only(
        self, auth_client, source_run, github
    ):
        fix_run, candidate = self._proven(source_run, "github")
        # With nothing held back the verdict has only the targets' rate.
        AgentFixCandidate.no_workspace_objects.filter(id=candidate.id).update(
            verdict={"reason": "passed every tier", "target_pass_rate": [0, 0.625]}
        )

        response, [(_, _, sent)] = self._ship(
            auth_client, fix_run, candidate, [(201, {"html_url": self.PULL})]
        )

        assert response.status_code == 200, response.content
        assert sent["json"]["draft"] is True
        assert "proven on the targets only" in sent["json"]["title"]
        assert sent["json"]["body"].startswith(
            "**Proven on the targets only.** No failing cases were held back from the"
            " epoch to verify it; it takes 4 or more."
        )
        assert (
            "Target pass rate 0% → 63%. No must-pass scenario broke.\n"
            in (sent["json"]["body"])
        )
        assert "### Verdict: Proven on the targets only" in sent["json"]["body"]
        assert "limited validation" not in sent["json"]["body"].lower()
        assert "Verified" not in sent["json"]["body"]

    def test_a_normal_result_ships_as_a_ready_pull_request_with_no_label(
        self, auth_client, source_run, github
    ):
        fix_run, candidate = self._proven(source_run, "github")
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
            request={
                **fix_run.request,
                "held_back_scenario_keys": [f"held-{n}" for n in range(4)],
            }
        )
        AgentFixCandidate.no_workspace_objects.filter(id=candidate.id).update(
            verdict={
                "reason": "passed every tier",
                "target_pass_rate": [0, 0.625],
                "held_back_pass_rate": [0, 0.6111],
            },
            summary=f"{'Keep the date the caller asked for ' * 6}\nWhy it works.",
        )

        response, [(_, _, sent)] = self._ship(
            auth_client, fix_run, candidate, [(201, {"html_url": self.PULL})]
        )

        assert response.status_code == 200, response.content
        assert sent["json"]["draft"] is False
        # A normal result carries no strength label, and never says Verified.
        for label in ("limited validation", "proven on the targets only", "verified"):
            assert label not in sent["json"]["title"].lower()
            assert label not in sent["json"]["body"].lower()
        assert (
            "Target pass rate 0% → 63%. No must-pass scenario broke.\n"
            in sent["json"]["body"]
        )
        assert "Held-back pass rate" not in sent["json"]["body"]
        assert "61%" not in sent["json"]["body"]
        # Not the last revision's summary: with no diagnosis, the files the whole diff changes.
        assert sent["json"]["title"] == "Epoch: change agent.py"

    def test_a_repository_without_drafts_gets_a_pull_request_that_still_says_so(
        self, auth_client, source_run, github
    ):
        fix_run, candidate = self._proven(source_run, "github")
        refused = {
            "message": "Validation Failed",
            "errors": [
                {"message": "Draft pull requests are not supported in this repository."}
            ],
        }

        response, calls = self._ship(
            auth_client,
            fix_run,
            candidate,
            [(422, refused), (201, {"html_url": self.PULL})],
        )

        assert response.status_code == 200, response.content
        assert [sent["json"]["draft"] for _, _, sent in calls] == [True, False]
        assert "proven on the targets only" in calls[1][2]["json"]["title"]

    def test_a_pull_request_github_already_has_is_found_not_duplicated(
        self, auth_client, source_run, github
    ):
        fix_run, candidate = self._proven(source_run, "github")
        self._ship(auth_client, fix_run, candidate, [(201, {"html_url": self.PULL})])
        branch = _git(
            github.bare, "rev-parse", f"futureagi/fix-{str(fix_run.id)[:8]}-1"
        )
        # The URL was not kept: the branch already holds the change, so nothing is
        # written again, and GitHub's PR is found.
        AgentFixCandidate.no_workspace_objects.filter(id=candidate.id).update(
            pull_request_url=""
        )
        written = len(self.git_data.writes)

        response, calls = self._ship(
            auth_client,
            fix_run,
            candidate,
            [
                (422, {"message": "A pull request already exists for acme:branch."}),
                (200, [{"html_url": self.PULL}]),
            ],
        )

        assert (response.status_code, response.json()) == (
            200,
            {"pull_request_url": self.PULL},
        )
        assert [method for method, _, _ in calls] == ["POST", "GET"]
        assert (
            calls[1][2]["params"]["head"]
            == f"acme:futureagi/fix-{str(fix_run.id)[:8]}-1"
        )
        assert (
            _git(github.bare, "rev-parse", f"futureagi/fix-{str(fix_run.id)[:8]}-1")
            == branch
        )
        assert len(self.git_data.writes) == written

    def test_a_retry_whose_description_changed_keeps_the_branch_it_pushed(
        self, auth_client, source_run, github
    ):
        # The body says more once the evals finish grading; the change is the same.
        fix_run, candidate = self._proven(source_run, "github")
        branch = f"futureagi/fix-{str(fix_run.id)[:8]}-1"
        self.git_data.fail["refs"] = (500, {"message": "Server Error"})
        failed, _ = self._ship(auth_client, fix_run, candidate, [])
        self.git_data.fail.clear()
        # The ref did go through on GitHub's side before it answered.
        [sha] = self.git_data.made
        _git(github.bare, "update-ref", f"refs/heads/{branch}", sha)

        with patch.object(
            agent_fix_github, "_description", return_value=("Epoch: change", "new")
        ):
            response, calls = self._ship(
                auth_client, fix_run, candidate, [(201, {"html_url": self.PULL})]
            )

        assert (failed.status_code, failed.json()["error"]) == (
            502,
            "fix_github_push_failed",
        )
        assert response.status_code == 200, response.content
        assert _git(github.bare, "rev-parse", branch) == sha
        assert self.git_data.made == [sha]

    def test_a_branch_made_by_another_ship_at_the_same_time_is_kept(
        self, auth_client, source_run, github
    ):
        fix_run, candidate = self._proven(source_run, "github")
        branch = f"futureagi/fix-{str(fix_run.id)[:8]}-1"
        # Another ship of the same candidate made the branch first, with the same change.
        self.git_data.before_ref = lambda sha: _git(
            github.bare, "update-ref", f"refs/heads/{branch}", sha
        )

        response, _ = self._ship(
            auth_client, fix_run, candidate, [(201, {"html_url": self.PULL})]
        )

        assert response.status_code == 200, response.content
        assert (
            _git(github.bare, "show", f"{branch}:agent.py") == "PROMPT = 'refund first'"
        )

    @pytest.mark.parametrize(
        ("kind", "reply", "refusal"),
        [
            (
                "blobs",
                (403, {"message": "Resource not accessible by integration"}),
                (422, "fix_github_no_write_access", False),
            ),
            (
                "blobs",
                (
                    403,
                    {"message": "API rate limit exceeded"},
                    {"x-ratelimit-remaining": "0"},
                ),
                (502, "fix_github_rate_limited", True),
            ),
            (
                "trees",
                (429, {"message": "secondary rate limit"}, {"retry-after": "60"}),
                (502, "fix_github_rate_limited", True),
            ),
            (
                "trees",
                (502, {"message": "Bad Gateway"}),
                (502, "fix_github_push_failed", True),
            ),
            (
                "commits",
                (422, {"message": "Tree SHA does not exist"}),
                (502, "fix_github_push_failed", False),
            ),
            # GitHub's tree is not the one the patch made here: nothing is committed.
            ("trees", (201, {"sha": "0" * 40}), (502, "fix_github_push_failed", False)),
        ],
    )
    def test_a_write_github_refuses_fails_the_ship_and_moves_no_branch(
        self, auth_client, source_run, github, kind, reply, refusal
    ):
        fix_run, candidate = self._proven(source_run, "github")
        branch = f"futureagi/fix-{str(fix_run.id)[:8]}-1"
        self.git_data.fail[kind] = reply

        response, calls = self._ship(auth_client, fix_run, candidate, [])

        status, code, retryable = refusal
        assert (
            response.status_code,
            response.json()["error"],
            response.json().get("retryable", False),
            calls,
        ) == (status, code, retryable, [])
        assert "refs" not in [kind for kind, _ in self.git_data.writes]
        assert self.git_data._head(f"refs/heads/{branch}") is None

    def test_a_candidate_that_deletes_a_file_ships_without_it(
        self, api_client, auth_client, source_run, storage, github
    ):
        fix_run = _armed(_fix_run(source_run))
        tree = {"policy.md": b"Refund first.\n"}
        # Only the tree is checked; the engine's patch is beside it.
        engine_patch = (
            b"diff --git a/agent.py b/agent.py\ndeleted file mode 100644\n"
            b"--- a/agent.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-PROMPT = ''\n"
        )
        candidate = _engine_candidate(api_client, fix_run, tree, engine_patch)
        AgentFixCandidate.no_workspace_objects.filter(id=candidate.id).update(
            outcome=AgentFixCandidate.Outcome.WINNER
        )
        close_fix_run(fix_run.id, AgentFixRun.State.READY)

        response, _ = self._ship(
            auth_client, fix_run, candidate, [(201, {"html_url": self.PULL})]
        )

        assert response.status_code == 200, response.content
        branch = f"futureagi/fix-{str(fix_run.id)[:8]}-1"
        assert _git(github.bare, "ls-tree", "-r", "--name-only", branch) == "policy.md"
        [trees] = [body for kind, body in self.git_data.writes if kind == "trees"]
        assert {"path": "agent.py", "mode": "100644", "type": "blob", "sha": None} in (
            trees["tree"]
        )

    def test_a_branch_someone_changed_is_not_overwritten(
        self, auth_client, source_run, github, tmp_path
    ):
        fix_run, candidate = self._proven(source_run, "github")
        branch = f"futureagi/fix-{str(fix_run.id)[:8]}-1"
        other = tmp_path / "other"
        _git(tmp_path, "clone", "-q", str(github.bare), str(other))
        (other / "agent.py").write_text("PROMPT = 'mine'\n")
        _git(other, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "x")
        _git(other, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")

        response, calls = self._ship(auth_client, fix_run, candidate, [])

        assert (response.status_code, response.json()["error"], calls) == (
            409,
            "fix_github_branch_changed",
            [],
        )
        assert _git(github.bare, "show", f"{branch}:agent.py") == "PROMPT = 'mine'"
        # Checked before anything is uploaded.
        assert self.git_data.writes == []

    def test_a_repository_name_that_could_leave_its_path_is_refused(
        self, auth_client, source_run, github
    ):
        fix_run, candidate = self._proven(source_run, "github")
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=source_run.agent_version_id
        ).update(source={"repository": "acme/../agent", "ref": "refs/heads/main"})

        response, calls = self._ship(auth_client, fix_run, candidate, [])

        assert (response.status_code, response.json()["error"], calls) == (
            422,
            "github_repository_invalid",
            [],
        )

    @pytest.mark.parametrize("unconnected", ["archive", "no_installation"])
    def test_a_pull_request_needs_a_connected_repository(
        self, auth_client, source_run, github, unconnected
    ):
        fix_run, candidate = self._proven(
            source_run, "archive" if unconnected == "archive" else "github"
        )
        if unconnected == "no_installation":
            HarnessAgentVersionRuntime.no_workspace_objects.filter(
                agent_version_id=source_run.agent_version_id
            ).update(agent_payload={"source_access": {"visibility": "public"}})

        response, calls = self._ship(auth_client, fix_run, candidate, [])

        assert (response.status_code, response.json()["error"], calls) == (
            422,
            "fix_github_not_connected",
            [],
        )

    def test_a_pull_request_refuses_a_disconnected_or_foreign_installation(
        self, auth_client, user, source_run
    ):
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=source_run.agent_version_id
        )
        HarnessAgentVersionRuntime.no_workspace_objects.filter(id=runtime.id).update(
            source_kind="github",
            source={"repository": "acme/agent", "ref": "refs/heads/main"},
            agent_payload={
                **(runtime.agent_payload or {}),
                "source_access": {"visibility": "public", "installation_id": "42"},
            },
        )
        HostedHarnessJob.no_workspace_objects.filter(id=source_run.id).update(
            payload={
                **source_run.payload,
                "source": {
                    "kind": "github",
                    "repository": "acme/agent",
                    "commit_sha": "a" * 40,
                },
            }
        )
        source_run.refresh_from_db()
        fix_run, candidate = self._proven(source_run, "github")
        connection = _connect_github(
            source_run.organization_id, source_run.workspace_id, "42"
        )

        ready = ship_readiness(source_run.agent_version_id, source_run)
        assert ready is not None
        assert (ready.path, ready.blocked) == (ShipPath.PULL_REQUEST, None)

        url = f"{BASE}/{fix_run.id}/candidates/{candidate.id}/pull-request/"
        # Disconnect (soft delete), then an active connection in another org, then
        # a paused connection in the same org: none may mint a token or write.
        connection.delete()
        other_org = Organization.objects.create(name="Other GitHub Org")
        other_ws = Workspace.no_workspace_objects.create(
            name="Other", organization=other_org, created_by=user
        )
        for setup in (
            lambda: None,
            lambda: _connect_github(other_org.id, other_ws.id, "42"),
            lambda: _connect_github(
                source_run.organization_id,
                source_run.workspace_id,
                "42",
                status=ConnectionStatus.PAUSED,
            ),
        ):
            setup()
            readiness = ship_readiness(source_run.agent_version_id, source_run)
            assert readiness is not None
            assert readiness.path == ShipPath.PULL_REQUEST
            assert readiness.blocked is not None
            assert readiness.blocked.code == "github_installation_not_connected"
            assert "download the patch instead" not in readiness.blocked.message

            with (
                patch(
                    "integrations.services.github_app.installation_connected",
                    wraps=github_app.installation_connected,
                ) as connected,
                patch("integrations.services.github_app.installation_token") as mint,
                patch(
                    "integrations.services.github_app.revoke_installation_token"
                ) as revoke,
                patch(
                    "simulate.services.agent_fix_github.requests.request"
                ) as github_http,
            ):
                response = auth_client.post(url, {}, format="json")

            assert (response.status_code, response.json()["error"]) == (
                422,
                "github_installation_not_connected",
            )
            connected.assert_called_once_with(
                organization_id=source_run.organization_id,
                workspace_id=source_run.workspace_id,
                installation_id="42",
            )
            mint.assert_not_called()
            revoke.assert_not_called()
            github_http.assert_not_called()

    TIERS = ["static", "target", "held-back", "must-pass", "repeats", "ceilings"]
    REGRESSED = f"{KEYS[1]}: cancels_visit"
    REASON = "The refund fix matters more than the cancel flow."

    def _vetoed(
        self,
        source_run,
        kind,
        *,
        failed=("must-pass",),
        protected=(),
        held_back=True,
        tiers=None,
        plan_held_back=None,
        plan=True,
    ):
        """A finished fix whose candidate the verdict refused at the ``failed`` tiers, on an
        agent of this source kind. A failed screen skips the tiers after it; the final
        check records all of its tiers. Without ``held_back`` the fix has no held-back
        case, so the verdict has no held-back tier and no held-back rate. ``tiers``
        replaces the recorded tiers."""
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=source_run.agent_version_id
        ).update(source_kind=kind)
        fix_run = _fix_run(source_run)
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
            request={
                **fix_run.request,
                "protected_scenario_keys": list(protected),
                "held_back_scenario_keys": [f"held-{n}" for n in range(4)]
                if held_back
                else [],
            },
            # The comparison the engine froze; plan_held_back overrides its held-back count.
            plan={
                "target": 4,
                "held_back": (4 if held_back else 0)
                if plan_held_back is None
                else plan_held_back,
                "must_pass": 2,
                "protected": len(protected),
                "max_candidates": 3,
                "repeats": 3,
                "baseline_spread_pts": 0,
            }
            if plan
            else None,
        )
        fix_run.refresh_from_db()
        candidate = _candidate(fix_run)
        names = [name for name in self.TIERS if held_back or name != "held-back"]
        first = min(names.index(name) for name in failed)
        final = first >= names.index("must-pass")
        recorded = [
            {
                "name": name,
                "status": "failed"
                if name in failed
                else "passed"
                if at < first or final
                else "skipped",
                "detail": "",
            }
            for at, name in enumerate(names)
        ]
        AgentFixCandidate.no_workspace_objects.filter(id=candidate.id).update(
            outcome=AgentFixCandidate.Outcome.REJECTED,
            verdict={
                "accepted": False,
                "reason": f"{failed[0]}: failed",
                "target_pass_rate": [0, 0.75],
                "held_back_pass_rate": [0, 0.5] if held_back else None,
                "must_pass_regressions": [self.REGRESSED]
                if "must-pass" in failed
                else [],
                "must_pass_within_noise": [],
                "tiers": recorded if tiers is None else tiers,
            },
        )
        close_fix_run(fix_run.id, AgentFixRun.State.NO_IMPROVEMENT)
        candidate.refresh_from_db()
        return fix_run, candidate

    def _override(self, browser_client, fix_run):
        [shown] = browser_client.get(f"{BASE}/{fix_run.id}/").json()["candidates"]
        return shown["override"]

    def test_a_candidate_only_must_pass_refused_ships_with_a_reason_it_names(
        self, browser_client, user, source_run, github
    ):
        fix_run, candidate = self._vetoed(source_run, "github")
        before = self._override(browser_client, fix_run)

        response, [(_, _, sent)] = self._ship(
            browser_client,
            fix_run,
            candidate,
            [(201, {"html_url": self.PULL})],
            override_reason=self.REASON,
        )

        assert before == {
            "allowed": True,
            "regressions": [self.REGRESSED],
            "reason": "",
            "by": None,
            "at": None,
        }
        assert (response.status_code, response.json()) == (
            200,
            {"pull_request_url": self.PULL},
        )
        pull = sent["json"]
        assert pull["draft"] is True
        assert pull["title"].startswith("Epoch (known regression): ")
        assert pull["body"].startswith("**Known regression.**")
        # By the scenario's name in the environment, never by its key.
        key, _ = self.REGRESSED.split(": ")
        name = next(one.name for one in inventory(fix_run) if one.key == key)
        assert f"- Must-pass scenario “{name}”" in pull["body"]
        assert f"“{key}”" not in pull["body"]
        assert f"> {self.REASON}" in pull["body"]
        assert "Verified by" not in pull["body"]
        after = self._override(browser_client, fix_run)
        assert (after["allowed"], after["reason"], after["by"]["id"]) == (
            True,
            self.REASON,
            str(user.id),
        )
        assert after["at"] is not None

    @pytest.mark.parametrize("body", [{}, {"override_reason": "   "}])
    def test_a_candidate_only_must_pass_refused_needs_a_reason(
        self, browser_client, source_run, github, body
    ):
        fix_run, candidate = self._vetoed(source_run, "github")

        response, calls = self._ship(browser_client, fix_run, candidate, [], **body)

        assert (response.status_code, response.json()["error"], calls) == (
            422,
            "fix_override_reason_required",
            [],
        )
        assert self._override(browser_client, fix_run)["reason"] == ""

    @pytest.mark.parametrize(
        ("failed", "protected"),
        [
            (("held-back",), ()),
            (("static",), ()),
            (("must-pass", "repeats"), ()),
            (("must-pass",), (KEYS[1],)),
        ],
        ids=["held-back", "static", "must-pass-and-repeats", "protected-case-lost"],
    )
    def test_a_candidate_refused_for_anything_else_cannot_ship_with_a_reason(
        self, browser_client, source_run, github, failed, protected
    ):
        fix_run, candidate = self._vetoed(
            source_run, "github", failed=failed, protected=protected
        )

        response, calls = self._ship(
            browser_client, fix_run, candidate, [], override_reason=self.REASON
        )

        assert (response.status_code, response.json()["error"], calls) == (
            422,
            "fix_candidate_not_proven",
            [],
        )
        override = self._override(browser_client, fix_run)
        assert (override["allowed"], override["regressions"]) == (False, [])

    def test_a_fix_without_held_back_cases_ships_a_must_pass_refusal_with_a_reason(
        self, browser_client, source_run, github
    ):
        fix_run, candidate = self._vetoed(source_run, "github", held_back=False)

        response, calls = self._ship(
            browser_client,
            fix_run,
            candidate,
            [(201, {"html_url": self.PULL})],
            override_reason=self.REASON,
        )

        assert self._override(browser_client, fix_run)["allowed"] is True
        assert (response.status_code, len(calls)) == (200, 1)

    @pytest.mark.parametrize(
        ("ceilings", "lock"),
        [("skipped", "skipped"), ("passed", "skipped"), ("skipped", "passed")],
        ids=["nothing-measured", "lock-not-verified", "cost-not-verified"],
    )
    def test_a_check_that_could_not_be_measured_does_not_stop_an_override(
        self, browser_client, source_run, github, ceilings, lock
    ):
        def allowed(ceilings, lock):
            AgentFixRun.no_workspace_objects.all().delete()
            tiers = [
                *self._final(skip=("ceilings",)),
                {"name": "ceilings", "status": ceilings},
                {"name": "model-lock", "status": lock},
            ]
            fix_run, _ = self._vetoed(source_run, "github", tiers=tiers)
            return self._override(browser_client, fix_run)["allowed"]

        # A measured breach still refuses it.
        assert (
            allowed(ceilings, lock),
            allowed("failed", lock),
            allowed(ceilings, "failed"),
        ) == (True, False, False)

    def test_a_verdict_from_before_the_model_lock_tier_reads_as_it_always_did(
        self, browser_client, source_run, github
    ):
        def override(tiers):
            AgentFixRun.no_workspace_objects.all().delete()
            fix_run, _ = self._vetoed(source_run, "github", tiers=tiers)
            [shown] = browser_client.get(f"{BASE}/{fix_run.id}/").json()["candidates"]
            return shown["verdict"]["tiers"], shown["override"]["allowed"]

        old = self._final()
        # The old engine's six tiers, only must-pass failed: it ships on a reason.
        shown, allowed = override(old)
        # Its skipped ceilings were never run, not unverified: that still refuses it.
        _, unrun = override(
            [*old[:5], {"name": "ceilings", "status": "skipped", "detail": ""}]
        )

        # Its ceilings judged an unmetered agent's reply time alone: the cost reads unknown.
        assert [(one["name"], one["status"]) for one in shown] == [
            (one["name"], "skipped" if one["name"] == "ceilings" else one["status"])
            for one in old
        ]
        assert (allowed, unrun) == (True, False)

    @pytest.mark.parametrize(
        ("metered", "status", "parts"),
        [
            (
                False,
                "skipped",
                [
                    {"name": "reply latency", "status": "passed", "detail": ""},
                    {"name": "agent cost", "status": "skipped", "detail": ""},
                ],
            ),
            (True, "passed", []),
        ],
        ids=["unmetered", "metered"],
    )
    def test_an_older_engines_ceilings_read_its_cost_as_unknown_unless_metered(
        self, browser_client, source_run, github, metered, status, parts
    ):
        detail = "cost not measurable; latency 32.6s (baseline 55.4s, ceiling 3600s)"
        tiers = [
            *self._final(failed="", skip=("ceilings",)),
            {"name": "ceilings", "status": "passed", "detail": detail},
        ]
        fix_run, candidate = self._vetoed(source_run, "github", tiers=tiers)
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
            request={**fix_run.request, "meters_agent_cost": metered}
        )
        stored = AgentFixCandidate.no_workspace_objects.get(id=candidate.id).verdict

        [shown] = browser_client.get(f"{BASE}/{fix_run.id}/").json()["candidates"]

        assert shown["verdict"]["tiers"][-1] == {
            "name": "ceilings",
            "status": status,
            "detail": detail,
            "parts": parts,
            # An older engine sent no medians.
            "latency": None,
            "cost": None,
        }
        # Only the read changes: the stored verdict, which decides, is as the engine sent it.
        assert (
            AgentFixCandidate.no_workspace_objects.get(id=candidate.id).verdict
            == stored
        )

    def _final(self, failed="must-pass", skip=()):
        return [
            {"name": name, "status": "failed" if name == failed else "passed"}
            for name in self.TIERS
            if name not in skip
        ]

    @pytest.mark.parametrize(
        "tiers",
        [
            pytest.param(
                [{"name": "must-pass", "status": "failed"}], id="must-pass-only"
            ),
            pytest.param([], id="no-tiers"),
            pytest.param(None, id="tiers-not-recorded"),
            pytest.param("final-without-held-back", id="held-back-tier-missing"),
            pytest.param("final-without-ceilings", id="ceilings-missing"),
            pytest.param("final-with-must-pass-twice", id="duplicate-tier"),
            pytest.param("final-reordered", id="tiers-out-of-order"),
            pytest.param("final-with-a-pending-repeats", id="repeats-pending"),
        ],
    )
    def test_a_verdict_short_of_the_whole_final_check_cannot_ship_with_a_reason(
        self, browser_client, source_run, github, tiers
    ):
        final = self._final()
        recorded = (
            {
                "final-without-held-back": self._final(skip=("held-back",)),
                "final-without-ceilings": self._final(skip=("ceilings",)),
                "final-with-must-pass-twice": [*final[:4], final[3], *final[4:]],
                "final-reordered": [final[1], final[0], *final[2:]],
                "final-with-a-pending-repeats": [
                    *final[:4],
                    {"name": "repeats", "status": "pending"},
                    final[5],
                ],
            }.get(tiers, tiers)
            if isinstance(tiers, str)
            else tiers
        )
        fix_run, candidate = self._vetoed(source_run, "github", tiers=recorded)
        if recorded is None:
            AgentFixCandidate.no_workspace_objects.filter(id=candidate.id).update(
                verdict={**candidate.verdict, "tiers": None}
            )

        response, calls = self._ship(
            browser_client, fix_run, candidate, [], override_reason=self.REASON
        )

        assert (response.status_code, response.json()["error"], calls) == (
            422,
            "fix_candidate_not_proven",
            [],
        )
        override = self._override(browser_client, fix_run)
        assert (override["allowed"], override["regressions"]) == (False, [])

    def test_a_verdict_missing_both_the_held_back_tier_and_rate_cannot_ship(
        self, browser_client, source_run, github
    ):
        # The verdict looks like a fix without held-back cases, but the plan froze 4.
        fix_run, candidate = self._vetoed(
            source_run, "github", held_back=False, plan_held_back=4
        )

        response, calls = self._ship(
            browser_client, fix_run, candidate, [], override_reason=self.REASON
        )

        assert (response.status_code, response.json()["error"], calls) == (
            422,
            "fix_candidate_not_proven",
            [],
        )
        assert self._override(browser_client, fix_run)["allowed"] is False

    def test_a_fix_without_its_frozen_plan_cannot_ship_a_refusal(
        self, browser_client, source_run, github
    ):
        fix_run, candidate = self._vetoed(source_run, "github", plan=False)

        response, calls = self._ship(
            browser_client, fix_run, candidate, [], override_reason=self.REASON
        )

        assert (response.status_code, response.json()["error"], calls) == (
            422,
            "fix_candidate_not_proven",
            [],
        )
        assert self._override(browser_client, fix_run)["allowed"] is False

    def test_a_winner_ships_as_before_and_takes_no_reason(
        self, browser_client, source_run, github
    ):
        fix_run, candidate = self._proven(source_run, "github")
        override = self._override(browser_client, fix_run)

        refused, none = self._ship(
            browser_client, fix_run, candidate, [], override_reason=self.REASON
        )
        shipped, [(_, _, sent)] = self._ship(
            browser_client, fix_run, candidate, [(201, {"html_url": self.PULL})]
        )

        assert override == {
            "allowed": False,
            "regressions": [],
            "reason": "",
            "by": None,
            "at": None,
        }
        assert (refused.status_code, refused.json()["error"], none) == (
            422,
            "fix_override_not_needed",
            [],
        )
        assert shipped.status_code == 200, shipped.content
        assert "known regression" not in sent["json"]["title"]
        assert "Known regression" not in sent["json"]["body"]

    def test_an_uploaded_agent_s_vetoed_candidate_becomes_the_default_on_a_reason(
        self, browser_client, user, environment, source_run
    ):
        fix_run, candidate = self._vetoed(source_run, "archive")
        before = environment.agent_version_id
        url = f"{BASE}/{fix_run.id}/candidates/{candidate.id}/make-default/"

        refused = browser_client.post(url, {}, format="json")
        environment.refresh_from_db()
        unmoved = environment.agent_version_id
        shipped = browser_client.post(
            url, {"override_reason": self.REASON}, format="json"
        )

        assert (refused.status_code, refused.json()["error"], unmoved) == (
            422,
            "fix_override_reason_required",
            before,
        )
        assert (shipped.status_code, shipped.json()) == (200, {"outcome": "validating"})
        settle_validations(environment)
        environment.refresh_from_db()
        assert environment.agent_version_id == candidate.agent_version_id
        override = self._override(browser_client, fix_run)
        assert (override["reason"], override["by"]["id"]) == (self.REASON, str(user.id))

    def test_an_uploaded_fix_is_not_shipped_over_a_default_that_moved_even_on_a_reason(
        self, browser_client, environment, source_run
    ):
        fix_run, candidate = self._vetoed(source_run, "archive")
        # Another fix from the same run shipped first.
        _, shipped = self._proven(source_run, "archive")
        browser_client.post(
            f"{BASE}/{shipped.fix_run_id}/candidates/{shipped.id}/make-default/",
            {},
            format="json",
        )
        # Its pairing with the defaults validates before it moves.
        settle_validations(environment)

        response = browser_client.post(
            f"{BASE}/{fix_run.id}/candidates/{candidate.id}/make-default/",
            {"override_reason": self.REASON},
            format="json",
        )

        assert (response.status_code, response.json()["error"]) == (
            409,
            "fix_base_moved",
        )
        environment.refresh_from_db()
        assert environment.agent_version_id == shipped.agent_version_id
        assert self._override(browser_client, fix_run)["reason"] == ""

    def _pin(self, source_run, ref):
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=source_run.agent_version_id
        )
        HarnessAgentVersionRuntime.no_workspace_objects.filter(id=runtime.id).update(
            source={**runtime.source, "ref": ref}
        )

    # A tag ref that names no tag has no commit to compare, as a commit has none.
    @pytest.mark.parametrize("pin", ["refs/tags/v1", "commit", "refs/tags/"])
    def test_a_github_agent_pinned_to_a_tag_or_commit_ships_while_main_moves(
        self, browser_client, source_run, github, pin
    ):
        self._pin(source_run, github.commit if pin == "commit" else pin)
        fix_run, candidate = self._proven(source_run, "github")

        response, [(_, _, sent)] = self._ship(
            browser_client,
            fix_run,
            candidate,
            [(201, {"html_url": self.PULL})],
            head="f" * 40,
        )

        assert response.status_code == 200, response.content
        assert sent["json"]["base"] == "main"

    def test_a_github_agent_pinned_to_a_tag_that_moved_is_not_shipped(
        self, browser_client, source_run, github
    ):
        self._pin(source_run, "refs/tags/v1")
        fix_run, candidate = self._proven(source_run, "github")

        response, calls = self._ship(
            browser_client, fix_run, candidate, [], tag="e" * 40
        )

        assert (response.status_code, response.json()["error"], calls) == (
            409,
            "fix_base_moved",
            [],
        )
        assert "v1 @ eeeeeee" in response.json()["message"]

    @pytest.mark.parametrize("reason", ["", "the regression is a flaky check"])
    def test_a_github_fix_is_not_shipped_when_its_branch_moved(
        self, browser_client, source_run, github, reason
    ):
        fix_run, candidate = (
            self._vetoed(source_run, "github")
            if reason
            else self._proven(source_run, "github")
        )
        body = {"override_reason": reason} if reason else {}

        response, calls = self._ship(
            browser_client, fix_run, candidate, [], head="f" * 40, **body
        )

        assert (response.status_code, response.json()["error"], calls) == (
            409,
            "fix_base_moved",
            [],
        )
        assert f"main @ {github.commit[:7]}" in response.json()["message"]
        assert "main @ fffffff" in response.json()["message"]
        # Nothing was pushed, and no reason was recorded.
        assert _git(github.bare, "for-each-ref", "refs/heads/futureagi") == ""
        assert self._override(browser_client, fix_run)["reason"] == ""


def test_variations_progress_in_detail_and_list_with_bounded_queries(
    auth_client, user, workspace, storage, environment, source_run
):
    from simulate.tests.test_harness_affected_scenarios import _proved_on

    def built_env(key):
        job = _environment(user, workspace, key, storage)
        _proved_on(job, job.environment_version)
        return job

    def attach_writing_events(env, run, submitted):
        conv, _ = HostedHarnessConversation.no_workspace_objects.get_or_create(
            job=env,
            defaults={"organization": env.organization, "workspace": env.workspace},
        )
        msg_seq = (
            HostedHarnessConversationMessage.no_workspace_objects.filter(
                conversation=conv
            )
            .order_by("-sequence")
            .values_list("sequence", flat=True)
            .first()
            or 0
        ) + 1
        seq_base = (
            HostedHarnessConversationEvent.no_workspace_objects.filter(
                conversation=conv
            )
            .order_by("-sequence")
            .values_list("sequence", flat=True)
            .first()
            or 0
        )
        msg = HostedHarnessConversationMessage.no_workspace_objects.create(
            conversation=conv,
            sequence=msg_seq,
            role=HostedHarnessConversationMessage.Role.USER,
            client_request_id=f"fix-{run.id}-variations",
            content="write variations",
            payload={"from_platform": True},
        )
        now = timezone.now()
        HostedHarnessConversationEvent.no_workspace_objects.create(
            event_id=f"api-var-{run.id}-start",
            conversation=conv,
            sequence=seq_base + 1,
            kind="turn_started",
            payload={"command_message_id": str(msg.id)},
            digest="sha256:" + "1" * 64,
            emitted_at=now - timedelta(seconds=90),
        )
        for idx in range(submitted):
            HostedHarnessConversationEvent.no_workspace_objects.create(
                event_id=f"api-var-{run.id}-tool-{idx}",
                conversation=conv,
                sequence=seq_base + 2 + idx,
                kind="tool_started",
                payload={"tool": "submit_scenario"},
                digest="sha256:" + f"{seq_base + 2 + idx:064d}",
                emitted_at=now - timedelta(seconds=60),
            )

    env_2 = built_env("fix-var-prog-2")
    env_3 = built_env("fix-var-prog-3")
    src_2 = _run(env_2, key="src-2")
    src_3 = _run(env_3, key="src-3")
    _receipts(src_2, {KEYS[0]: {"refunded": False}, KEYS[1]: {"refunded": True}})
    _receipts(src_3, {KEYS[0]: {"refunded": False}, KEYS[1]: {"refunded": True}})

    run_1 = _fix_run(
        source_run, state=AgentFixRun.State.RUNNING, step=FixStep.VARIATIONS
    )
    attach_writing_events(environment, run_1, submitted=2)
    run_2 = _fix_run(src_2, state=AgentFixRun.State.READY, step=FixStep.VARIATIONS)
    run_3 = _fix_run(src_3, state=AgentFixRun.State.READY, step=FixStep.VARIATIONS)
    settled = _fix_run(
        source_run, state=AgentFixRun.State.TOO_FEW_CASES, step=FixStep.VARIATIONS
    )

    detail = auth_client.get(f"{BASE}/{run_1.id}/").json()
    assert detail["variations_progress"] == {
        "phase": "writing",
        "target_count": 3,
        "submitted_count": 2,
        "written_count": 0,
        "checked_count": 0,
        "check_total": 0,
        "elapsed_seconds": detail["variations_progress"]["elapsed_seconds"],
    }
    assert detail["variations_progress"]["elapsed_seconds"] >= 85
    assert (
        auth_client.get(f"{BASE}/{settled.id}/").json()["variations_progress"] is None
    )

    with CaptureQueriesContext(connection) as one_cap:
        one_listed = auth_client.get(f"{BASE}/").json()
    by_id_one = {row["id"]: row for row in one_listed["results"]}
    assert by_id_one[str(run_1.id)]["variations_progress"]["submitted_count"] == 2
    assert by_id_one[str(settled.id)]["variations_progress"] is None

    # Activate writing runs on env_2 and env_3 too; query count must remain identical.
    AgentFixRun.no_workspace_objects.filter(id__in=[run_2.id, run_3.id]).update(
        state=AgentFixRun.State.RUNNING
    )
    attach_writing_events(env_2, run_2, submitted=1)
    attach_writing_events(env_3, run_3, submitted=3)

    with CaptureQueriesContext(connection) as multi_cap:
        multi_listed = auth_client.get(f"{BASE}/").json()
    assert len(multi_cap.captured_queries) == len(one_cap.captured_queries)
    by_id_multi = {row["id"]: row for row in multi_listed["results"]}
    assert by_id_multi[str(run_1.id)]["variations_progress"]["submitted_count"] == 2
    assert by_id_multi[str(run_2.id)]["variations_progress"]["submitted_count"] == 1
    assert by_id_multi[str(run_3.id)]["variations_progress"]["submitted_count"] == 3


def test_a_plan_refusal_names_the_feature_epoch():
    """The plan and licence gate names the feature the way every screen does."""
    refusal = CapabilityDecision(
        allowed=False,
        feature_id="fix_my_agent",
        reason_code=DenialReason.PLAN_FEATURE_MISSING.value,
    )

    assert denial_message(refusal) == "Epoch isn't included in your plan."


@pytest.mark.parametrize(
    "held_back, limited",
    [
        (0, False),
        (HELD_BACK_VERIFIED_MIN - 1, True),
        (HELD_BACK_VERIFIED_MIN, False),
        (HELD_BACK_VERIFIED_MIN + 2, False),
    ],
)
def test_too_few_held_back_cases_limit_a_fix_s_validation(
    auth_client, environment, source_run, held_back, limited
):
    fix_run = _fix_run(source_run)
    AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
        request={
            **fix_run.request,
            "held_back_scenario_keys": [f"held-{n}" for n in range(held_back)],
        }
    )

    read = auth_client.get(f"{BASE}/{fix_run.id}/").json()
    listed = auth_client.get(f"{BASE}/", {"environment_id": str(environment.id)}).json()

    for epoch in (read, listed["results"][0]):
        assert epoch["limited_validation"] is limited
        assert epoch["held_back_verified_min"] == HELD_BACK_VERIFIED_MIN


def _judged(run, config, *, passes=0, status="completed"):
    """Stores an eval on each of a run's calls, the first ``passes`` of them passing."""
    for index, execution in enumerate(_executions(run)):
        call = execution.call_execution
        call.eval_outputs = {
            str(config.id): {
                "status": status,
                "output": "Passed" if index < passes else "Failed",
                "output_type": "Pass/Fail",
            }
        }
        call.save(update_fields=["eval_outputs"])


class TestEvalWarnings:
    TRIALS = 12

    def _arms(self, source_run, *, keys=(KEYS[0],), outcome="winner"):
        fix_run = _armed(_fix_run(source_run))
        candidate = _candidate(fix_run)
        AgentFixCandidate.no_workspace_objects.filter(id=candidate.id).update(
            outcome=outcome
        )
        # The base version's baseline and the winner's final check: the runs compared.
        base = _check(fix_run, label="baseline-r1", keys=keys, trials=self.TRIALS)
        mine = _check(
            fix_run,
            label="c1-finalist-r1",
            version_id=candidate.agent_version_id,
            keys=(KEYS[0],),
            trials=self.TRIALS,
        )
        return fix_run, base, mine, _mapped_eval(source_run)

    def _read(self, auth_client, fix_run):
        read = auth_client.get(f"{BASE}/{fix_run.id}/")
        assert read.status_code == 200, read.content
        return read.json()

    def _warnings(self, auth_client, fix_run):
        return self._read(auth_client, fix_run)["eval_warnings"]

    @staticmethod
    def _finished(*runs):
        """The runs' calls finished, as grading needs them."""
        CallExecution.objects.filter(
            id__in=[one.call_execution_id for run in runs for one in _executions(run)]
        ).update(status=CallExecution.CallStatus.COMPLETED)

    def test_the_winner_s_screens_are_not_compared(self, auth_client, source_run):
        fix_run, base, mine, config = self._arms(source_run)
        screen = _check(
            fix_run,
            label="c1-target-r1",
            version_id=mine.agent_version_id,
            trials=self.TRIALS,
        )
        _judged(base, config, passes=self.TRIALS)
        _judged(mine, config, passes=self.TRIALS)
        _judged(screen, config, passes=0)

        assert self._warnings(auth_client, fix_run) == []

    def test_grading_is_pending_while_a_job_holds_a_call_open(
        self, auth_client, source_run
    ):
        fix_run, base, mine, config = self._arms(source_run)
        _judged(base, config, passes=self.TRIALS)
        _judged(mine, config, passes=3)
        self._finished(base, mine)
        call = _executions(mine)[0].call_execution
        call.eval_outputs = {str(config.id): {"status": "pending"}}
        call.save(update_fields=["eval_outputs"])

        read = self._read(auth_client, fix_run)

        # Pending is not clean: nothing is said about the evals until they finish.
        assert (read["eval_grading"], read["eval_warnings"]) == ("pending", [])

    def test_grading_is_done_once_every_graded_call_holds_a_verdict(
        self, auth_client, source_run
    ):
        fix_run, base, mine, config = self._arms(source_run)
        _judged(base, config, passes=self.TRIALS)
        _judged(mine, config, passes=3)
        self._finished(base, mine)

        read = self._read(auth_client, fix_run)

        assert read["eval_grading"] == "done"
        assert [one["name"] for one in read["eval_warnings"]] == [config.name]

    def test_a_verdict_grading_lost_reads_incomplete(self, auth_client, source_run):
        fix_run, base, mine, config = self._arms(source_run)
        _judged(base, config, passes=self.TRIALS)
        _judged(mine, config, passes=self.TRIALS)
        self._finished(base, mine)
        call = _executions(mine)[0].call_execution
        call.eval_outputs = {str(config.id): {"status": "timed_out"}}
        call.save(update_fields=["eval_outputs"])

        assert self._read(auth_client, fix_run)["eval_grading"] == "incomplete"

    def test_a_fix_with_no_winner_grades_nothing(self, auth_client, source_run):
        fix_run, *_ = self._arms(source_run, outcome="rejected")

        assert self._read(auth_client, fix_run)["eval_grading"] == "none"

    def test_the_read_warns_when_the_winner_does_worse_on_a_platform_eval(
        self, auth_client, source_run
    ):
        fix_run, base, mine, config = self._arms(source_run)
        _judged(base, config, passes=self.TRIALS)
        _judged(mine, config, passes=3)

        assert self._warnings(auth_client, fix_run) == [
            {
                "name": config.name,
                "pass_rate": 0.25,
                "base_pass_rate": 1.0,
                "trials": self.TRIALS,
                "base_trials": self.TRIALS,
            }
        ]

    def test_an_eval_the_winner_holds_does_not_warn(self, auth_client, source_run):
        fix_run, base, mine, config = self._arms(source_run)
        _judged(base, config, passes=self.TRIALS)
        _judged(mine, config, passes=self.TRIALS)

        assert self._warnings(auth_client, fix_run) == []

    def test_only_the_winner_is_warned_about(self, auth_client, source_run):
        fix_run, base, mine, config = self._arms(source_run, outcome="rejected")
        _judged(base, config, passes=self.TRIALS)
        _judged(mine, config)

        assert self._warnings(auth_client, fix_run) == []

    def test_an_eval_that_errored_is_not_a_trial(self, auth_client, source_run):
        fix_run, base, mine, config = self._arms(source_run)
        _judged(base, config, passes=self.TRIALS)
        _judged(mine, config, status="error")

        assert self._warnings(auth_client, fix_run) == []

    def test_only_the_scenarios_both_ran_compare(self, auth_client, source_run):
        """Pooled over everything the base ran, this one would read as 50% to 0%."""
        fix_run, base, mine, config = self._arms(source_run, keys=KEYS)
        for execution in _executions(base):
            passed = execution.source_scenario.scenario_key != KEYS[0]
            call = execution.call_execution
            call.eval_outputs = {
                str(config.id): {
                    "status": "completed",
                    "output": "Passed" if passed else "Failed",
                    "output_type": "Pass/Fail",
                }
            }
            call.save(update_fields=["eval_outputs"])
        _judged(mine, config)

        assert self._warnings(auth_client, fix_run) == []

    def test_a_list_leaves_the_warnings_out(self, auth_client, environment, source_run):
        self._arms(source_run)

        listed = auth_client.get(f"{BASE}/", {"environment_id": str(environment.id)})

        assert "eval_warnings" not in listed.json()["results"][0]


class TestCheckRunsStayOutOfTheUsersRuns:
    @pytest.fixture
    def runs(self, environment, source_run):
        """The user's run, then a fix's check run, then the user's next run."""
        check = _run(environment, [KEYS[0]], key="check", fix_run=_fix_run(source_run))
        latest = _run(environment, [KEYS[0]], key="latest")
        for run, minutes in ((source_run, 2), (check, 1), (latest, 0)):
            _done(run, ago=timedelta(minutes=minutes))
        return SimpleNamespace(first=source_run, check=check, latest=latest)

    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            ("delete", "/simulate/test-executions/{id}/delete/", {}),
            ("post", "/simulate/test-executions/{id}/cancel/", {}),
            (
                "post",
                "/simulate/test-executions/{id}/rerun-calls/",
                {"rerun_type": "eval_only", "call_execution_ids": [str(uuid4())]},
            ),
        ],
        ids=["delete", "cancel", "rerun-calls"],
    )
    def test_a_check_run_cannot_be_acted_on_by_id(
        self, auth_client, runs, method, path, body
    ):
        execution_id = runs.check.test_execution_id

        response = getattr(auth_client, method)(
            path.format(id=execution_id), body, format="json"
        )

        assert response.status_code == 404, response.content
        assert Execution.objects.filter(id=execution_id, deleted=False).exists()

    def test_the_environments_run_count(self, environment, runs):
        annotated = annotate_for_list(
            HostedHarnessJob.no_workspace_objects.filter(id=environment.id)
        ).get()
        assert annotated.simulation_run_count == 2
        assert environment_run_counts([environment.id]) == {environment.id: 2}
        assert environment_row(environment)["runs_count"] == 2

    def test_the_run_history(self, auth_client, environment, runs):
        response = auth_client.get(
            f"/simulate/run-tests/{environment.run_test_id}/executions/"
        )

        assert response.status_code == 200, response.content
        listed = {row["id"] for row in response.json()["results"]}
        assert {
            str(runs.first.test_execution_id),
            str(runs.latest.test_execution_id),
        } <= listed
        assert str(runs.check.test_execution_id) not in listed

    def test_call_pages_only_include_user_calls_and_snapshots(
        self, auth_client, environment
    ):
        def snapshot(call):
            return CallExecutionSnapshot.objects.create(
                call_execution=call,
                rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
                status=call.status,
            )

        run = _run(environment, [KEYS[0]])
        call = _executions(run).get().call_execution
        older = snapshot(call)
        newer = snapshot(call)
        check = _run(environment, [KEYS[0]], key="check", fix_run=_fix_run(run))
        snapshot(_executions(check).get().call_execution)

        visible = [str(newer.id), str(older.id), str(call.id)]
        for limit, page, expected in (
            (10, 1, visible),
            (2, 1, visible[:2]),
            (2, 2, visible[2:]),
        ):
            response = auth_client.get(
                f"/simulate/run-tests/{environment.run_test_id}/call-executions/",
                {"limit": limit, "page": page},
            )
            assert response.status_code == 200, response.content
            body = response.json()
            assert body["count"] == len(visible)
            assert [row["id"] for row in body["results"]] == expected

    def test_the_harness_job_list(self, auth_client, runs):
        response = auth_client.get("/simulate/api/harness-jobs/")

        assert response.status_code == 200, response.content
        listed = {row["job"]["job_id"] for row in response.json()}
        assert {str(runs.first.id), str(runs.latest.id)} <= listed
        assert str(runs.check.id) not in listed

    def test_the_run_compared_against_by_default(self, runs):
        execution = Execution.objects.get(id=runs.latest.test_execution_id)

        comparison = build_run_comparison(execution, run_calls_queryset(execution))

        assert comparison["previous_execution_id"] == str(runs.first.test_execution_id)

    def test_the_runs_number(self, runs):
        latest = Execution.objects.get(id=runs.latest.test_execution_id)

        assert _execution_payload(latest, {})["ordinal"] == 2
        assert run_summaries([latest])[latest.id]["run_number"] == 2

    def test_the_run_page_names_a_check_runs_fix(self, auth_client, runs):
        HostedHarnessJob.no_workspace_objects.filter(id=runs.check.id).update(
            fix_label="c2-target"
        )

        def execution_of(run):
            response = auth_client.get(
                f"/simulate/v3/test-executions/{run.test_execution_id}/calls/"
            )
            assert response.status_code == 200, response.content
            return response.json()["execution"]

        check_execution = execution_of(runs.check)
        assert check_execution["fix_run"] == {
            "id": str(runs.check.fix_run_id),
            "label": "c2-target",
            "source_execution_id": str(runs.first.test_execution_id),
        }
        assert check_execution["ordinal"] is None
        assert execution_of(runs.latest)["fix_run"] is None

    def test_a_check_run_has_no_run_number(self, runs):
        check_execution = Execution.objects.get(id=runs.check.test_execution_id)

        assert _execution_payload(check_execution, {})["ordinal"] is None
        assert _execution_payload(check_execution, {}, ordinal=5)["ordinal"] is None

        AgentFixRun.no_workspace_objects.filter(id=runs.check.fix_run_id).update(
            source_run=None
        )
        refreshed = Execution.objects.select_related(
            "hosted_harness_job__fix_run__source_run"
        ).get(id=runs.check.test_execution_id)
        assert _execution_payload(refreshed, {})["fix_run"] == {
            "id": str(runs.check.fix_run_id),
            "label": "",
            "source_execution_id": None,
        }

    def test_the_run_preview(self, auth_client, environment, runs):
        with (
            patch(
                "simulate.views.preview_pagination._repeatable_read_snapshot",
                _snapshot,
            ),
            patch(
                "simulate.services.preview_pagination._read_revision_state",
                _revision_state,
            ),
        ):
            response = auth_client.get(
                f"/simulate/run-tests/{environment.run_test_id}/preview-executions/",
                {"page_size": 10},
            )

        assert response.status_code == 200, response.content
        listed = {row["id"] for row in response.json()["results"]}
        assert listed == _ids(runs.first, runs.latest)

    def test_rerunning_every_run(self, auth_client, environment, runs):
        with patch(
            "simulate.views.run_test._dispatch_repository_harness_rerun",
            return_value={"status": {}},
        ):
            response = auth_client.post(
                f"/simulate/run-tests/{environment.run_test_id}/rerun-test-executions/",
                {"rerun_type": "call_and_eval", "select_all": True},
                format="json",
            )

        assert response.status_code == 200, response.content
        rerun = set(response.json()["results"][0]["successful_reruns"])
        assert rerun == _ids(runs.first, runs.latest)

    def test_deleting_runs(self, auth_client, environment, runs):
        url = f"/simulate/run-tests/{environment.run_test_id}/delete-test-executions/"

        by_id = auth_client.post(
            url,
            {"test_execution_ids": [str(runs.check.test_execution_id)]},
            format="json",
        )
        every = auth_client.post(url, {"select_all": True}, format="json")

        assert by_id.status_code == 400, by_id.content
        assert every.status_code == 200, every.content
        assert set(every.json()["deleted_ids"]) == _ids(runs.first, runs.latest)
        assert Execution.objects.filter(id=runs.check.test_execution_id).exists()

    def test_new_evals_on_every_run(self, auth_client, environment, runs):
        evaluation = _mapped_eval(environment)

        with patch(
            "simulate.views.run_test.regrade_run_evals", return_value=1
        ) as grade:
            response = auth_client.post(
                f"/simulate/run-tests/{environment.run_test_id}/run-new-evals/",
                {"select_all": True, "eval_config_ids": [str(evaluation.id)]},
                format="json",
            )

        assert response.status_code == 200, response.content
        assert set(grade.call_args.args[1]) == _ids(runs.first, runs.latest)


def _dispatch_failure(kind):
    if kind == "refusal":
        return HostedHarnessError(
            "github_not_connected", "Synthetic refusal", status_code=422
        )
    if kind == "outage":
        return HostedHarnessError(
            "synthetic_outage", "Synthetic outage", status_code=502
        )
    return ValueError("synthetic internal detail")


class TestRerunDispatchFailures:
    """A saved environment's rerun the harness refuses with a 4xx logs a warning, so
    it raises no error event; a 5xx or any other failure logs an error with its
    traceback. The 400 carries a harness error's message and no other text."""

    @pytest.fixture
    def run(self, source_run):
        _done(source_run)
        return source_run

    @pytest.mark.parametrize(
        ("path", "event"),
        [
            (
                "/simulate/test-executions/{execution}/rerun-calls/",
                "repository_harness_rerun_dispatch_failed",
            ),
            (
                "/simulate/run-tests/{run_test}/rerun-test-executions/",
                "repository_harness_bulk_rerun_dispatch_failed",
            ),
        ],
        ids=["calls", "executions"],
    )
    @pytest.mark.parametrize(
        ("kind", "level", "echoed"),
        [
            ("refusal", "warning", "Synthetic refusal"),
            ("outage", "error", "Synthetic outage"),
            ("other", "error", None),
        ],
    )
    def test_a_failed_dispatch_is_logged_at_its_level(
        self, auth_client, environment, run, path, event, kind, level, echoed
    ):
        error = _dispatch_failure(kind)
        url = path.format(
            execution=run.test_execution_id, run_test=environment.run_test_id
        )

        with (
            patch(
                "simulate.views.run_test._dispatch_repository_harness_rerun",
                side_effect=error,
            ) as dispatch,
            capture_logs() as logs,
        ):
            response = auth_client.post(
                url, {"rerun_type": "call_and_eval", "select_all": True}, format="json"
            )

        dispatch.assert_called_once()
        assert response.status_code == 400, response.content
        [entry] = [one for one in logs if one["event"] == event]
        assert entry["log_level"] == level
        if kind == "refusal":
            assert entry["code"] == "github_not_connected"
            assert not entry.get("exc_info")
        else:
            assert entry["exc_info"]
        body = response.content.decode()
        assert "Saved harness environment could not be restarted" in body
        if echoed is not None:
            assert echoed in body
        assert "synthetic internal detail" not in body


def _ids(*runs):
    return {str(run.test_execution_id) for run in runs}


@contextmanager
def _snapshot(deadline):
    """The preview's snapshot without its isolation switch, which PostgreSQL refuses
    inside the transaction a test runs in."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT txid_current_snapshot()::text, CURRENT_TIMESTAMP")
        row = cursor.fetchone()
    yield row


def _revision_state(**kwargs):
    """The preview's revision with its rows counted but always visible: the test's own
    uncommitted rows can sit past the snapshot's xmax, so their visibility means nothing."""
    _parent_visible, physical_count, _all_visible = _read_revision_state(**kwargs)
    return True, physical_count, True


def _lost_ago(fix_run, ago):
    """Move every loss the fix noted back by ``ago``; returns the new loss time."""
    fix_run.refresh_from_db()
    lost_at = (timezone.now() - ago).isoformat()
    notes = fix_run.engine_notes
    notes["lost_models"] = dict.fromkeys(notes["lost_models"], lost_at)
    AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(engine_notes=notes)
    return lost_at


class TestEngineMemory:
    """What a fix keeps from its engines' reports across launches. It lives in the fix's
    engine notes: ``report`` stays the engine's final report, null until it comes."""

    def _report(self, api_client, fix_run, **body):
        response = _engine(
            api_client,
            "post",
            fix_run,
            "report/",
            data={"stage": "Search", **body},
            format="json",
        )
        assert response.status_code == 200, response.content

    def test_the_user_reads_a_running_fix_that_keeps_engine_notes(
        self, api_client, auth_client, source_run
    ):
        fix_run = _armed(_fix_run(source_run))
        self._report(
            api_client, fix_run, lost_models=["deepseek/flash"], last_error="hung"
        )

        read = auth_client.get(f"{BASE}/{fix_run.id}/")
        listed = auth_client.get(
            f"{BASE}/", {"environment_id": str(source_run.environment_id)}
        )

        assert read.status_code == 200, read.content
        assert read.json()["report"] is None
        assert listed.status_code == 200, listed.content

    def test_the_report_stays_null_until_the_final_report(self, api_client, source_run):
        fix_run = _armed(_fix_run(source_run))
        self._report(
            api_client, fix_run, lost_models=["deepseek/flash"], last_error="hung"
        )
        fix_run.refresh_from_db()
        assert fix_run.report is None

        self._report(
            api_client, fix_run, ending="no_improvement", summary="nothing held up"
        )

        fix_run.refresh_from_db()
        assert fix_run.report == {
            "stage": "Search",
            "ending": "no_improvement",
            "summary": "nothing held up",
            "failure": None,
            "winner_candidate_id": None,
            "flaky_protected": [],
        }
        assert list(fix_run.engine_notes["lost_models"]) == ["deepseek/flash"]
        assert fix_run.engine_notes["last_error"] == "hung"

    def test_the_protected_cases_a_fix_could_not_be_held_to_reach_the_read(
        self, api_client, auth_client, source_run
    ):
        fix_run = _armed(_fix_run(source_run))
        flaky = [
            {
                "key": KEYS[1],
                "name": "Escalate a large order",
                "sub_goal": "refunded",
                "passed": 2,
                "runs": 3,
            }
        ]

        self._report(
            api_client,
            fix_run,
            ending="no_improvement",
            summary="nothing held up",
            flaky_protected=flaky,
        )

        read = auth_client.get(f"{BASE}/{fix_run.id}/").json()["report"]
        assert read["flaky_protected"] == flaky

    def test_no_flaky_case_fails_the_final_report_it_arrives_with(
        self, api_client, auth_client, source_run
    ):
        # Scenario keys run to 255 characters, sub-goals are free text and an unnamed
        # scenario's name is "". The list is only shown, so none of these may refuse the
        # ending.
        fix_run = _armed(_fix_run(source_run))
        flaky = [
            {
                "key": "k" * 255,
                "name": "n" * 255,
                "sub_goal": " ".join(["the agent"] * 60),
                "passed": 1,
                "runs": 3,
            },
            {"key": "unnamed", "name": "", "sub_goal": "done", "passed": 1, "runs": 2},
        ]

        self._report(
            api_client,
            fix_run,
            ending="no_improvement",
            summary="nothing held up",
            flaky_protected=flaky,
        )

        read = auth_client.get(f"{BASE}/{fix_run.id}/").json()["report"]
        assert read["flaky_protected"] == flaky
        assert read["ending"] == "no_improvement"

    def test_a_report_from_before_flaky_protected_reads_as_none(
        self, api_client, browser_client, source_run
    ):
        fix_run = _armed(_fix_run(source_run))
        self._report(
            api_client, fix_run, ending="no_improvement", summary="nothing held up"
        )
        fix_run.refresh_from_db()
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
            report={k: v for k, v in fix_run.report.items() if k != "flaky_protected"}
        )

        read = browser_client.get(f"{BASE}/{fix_run.id}/").json()["report"]
        assert read["flaky_protected"] == []
        assert read["summary"] == "nothing held up"

    def test_a_relaunch_s_brief_names_every_model_an_earlier_launch_lost(
        self, api_client, source_run
    ):
        fix_run = _armed(_fix_run(source_run))
        self._report(api_client, fix_run, lost_models=["deepseek/flash"])
        # The next launch gets a new token and loses another model.
        _armed(fix_run)
        self._report(api_client, fix_run, lost_models=["luna/coder", "deepseek/flash"])
        self._report(api_client, fix_run)

        brief = _engine(api_client, "get", fix_run, "brief/").json()

        # A set to the engine; the notes are jsonb, which keeps no key order.
        assert sorted(brief["lost_models"]) == ["deepseek/flash", "luna/coder"]
        fix_run.refresh_from_db()
        assert sorted(fix_run.engine_notes["lost_models"]) == [
            "deepseek/flash",
            "luna/coder",
        ]

    def test_a_model_named_again_keeps_the_time_it_was_lost(
        self, api_client, source_run
    ):
        fix_run = _armed(_fix_run(source_run))
        self._report(api_client, fix_run, lost_models=["deepseek/flash"])
        lost_at = _lost_ago(fix_run, LOST_MODELS_SKIPPED_FOR + timedelta(minutes=1))
        # The engine names its brief's models in every report, long after the loss.
        self._report(api_client, fix_run, lost_models=["deepseek/flash"])

        brief = _engine(api_client, "get", fix_run, "brief/").json()

        assert brief["lost_models"] == []
        fix_run.refresh_from_db()
        assert fix_run.engine_notes["lost_models"] == {"deepseek/flash": lost_at}

    def test_a_first_launch_s_brief_has_no_lost_models(self, api_client, source_run):
        fix_run = _armed(_fix_run(source_run))

        brief = _engine(api_client, "get", fix_run, "brief/").json()

        assert brief["lost_models"] == []

    def test_the_last_error_is_kept_cut_to_500_characters(self, api_client, source_run):
        fix_run = _armed(_fix_run(source_run))
        self._report(api_client, fix_run, last_error="first")
        self._report(api_client, fix_run, last_error="x" * 600)
        self._report(api_client, fix_run, last_error=None)

        fix_run.refresh_from_db()
        assert fix_run.engine_notes == {"lost_models": {}, "last_error": "x" * 500}

    def _retry_of_a_fix_that_lost_a_model(
        self, api_client, source_run, user, *, lost_ago
    ):
        failed = _armed(_fix_run(source_run))
        self._report(
            api_client,
            failed,
            lost_models=["deepseek/flash"],
            last_error="the coder's model never answered",
        )
        close_fix_run(
            failed.id,
            AgentFixRun.State.FAILED,
            failure={"code": "fix_engine_died", "message": "m"},
        )
        _lost_ago(failed, lost_ago)
        retried = retry_fix_run(
            AgentFixRun.no_workspace_objects.get(id=failed.id), user=user
        )
        AgentFixRun.no_workspace_objects.filter(id=retried.id).update(
            state=AgentFixRun.State.RUNNING
        )
        brief = _engine(api_client, "get", _armed(retried), "brief/").json()
        retried.refresh_from_db()
        return retried, brief

    def test_a_retry_s_first_brief_names_what_a_recent_failed_fix_lost(
        self, api_client, source_run, user, temporal
    ):
        retried, brief = self._retry_of_a_fix_that_lost_a_model(
            api_client,
            source_run,
            user,
            lost_ago=LOST_MODELS_SKIPPED_FOR - timedelta(minutes=1),
        )

        assert brief["lost_models"] == ["deepseek/flash"]
        # The failed fix's error is its own: the retry's failure must not name it.
        assert retried.report is None
        assert list(retried.engine_notes["lost_models"]) == ["deepseek/flash"]
        assert retried.engine_notes["last_error"] is None

    def test_a_retry_skips_no_model_lost_long_before_the_fix_failed(
        self, api_client, source_run, user, temporal
    ):
        retried, brief = self._retry_of_a_fix_that_lost_a_model(
            api_client,
            source_run,
            user,
            lost_ago=LOST_MODELS_SKIPPED_FOR + timedelta(minutes=1),
        )

        assert brief["lost_models"] == []
        assert retried.engine_notes is None


@pytest.mark.parametrize("branch", ["feat/a#b", "fix/50%-off", "release?v2"])
def test_a_branch_head_is_read_with_the_branch_name_quoted(branch):
    with patch.object(agent_fix_github, "_api") as api:
        api.return_value.json.return_value = {"object": {"sha": "a" * 40}}
        head = agent_fix_github._ref_head(
            "acme/agent", f"refs/heads/{branch}", branch, "token"
        )

    assert head == "a" * 40
    (method, path, token), _ = api.call_args
    assert path == f"/repos/acme/agent/git/ref/heads/{quote(branch, safe='/')}"
    assert "#" not in path and "?" not in path


class TestAgentFixQueuePositionAPI:
    def test_non_queued_returns_null_and_queued_reports_fair_share_rank_and_estimate(
        self, auth_client, user, workspace, environment, source_run, settings
    ):
        from django.core.cache import cache

        from simulate.selectors.agent_fix import QueuePosition, queue_positions_for_runs
        from simulate.tests.test_agent_fix_sandbox import _new_fix, _running

        cache.clear()
        settings.AGENT_FIX_MAX_RUNNING = 3
        settings.AGENT_FIX_MAX_RUNNING_PER_ORG = 2

        now = timezone.now()
        for idx in range(5):
            done_run = _new_fix(user, workspace)
            AgentFixRun.no_workspace_objects.filter(id=done_run.id).update(
                state=AgentFixRun.State.READY,
                started_at=now - timedelta(seconds=200 + idx * 10),
                finished_at=now - timedelta(seconds=idx * 10),
            )

        _running(_new_fix(user, workspace))
        _running(_new_fix(user, workspace))
        org_b = Organization.objects.create(name="Queue Position Org B")
        b_running = _new_fix(user, workspace)
        AgentFixRun.no_workspace_objects.filter(id=b_running.id).update(
            organization=org_b
        )
        _running(b_running)

        q_a1 = _fix_run(source_run, state=AgentFixRun.State.QUEUED)
        q_a2 = _new_fix(user, workspace)
        AgentFixRun.no_workspace_objects.filter(id=q_a1.id).update(
            started_at=None, created_at=now - timedelta(minutes=5)
        )
        AgentFixRun.no_workspace_objects.filter(id=q_a2.id).update(
            started_at=None, created_at=now - timedelta(minutes=4)
        )
        q_b1 = _new_fix(user, workspace)
        AgentFixRun.no_workspace_objects.filter(id=q_b1.id).update(
            organization=org_b,
            started_at=None,
            created_at=now - timedelta(minutes=1),
        )

        listed = auth_client.get(f"{BASE}/", {"workspace_id": str(workspace.id)})
        assert listed.status_code == 200, listed.content
        by_id = {row["id"]: row for row in listed.json()["results"]}

        assert by_id[str(done_run.id)]["queue"] is None
        assert by_id[str(q_a1.id)]["queue"] == {
            "position": 1,
            "ahead": 0,
            "reason": "org_limit",
            "estimated_wait_seconds": 100,
        }
        assert by_id[str(q_a2.id)]["queue"] == {
            "position": 2,
            "ahead": 1,
            "reason": "org_limit",
            "estimated_wait_seconds": 100,
        }

        detail = auth_client.get(f"{BASE}/{q_a1.id}/")
        assert detail.status_code == 200, detail.content
        assert detail.json()["queue"] == by_id[str(q_a1.id)]["queue"]

        def count_queries():
            with CaptureQueriesContext(connection) as captured:
                res = auth_client.get(f"{BASE}/", {"workspace_id": str(workspace.id)})
            assert res.status_code == 200
            return len(captured.captured_queries)

        base_queries = count_queries()
        for _ in range(3):
            extra = _new_fix(user, workspace)
            AgentFixRun.no_workspace_objects.filter(id=extra.id).update(started_at=None)
        assert count_queries() == base_queries

        assert queue_positions_for_runs([q_b1])[q_b1.id] == QueuePosition(
            position=1,
            ahead=0,
            reason="platform_capacity",
            estimated_wait_seconds=100,
        )

        # Without >=5 completed duration samples, return honest None for wait estimate.
        cache.clear()
        AgentFixRun.no_workspace_objects.filter(state=AgentFixRun.State.READY).delete()
        assert queue_positions_for_runs([q_b1])[q_b1.id] == QueuePosition(
            position=1,
            ahead=0,
            reason="platform_capacity",
            estimated_wait_seconds=None,
        )


def test_relaunched_candidates_serialize_sequential_display_numbers(
    auth_client, environment, source_run
):
    from simulate.serializers.agent_fix import AgentFixCandidateSerializer

    fix_run = _fix_run(source_run, state=AgentFixRun.State.READY)
    for attempt in (1, 102, 104):
        AgentFixCandidate.no_workspace_objects.create(
            fix_run=fix_run,
            attempt=attempt,
            agent_version_id=fix_run.base_agent_version_id,
            patch_object_key=f"patches/c{attempt}.patch",
            outcome=(
                AgentFixCandidate.Outcome.WINNER
                if attempt == 104
                else AgentFixCandidate.Outcome.REJECTED
            ),
        )

    listed = auth_client.get(f"{BASE}/", {"environment_id": str(environment.id)}).json()
    detail = auth_client.get(f"{BASE}/{fix_run.id}/").json()

    [listed_run] = listed["results"]
    assert [(c["attempt"], c["display_number"]) for c in listed_run["candidates"]] == [
        (1, 1),
        (102, 2),
        (104, 3),
    ]
    assert [(c["attempt"], c["display_number"]) for c in detail["candidates"]] == [
        (1, 1),
        (102, 2),
        (104, 3),
    ]

    second = AgentFixCandidate.no_workspace_objects.get(fix_run=fix_run, attempt=102)
    standalone = AgentFixCandidateSerializer(second).data
    assert (standalone["attempt"], standalone["display_number"]) == (102, 2)


def test_oversampled_variations_http_api_e2e_flow(
    auth_client, user, workspace, storage, settings, django_capture_on_commit_callbacks
):
    """HTTP API E2E proof on real Postgres + Redis: launch-options -> POST launch ->
    variation prompt (4 each for n=5 at floor=12) -> GET detail target_count=20 ->
    land v1..v4 (v5 ignored) -> check run -> settle DONE with 7/20 failing variations."""
    from simulate.services import agent_fix_variations as fix_variations
    from simulate.services.harness_versioning import archives, drafts
    from simulate.services.hosted_harness_conversation import (
        promote_conversation_checkpoint,
    )
    from simulate.temporal.types.agent_fix import VariationsStep
    from simulate.tests.test_harness_versioning_record import _authoring, _scenario
    from simulate.tests.test_hosted_harness_conversation import (
        _put_conversation_checkpoint,
    )

    settings.AGENT_FIX_MIN_FAILING_CASES = 12
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example.test"

    names = [f"api-case-{idx}" for idx in range(1, 8)]
    documents = [_scenario(name, sub_goals=["refunded"]) for name in names]
    body = _authoring(
        names,
        **{
            "scenarios.json": json.dumps(documents),
            **{
                f"scenarios/{one['name']}/scenario.json": json.dumps(one)
                for one in documents
            },
        },
    )
    env = _environment(user, workspace, "api-oversample-env", storage)
    record_authoring(env, body, origin="manual", user=user)
    env.refresh_from_db()
    prove_pair(env)

    failing_keys = names[:5]
    run = _run(env, keys=names, key="api-oversample-source")
    _receipts(
        run,
        {
            **{key: {"refunded": False} for key in failing_keys},
            **{key: {"refunded": True} for key in names[5:]},
        },
    )

    # 1. GET /launch-options/ exposes base + max variation limits and passes oversampled count to default_max_minutes
    with patch(
        "simulate.selectors.agent_fix.default_max_minutes",
        side_effect=lambda cases: cases,
    ):
        opts_resp = auth_client.get(
            f"{BASE}/launch-options/",
            {"source_run_id": str(run.test_execution_id)},
        )
    assert opts_resp.status_code == 200, opts_resp.content
    opts = opts_resp.json()
    assert opts["limits"]["scenarios_min"] == 3
    assert opts["limits"]["cases_min"] == 12
    assert opts["limits"]["variations_per_case"] == 3
    assert opts["limits"]["variations_per_case_max"] == 6
    assert opts["limits"]["verified_cases_min"] == 6
    assert opts["defaults"]["max_minutes"] == len(names) + 20

    # 2. POST / launches Epoch with 5 failing targets and oversampled default max_minutes
    with patch(
        "simulate.services.agent_fix_runs.default_max_minutes",
        side_effect=lambda cases: cases,
    ):
        launch_resp = auth_client.post(
            f"{BASE}/",
            data=json.dumps(
                {
                    "source_run_id": str(run.test_execution_id),
                    "target_scenario_keys": failing_keys,
                    "protected_scenario_keys": names[5:],
                    "surfaces": ["prompt"],
                    "budget_credits": 500,
                }
            ),
            content_type="application/json",
        )
    assert launch_resp.status_code == 201, launch_resp.content
    fix_id = launch_resp.json()["id"]
    assert launch_resp.json()["request"]["max_minutes"] == len(names) + 20

    # 3. Advance to writing and verify prompt + HTTP detail target_count == 20
    with patch(
        "simulate.tasks.hosted_harness_conversation.schedule_conversation_runtime"
    ):
        assert fix_variations.advance(fix_id) == VariationsStep.WRITING

    cmd = HostedHarnessConversationMessage.no_workspace_objects.get(
        conversation__job_id=env.id,
        client_request_id=f"fix-{fix_id}-variations",
    )
    assert (
        "Add 20 new scenarios: 4 variations of each of the 5 scenarios" in cmd.content
    )
    assert "<parent key>-var4" in cmd.content
    assert "<parent key>-var5" not in cmd.content

    detail_writing = auth_client.get(f"{BASE}/{fix_id}/").json()
    assert detail_writing["variations_progress"]["phase"] == "writing"
    assert detail_writing["variations_progress"]["target_count"] == 20

    # 4. Builder writes var1..var5 per parent; landing accepts only var1..var4 (20 total)
    files = archives.compose(
        drafts.piece_files(env, "environment", env.environment_version),
        drafts.piece_files(env, "suite", env.suite_version),
    )
    docs = json.loads(files["scenarios.json"])
    for parent in failing_keys:
        for num in range(1, 6):
            written = f"{parent}-var{num}"
            doc = {
                "name": written,
                "scenario_key": written,
                "folder": f"scenarios/{written}",
                "instruction": f"variant {num} of {parent}",
                "tests": "t",
                "sub_goals": ["refunded"],
            }
            docs.append(doc)
            files[f"scenarios/{written}/scenario.json"] = json.dumps(doc).encode()
            files[f"scenarios/{written}/ready.py"] = (
                b"def ready(world):\n    return 1\n"
            )
    files["scenarios.json"] = json.dumps(docs).encode()
    HostedHarnessConversationEvent.no_workspace_objects.create(
        event_id=f"turn-{cmd.id}",
        conversation=cmd.conversation,
        sequence=1001,
        kind="turn_completed",
        payload={"command_message_id": str(cmd.id), "outcome": "success"},
        digest="sha256:" + "e" * 64,
        emitted_at=timezone.now(),
    )
    obj_key, digest = _put_conversation_checkpoint(
        cmd.conversation, storage, archives.pack_archive(files)
    )
    promote_conversation_checkpoint(
        cmd.conversation,
        object_key=obj_key,
        digest=digest,
        sequence=1,
        expected_revision=cmd.payload["_environment_revision"],
        command=cmd,
    )

    # 5. Start check run and verify HTTP checking progress (target=20, written=20, total=25)
    with django_capture_on_commit_callbacks(execute=True):
        assert fix_variations.advance(fix_id) == VariationsStep.CHECKING

    detail_checking = auth_client.get(f"{BASE}/{fix_id}/").json()
    assert detail_checking["variations_progress"]["phase"] == "checking"
    assert detail_checking["variations_progress"]["target_count"] == 20
    assert detail_checking["variations_progress"]["written_count"] == 20
    assert detail_checking["variations_progress"]["check_total"] == 25

    # 6. Complete check run with 7/20 variations failing (35% repro -> 5 + 7 = 12) and settle DONE
    check_run = HostedHarnessJob.no_workspace_objects.get(
        fix_run_id=fix_id, fix_label="variations"
    )
    fix_run = AgentFixRun.no_workspace_objects.get(id=fix_id)
    landed_vars = list(fix_run.suite_version.documents["variations"])
    assert len(landed_vars) == 20
    failed_vars = set(landed_vars[:7])
    _receipts(
        check_run,
        {
            key: {"refunded": not (key in failing_keys or key in failed_vars)}
            for key in check_run.payload["metadata"]["selected_scenario_keys"]
        },
    )
    HostedHarnessJob.no_workspace_objects.filter(id=check_run.id).update(
        state="completed"
    )
    assert fix_variations.advance(fix_id) == VariationsStep.DONE
    fix_run.refresh_from_db()
    assert fix_run.request["variations_pending"] is False
    assert len(fix_run.request["target_scenario_keys"]) == 12
    assert len(fix_run.request["variation_parents"]) == 7


class TestEngineCancelCheckRunAndEndedSignal:
    def test_engine_cancels_active_candidate_check_run_and_signals_workflow(
        self, api_client, source_run, temporal, django_capture_on_commit_callbacks
    ):
        fix_run = _armed(_fix_run(source_run))
        candidate = _candidate(fix_run, attempt=1)
        run = _check(
            fix_run,
            label="c1-target-r2",
            version_id=candidate.agent_version_id,
        )
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
            state=HostedHarnessJob.State.RUNNING
        )

        with django_capture_on_commit_callbacks(execute=True):
            response = _engine(
                api_client,
                "post",
                fix_run,
                f"check-runs/{run.id}/cancel/",
                data={"reason": "authoring_runtime_validation_failed"},
                format="json",
            )

        assert response.status_code == 200, response.content
        assert response.json() == {"run_id": str(run.id), "state": "cleaning_up"}
        run.refresh_from_db()
        assert run.state == HostedHarnessJob.State.CLEANING_UP
        assert run.cancel_reason == "fix_sibling_canceled"
        first_requested_at = run.cancel_requested_at
        assert first_requested_at is not None
        temporal.cancel_run.assert_called_once_with(str(run.id))

        # Repeat cancel while already cleaning_up is idempotent and preserves cancel metadata.
        temporal.cancel_run.reset_mock()
        with django_capture_on_commit_callbacks(execute=True):
            repeat = _engine(
                api_client,
                "post",
                fix_run,
                f"check-runs/{run.id}/cancel/",
                data={"reason": "sibling_failed"},
                format="json",
            )
        assert repeat.status_code == 200, repeat.content
        assert repeat.json() == {"run_id": str(run.id), "state": "cleaning_up"}
        run.refresh_from_db()
        assert run.cancel_requested_at == first_requested_at
        assert run.cancel_reason == "fix_sibling_canceled"
        temporal.cancel_run.assert_called_once_with(str(run.id))

    @pytest.mark.parametrize(
        ("initial_state", "expected_state"),
        [
            (HostedHarnessJob.State.QUEUED, HostedHarnessJob.State.CLEANING_UP),
            (HostedHarnessJob.State.PARKED, HostedHarnessJob.State.CANCELED),
        ],
        ids=["queued-pre-launch", "parked"],
    )
    def test_engine_cancels_pre_running_and_parked_check_runs_and_signals_workflow(
        self,
        api_client,
        source_run,
        temporal,
        django_capture_on_commit_callbacks,
        initial_state,
        expected_state,
    ):
        fix_run = _armed(_fix_run(source_run))
        candidate = _candidate(fix_run, attempt=1)
        run = _check(
            fix_run,
            label="c1-target-r2",
            version_id=candidate.agent_version_id,
        )
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
            state=initial_state
        )

        with django_capture_on_commit_callbacks(execute=True):
            response = _engine(
                api_client,
                "post",
                fix_run,
                f"check-runs/{run.id}/cancel/",
                data={"reason": "sibling_failed"},
                format="json",
            )

        assert response.status_code == 200, response.content
        assert response.json() == {"run_id": str(run.id), "state": expected_state}
        run.refresh_from_db()
        assert run.state == expected_state
        assert run.cancel_reason == "fix_sibling_canceled"
        temporal.cancel_run.assert_called_once_with(str(run.id))

    @pytest.mark.parametrize(
        "terminal_state",
        [
            HostedHarnessJob.State.COMPLETED,
            HostedHarnessJob.State.FAILED,
            HostedHarnessJob.State.CANCELED,
        ],
    )
    def test_engine_cancel_check_run_is_idempotent_on_terminal_runs(
        self,
        api_client,
        source_run,
        temporal,
        django_capture_on_commit_callbacks,
        terminal_state,
    ):
        fix_run = _armed(_fix_run(source_run))
        candidate = _candidate(fix_run, attempt=1)
        run = _check(
            fix_run,
            label="c1-target-r2",
            version_id=candidate.agent_version_id,
        )
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
            state=terminal_state,
            cancel_reason=None,
            cancel_requested_at=None,
        )

        with django_capture_on_commit_callbacks(execute=True):
            response = _engine(
                api_client,
                "post",
                fix_run,
                f"check-runs/{run.id}/cancel/",
                data={"reason": "sibling_failed"},
                format="json",
            )

        assert response.status_code == 200, response.content
        assert response.json() == {"run_id": str(run.id), "state": terminal_state}
        run.refresh_from_db()
        assert run.state == terminal_state
        assert run.cancel_reason is None
        assert run.cancel_requested_at is None
        temporal.cancel_run.assert_not_called()

    @pytest.mark.parametrize(
        ("label", "use_base_version"),
        [
            ("baseline-r1", True),
            ("variations", True),
            ("c1-target-r1", True),
            ("baseline-r2", False),
        ],
        ids=[
            "baseline-label-and-version",
            "variations-label-and-version",
            "base-version-with-spoofed-candidate-label",
            "baseline-label-with-candidate-version",
        ],
    )
    def test_engine_cancel_check_run_refuses_baseline_runs(
        self,
        api_client,
        source_run,
        temporal,
        django_capture_on_commit_callbacks,
        label,
        use_base_version,
    ):
        fix_run = _armed(_fix_run(source_run))
        candidate = _candidate(fix_run, attempt=1)
        version_id = (
            fix_run.base_agent_version_id
            if use_base_version
            else candidate.agent_version_id
        )
        run = _check(fix_run, label=label, version_id=version_id)
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
            state=HostedHarnessJob.State.RUNNING
        )

        with django_capture_on_commit_callbacks(execute=True):
            response = _engine(
                api_client,
                "post",
                fix_run,
                f"check-runs/{run.id}/cancel/",
                data={"reason": "sibling_failed"},
                format="json",
            )

        assert response.status_code == 409, response.content
        assert response.json()["error"] == "fix_baseline_cancel_refused"
        run.refresh_from_db()
        assert run.state == HostedHarnessJob.State.RUNNING
        assert run.cancel_requested_at is None
        temporal.cancel_run.assert_not_called()

    def test_engine_cancel_check_run_enforces_auth_and_isolation(
        self,
        api_client,
        source_run,
        user,
        storage,
        temporal,
        django_capture_on_commit_callbacks,
    ):
        # Sibling/parent fix_run in the SAME org/workspace/environment -> 404
        # (even when in fix_lineage so GET check-runs/<id>/ can read it).
        parent_fix = _fix_run(source_run)
        parent_cand = _candidate(parent_fix, attempt=1)
        parent_run = _check(
            parent_fix, label="c1-target-r1", version_id=parent_cand.agent_version_id
        )
        HostedHarnessJob.no_workspace_objects.filter(id=parent_run.id).update(
            state=HostedHarnessJob.State.RUNNING
        )
        AgentFixRun.no_workspace_objects.filter(id=parent_fix.id).update(
            state=AgentFixRun.State.FAILED
        )

        fix_run = _armed(_fix_run(source_run, retried_from=parent_fix))
        candidate = _candidate(fix_run, attempt=1)
        own_run = _check(
            fix_run, label="c1-target-r1", version_id=candidate.agent_version_id
        )

        # Missing / wrong / expired / revoked token -> 401.
        assert (
            _engine(
                api_client,
                "post",
                fix_run,
                f"check-runs/{own_run.id}/cancel/",
                token=None,
                data={},
                format="json",
            ).status_code
            == 401
        )
        assert (
            _engine(
                api_client,
                "post",
                fix_run,
                f"check-runs/{own_run.id}/cancel/",
                token="wrong-token",
                data={},
                format="json",
            ).status_code
            == 401
        )
        _armed(fix_run, expires_in=timedelta(seconds=-10))
        assert (
            _engine(
                api_client,
                "post",
                fix_run,
                f"check-runs/{own_run.id}/cancel/",
                data={},
                format="json",
            ).status_code
            == 401
        )
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(token_hash="")
        assert (
            _engine(
                api_client,
                "post",
                fix_run,
                f"check-runs/{own_run.id}/cancel/",
                data={},
                format="json",
            ).status_code
            == 401
        )
        _armed(fix_run)

        # Malformed 36-char run_id that passes URL regex -> 404 (never 500).
        bad_uuid_resp = _engine(
            api_client,
            "post",
            fix_run,
            f"check-runs/{'-' * 36}/cancel/",
            data={},
            format="json",
        )
        assert (bad_uuid_resp.status_code, bad_uuid_resp.json()["error"]) == (
            404,
            "not_found",
        )

        # Source run (not a check run of this fix_run) -> 404.
        src_resp = _engine(
            api_client,
            "post",
            fix_run,
            f"check-runs/{source_run.id}/cancel/",
            data={},
            format="json",
        )
        assert (src_resp.status_code, src_resp.json()["error"]) == (404, "not_found")

        # Parent fix's check run in same environment + lineage -> 404.
        parent_resp = _engine(
            api_client,
            "post",
            fix_run,
            f"check-runs/{parent_run.id}/cancel/",
            data={},
            format="json",
        )
        assert (parent_resp.status_code, parent_resp.json()["error"]) == (
            404,
            "not_found",
        )
        parent_run.refresh_from_db()
        assert parent_run.cancel_requested_at is None

        # Cross-fix-run in another org/workspace/environment -> 404.
        other_org = Organization.objects.create(name="Other Org")
        other_user = User.objects.create_user(
            email=f"other-{uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Other User",
            organization=other_org,
        )
        other_ws = Workspace.objects.create(
            name="Other WS", organization=other_org, created_by=other_user
        )
        other_env = _environment(other_user, other_ws, "other-env", storage)
        prove_pair(other_env, other_env.environment_version)
        other_source = _run(other_env)
        other_fix = _armed(_fix_run(other_source))
        other_candidate = _candidate(other_fix, attempt=1)
        other_run = _check(
            other_fix,
            label="c1-target-r1",
            version_id=other_candidate.agent_version_id,
        )

        cross_resp = _engine(
            api_client,
            "post",
            fix_run,
            f"check-runs/{other_run.id}/cancel/",
            data={},
            format="json",
        )
        assert (cross_resp.status_code, cross_resp.json()["error"]) == (
            404,
            "not_found",
        )
        other_run.refresh_from_db()
        assert other_run.cancel_requested_at is None

        # Deleted source_run does NOT block canceling an orphaned check run.
        orphan_run = _check(
            fix_run, label="c1-target-r3", version_id=candidate.agent_version_id
        )
        HostedHarnessJob.no_workspace_objects.filter(id=orphan_run.id).update(
            state=HostedHarnessJob.State.RUNNING
        )
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(source_run=None)
        with django_capture_on_commit_callbacks(execute=True):
            orphan_resp = _engine(
                api_client,
                "post",
                fix_run,
                f"check-runs/{orphan_run.id}/cancel/",
                data={},
                format="json",
            )
        assert orphan_resp.status_code == 200, orphan_resp.content
        temporal.cancel_run.assert_called_once_with(str(orphan_run.id))
        temporal.cancel_run.reset_mock()

        # Fix run already stopping -> 409 fix_run_not_running.
        AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
            state=AgentFixRun.State.STOPPING
        )
        with django_capture_on_commit_callbacks(execute=True):
            stopping_resp = _engine(
                api_client,
                "post",
                fix_run,
                f"check-runs/{own_run.id}/cancel/",
                data={},
                format="json",
            )
        assert (stopping_resp.status_code, stopping_resp.json()["error"]) == (
            409,
            "fix_run_not_running",
        )
        temporal.cancel_run.assert_not_called()

    def test_apply_report_and_close_fix_run_emit_segment_aware_ended_signal(
        self, api_client, source_run, temporal, django_capture_on_commit_callbacks
    ):
        fix_run = _armed(_fix_run(source_run, engine_notes={"resume_segment": 2}))

        # Progress-only report does not emit ended signal.
        with django_capture_on_commit_callbacks(execute=True):
            progress = _engine(
                api_client,
                "post",
                fix_run,
                "report/",
                data={"stage": "search", "summary": "trying candidate 1"},
                format="json",
            )
        assert progress.status_code == 200, progress.content
        temporal.ended.assert_not_called()

        # Ending report emits segment-aware ended signal after commit.
        with django_capture_on_commit_callbacks(execute=True):
            ended = _engine(
                api_client,
                "post",
                fix_run,
                "report/",
                data={"stage": "done", "ending": "no_improvement", "summary": "done"},
                format="json",
            )
        assert ended.status_code == 200, ended.content
        assert ended.json() == {"state": "no_improvement"}
        temporal.ended.assert_called_once_with(
            str(fix_run.id), segment=2, state="no_improvement"
        )

        # Idempotent close on already-ended fix emits no second signal.
        temporal.ended.reset_mock()
        with django_capture_on_commit_callbacks(execute=True):
            close_fix_run(fix_run.id, AgentFixRun.State.NO_IMPROVEMENT)
        temporal.ended.assert_not_called()

    def test_close_fix_run_ended_signal_is_fail_open_and_skips_verify_runs(
        self, source_run, temporal, django_capture_on_commit_callbacks
    ):
        # Fail-open when Temporal signaling raises, and fires strictly after close cleanup.
        order: list[str] = []

        def _record_notify(_fix_id):
            order.append("notify")

        def _record_ended(*_args, **_kwargs):
            order.append("ended")
            raise RuntimeError("temporal unavailable")

        temporal.ended.side_effect = _record_ended
        fix_run = _fix_run(source_run, engine_notes={"resume_segment": 1})
        with (
            patch(
                "simulate.services.agent_fix_runs.notify_fix_run_completed",
                side_effect=_record_notify,
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            closed = close_fix_run(fix_run.id, AgentFixRun.State.OUT_OF_TIME)
        assert closed.state == AgentFixRun.State.OUT_OF_TIME
        assert order == ["notify", "ended"]
        temporal.ended.assert_called_once_with(
            str(fix_run.id), segment=1, state="out_of_time"
        )

        # Verify-change runs share AgentFixVerifyWorkflow (no ended signal).
        temporal.ended.reset_mock()
        temporal.ended.side_effect = None
        verify_run = _fix_run(source_run)
        AgentFixRun.no_workspace_objects.filter(id=verify_run.id).update(
            request={**verify_run.request, "verify_change": {"number": 1}}
        )
        with django_capture_on_commit_callbacks(execute=True):
            close_fix_run(verify_run.id, AgentFixRun.State.READY)
        temporal.ended.assert_not_called()
